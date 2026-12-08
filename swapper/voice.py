"""The Voice tab: the speech models Vision Server (Sparkia) talks with — chosen, installed, started and paused here.

Two roles. "speak" turns Vision Server's replies into speech; "hear" turns what is said to it into text. Each has a
built-in choice that runs inside Vision Server (Kokoro, Parakeet TDT v2: it fetches those itself) and upgrades the
Swapper manages:

- NVIDIA speech NIMs (Magpie TTS Multilingual, Magpie TTS Zeroshot): each in its own container (`swapper-voice-…`)
  whose HTTP API listens on 127.0.0.1 only. One holds ~18 GiB of the Spark's memory, so only the chosen one runs,
  and a model switch pauses it and starts it again once there's room; Vision Server speaks with Kokoro meanwhile.
  Zeroshot comes in Magpie's container image, so removing one leaves the image to the other.
- Parakeet TDT 0.6B v3 and its kin: sherpa-onnx's int8 NeMo transducers, downloaded into the box user's Hugging Face
  cache, which Vision Server loads the way it loads its own v2. The Windows edition keeps them as plain files in the
  Swapper's own download folder instead: the cache links its files, and Windows refuses links without Developer
  Mode.

Vision Server follows the choice through /api/status ("voice": `for_vision`) and falls back to its built-in models
whenever a choice isn't ready, so a conversation never goes silent.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import engine as engine_mod
import fetch

ROLES = ("speak", "hear")
ROLE_LABEL = {"speak": "speaks with", "hear": "hears with"}
DEFAULTS = {"speak": "kokoro", "hear": "parakeet-v2"}
NGC_REGISTRY = "nvcr.io"
NIM_HTTP_PORT = 9000              # inside the container
NIM_GRPC_PORT = 50051             # inside the container; never published
NIM_CACHE = "/opt/nim/.cache"     # inside the container
# What Vision Server is told each kind is (the /api/status contract).
CONTRACT = {"builtin": "builtin", "nim": "riva-tts", "hf-transducer": "sherpa-transducer"}
TRANSDUCER_FILES = ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt")
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 127.0.0.1 never goes through a proxy
STEP_LABELS = {"requires": "Checking Docker", "pull": "Downloading the container from NVIDIA (nvcr.io)",
               "start": "Starting it", "ready": "Loading the model (the first start downloads it from NVIDIA)",
               "fetch": "Downloading the model from Hugging Face", "check": "Checking the files and switching to it",
               "remove": "Removing it"}


def sh(*args, **kwargs):
    """engine.sh, looked up when called (tests replace this or engine's)."""
    return engine_mod.sh(*args, **kwargs)


def meminfo(engine=None) -> dict:
    """The box's memory. The demo has none to read: it's what `engine`'s tenants leave (engine.demo_meminfo), the
    figure the demo's status shows."""
    if engine_mod.DEMO:
        return engine_mod.demo_meminfo(engine)
    return engine_mod.meminfo()


class VoiceError(engine_mod.SwapFailed):
    """A voice step that can't go ahead, said in words (shown as it is, like a failed switch)."""


class Voice:
    def __init__(self, engine):
        self.engine = engine
        self._lock = threading.RLock()
        self._health: dict[str, tuple[float, bool]] = {}
        self._cache: tuple[float, dict] | None = None

    # ── the catalog and the choice ──
    @property
    def entries(self) -> dict:
        return self.engine.cfg.get("voices") or {}

    def entry(self, key: str) -> dict:
        e = self.entries.get(key)
        if not isinstance(e, dict):
            raise ValueError("Unknown voice model.")
        return e

    def _state(self) -> dict:
        return self.engine.load_state().get("voice") or {}

    def _update(self, **kv):
        self._cache = None
        return self.engine.update_state("voice", lambda v: {**(v or {}), **kv})

    def _default(self, role: str) -> str | None:
        if (self.entries.get(DEFAULTS[role]) or {}).get("role") == role:
            return DEFAULTS[role]
        builtin = [k for k, e in self._ordered() if e.get("role") == role and e.get("kind") == "builtin"]
        return builtin[0] if builtin else None

    def _ordered(self) -> list[tuple[str, dict]]:
        return sorted(self.entries.items(), key=lambda kv: (ROLES.index(kv[1].get("role", "speak"))
                                                            if kv[1].get("role") in ROLES else 9,
                                                            kv[1].get("order", 99), kv[0]))

    def chosen(self) -> dict:
        """role → the chosen entry's key (the built-in one until something else was chosen, or if that went away)."""
        saved = self._state().get("chosen") or {}
        out = {}
        for role in ROLES:
            key = saved.get(role)
            e = self.entries.get(key) if isinstance(key, str) else None
            out[role] = key if isinstance(e, dict) and e.get("role") == role else self._default(role)
        return out

    # ── NVIDIA speech NIM containers ──
    @staticmethod
    def url(e: dict) -> str:
        return f"http://127.0.0.1:{int(e['port'])}"

    def nim_args(self, e: dict) -> list[str]:
        """`docker run` arguments after the name and label: NVIDIA's own (docs: deploy a TTS model, model caching),
        with the HTTP API published on 127.0.0.1 only, the gRPC port not at all, and the model cache in the box
        user's home. The container runs as its own user, as NVIDIA's docs run it; the cache folder is made
        writable for it (their `chmod 777`). Docker doesn't bring it back after a reboot (`--restart no`): the
        Swapper starts it once the model is up (`at_start`), so the two never load at the same time."""
        args = [a for k, v in engine_mod.PRIVACY_ENV.items() for a in ("-e", f"{k}={v}")]
        args += ["--gpus", "all", "--shm-size=8g", "--restart", "no",
                 "-e", "NGC_API_KEY",                     # its value comes from the docker CLI's environment
                 "-e", f"NIM_TAGS_SELECTOR={e['profile']}",
                 "-e", f"NIM_HTTP_API_PORT={NIM_HTTP_PORT}", "-e", f"NIM_GRPC_API_PORT={NIM_GRPC_PORT}",
                 "-p", f"127.0.0.1:{int(e['port'])}:{NIM_HTTP_PORT}",
                 "-v", f"{e['cache']}:{NIM_CACHE}"]
        return args + [e["image"]]

    def args_hash(self, e: dict) -> str:
        """Changes when the arguments or the NGC key change (the key is baked into the container when it's made)."""
        key = self.engine.ngc_key() or ""
        return hashlib.sha256(json.dumps([self.nim_args(e), hashlib.sha256(key.encode()).hexdigest()]).encode()
                              ).hexdigest()[:16]

    def inspect(self, e: dict) -> dict:
        """docker's view of its container: {"status": running, exited, created, restarting … or absent,
        "restarts": how often docker restarted it, "label": its swapper.args label}."""
        if engine_mod.DEMO:
            status = "running" if self._state().get("demo_running", {}).get(e["key"]) else \
                "exited" if self._installed_mark(e) else "absent"
            return {"status": status, "restarts": 0, "label": ""}
        rc, out = sh(["docker", "inspect", "-f",
                      '{{.State.Status}}|{{.RestartCount}}|{{index .Config.Labels "swapper.args"}}', e["container"]],
                     timeout=15)
        if rc != 0:
            return {"status": "absent", "restarts": 0, "label": ""}
        status, _, rest = out.strip().partition("|")
        restarts, _, label = rest.partition("|")
        return {"status": status or "unknown", "restarts": int(restarts) if restarts.isdigit() else 0,
                "label": "" if label == "<no value>" else label}

    def container(self, e: dict) -> tuple[str, str]:
        """(docker's state for it — running, exited, created … or absent, its swapper.args label)."""
        d = self.inspect(e)
        return d["status"], d["label"]

    def image_present(self, e: dict) -> bool:
        if engine_mod.DEMO:
            return self._installed_mark(e)
        return sh(["docker", "image", "inspect", e["image"]], timeout=15)[0] == 0

    def nim_ready(self, e: dict, fresh: bool = False) -> bool:
        """The NIM's own readiness check (GET /v1/health/ready: 200 once the model is loaded), cached 5 s."""
        if engine_mod.DEMO:
            return bool(self._state().get("demo_running", {}).get(e["key"]))
        now = time.time()
        hit = self._health.get(e["key"])
        if hit and not fresh and now - hit[0] < 5:
            return hit[1]
        try:
            with NO_PROXY.open(self.url(e) + "/v1/health/ready", timeout=3) as r:
                ok = r.status == 200
        except urllib.error.HTTPError as err:     # 503 while it loads
            err.close()
            ok = False
        except (OSError, ValueError):
            ok = False
        self._health[e["key"]] = (now, ok)
        return ok

    def start_nim(self, e: dict, say=None):
        """Start it (made afresh if its arguments or the NGC key changed). Returns at once; readiness takes a minute
        or two, and the first start downloads the model."""
        say = say or (lambda _m: None)
        self._health.pop(e["key"], None)
        self._cache = None
        if engine_mod.DEMO:
            self._update(demo_running={**self._state().get("demo_running", {}), e["key"]: True})
            return
        env = {**os.environ, "NGC_API_KEY": self.engine.ngc_key() or ""}
        status, label = self.container(e)
        want = self.args_hash(e)
        if status != "absent" and label != want:
            say(f"{e['container']} was made with other settings (or another NGC key): making it again.")
            sh(["docker", "rm", "-f", e["container"]], timeout=90)
            status = "absent"
        if status == "running":
            return
        if status == "absent":
            self.make_cache(e)
            rc, out = sh(["docker", "run", "-d", "--name", e["container"], "--label", f"swapper.args={want}",
                          *self.nim_args(e)], timeout=180, env=env)
        else:
            rc, out = sh(["docker", "start", e["container"]], timeout=90, env=env)
        if rc != 0:
            raise VoiceError(f"Couldn't start {e['title']}: {out[-400:]}")
        say(f"Started {e['container']}.")

    def make_cache(self, e: dict):
        """The NIM's model cache: made as the box user's, and writable by the container's own user."""
        cache = Path(e["cache"])
        fetch.mkdirs(cache, self.engine.box_owner())
        try:
            os.chmod(cache, 0o777)
        except OSError:
            pass

    def stop_nim(self, e: dict) -> bool:
        """Stop it if it runs (the container stays, so starting it again is quick). True if it was running."""
        self._health.pop(e["key"], None)
        self._cache = None
        if engine_mod.DEMO:
            running = dict(self._state().get("demo_running", {}))
            was = bool(running.pop(e["key"], None))
            self._update(demo_running=running)
            return was
        if self.container(e)[0] not in ("running", "restarting"):
            return False
        sh(["docker", "stop", "-t", "30", e["container"]], timeout=90)
        return True

    def room(self, e: dict, freed: float = 0.0) -> tuple[bool, float]:
        """(whether there's memory to start it beside what runs now, GiB available). `freed`: what another voice NIM
        that stops first gives back (less what one still loading will take: see _loading)."""
        available = float(meminfo(self.engine).get("available") or 0) + freed
        return available >= float(e.get("need_gib", 18)) + 2, available

    def _installed_mark(self, e: dict) -> bool:
        return bool((self._state().get("installed") or {}).get(e["key"]))

    def _other_nims(self, key: str, role: str | None) -> list[dict]:
        """The other speech NIMs of `role`: only one of a role runs, the chosen one."""
        return [e2 for k2, e2 in self.entries.items()
                if k2 != key and e2.get("role") == role and e2.get("kind") == "nim"]

    def _loading(self, key: str, role: str | None) -> tuple[float, str]:
        """(GiB, words for a message) for the other speech NIMs of `role` that run but aren't ready yet: the free
        memory doesn't show what one takes until it has loaded (a minute or two), so a start beside it counts that."""
        loading = [x for x in self._other_nims(key, role)
                   if self.container(x)[0] in ("running", "restarting") and not self.nim_ready(x)]
        gib = sum(float(x.get("need_gib", 18)) for x in loading)
        words = (f", counting the ~{gib:.0f} GiB {' and '.join(x['title'] for x in loading)} "
                 f"{'takes as it loads' if len(loading) == 1 else 'take as they load'}") if loading else ""
        return gib, words

    def _image_siblings(self, key: str, e: dict) -> list[dict]:
        """The other speech NIMs made from `e`'s container image: NVIDIA ships Magpie TTS Zeroshot in Magpie's."""
        return [e2 for k2, e2 in self.entries.items()
                if k2 != key and e2.get("kind") == "nim" and e2.get("image") == e.get("image")]

    def _image_users(self, key: str, e: dict) -> list[str]:
        """The other voice models that still use `e`'s container image (installed, or running), so removing one of
        Magpie and Zeroshot leaves the image to the other."""
        return [e2.get("title", e2["key"]) for e2 in self._image_siblings(key, e)
                if self._installed_mark(e2) or self.container(e2)[0] in ("running", "restarting")]

    # ── state of each entry ──
    def transducer_folder(self, e: dict) -> Path:
        """The folder Vision Server loads the four files from: the Hugging Face cache's snapshot of the pinned commit,
        or on the Windows edition the plain files in the Swapper's own download folder (plain_files), as an absolute
        path (Vision Server refuses a relative one)."""
        if self.engine.windows_edition:
            return Path(os.path.abspath(self.engine.models_dir / fetch.check_repo_id(e["repo_id"])))
        return fetch.hf_repo_dir(self.engine.hf_hub(), e["repo_id"]) / "snapshots" / e["revision"]

    @staticmethod
    def plain_files(e: dict) -> list[dict]:
        """A transducer's four files as a GGUF card lists its own ("files", the hf_files step): fetched at the pinned
        commit into <models dir>/<repo id>/ and checked against what Hugging Face lists (the size, and the SHA-256 where
        it gives one), each with a .ok marker beside it. That is the Windows edition's layout: no links, so nothing
        needs Developer Mode."""
        return [{"repo": e["repo_id"], "revision": e["revision"], "path": f} for f in TRANSDUCER_FILES]

    def installed(self, e: dict) -> bool:
        kind = e.get("kind")
        if kind == "builtin":
            return True
        if kind == "hf-transducer":
            if engine_mod.DEMO:
                return self._installed_mark(e)
            if self.engine.windows_edition:     # each file the size its download recorded (its .ok marker)
                return all(self.engine.file_verified(f["repo"], f["path"]) for f in self.plain_files(e))
            folder = self.transducer_folder(e)
            return all(fetch.exists(folder / f) for f in TRANSDUCER_FILES) and bool(
                self.engine.hf_status(e["repo_id"], e["revision"], include=list(e.get("include") or TRANSDUCER_FILES)
                                      ).get("complete"))
        if kind == "nim":
            return self._installed_mark(e) and self.image_present(e)
        return False

    def describe(self, key: str, e: dict, chosen: dict | None = None) -> dict:
        """The Voice tab's card for one entry: what it is, and its state now."""
        chosen = chosen or self.chosen()
        st = self._state()
        kind = e.get("kind")
        installed = self.installed(e)
        is_chosen = chosen.get(e.get("role")) == key
        state, detail = "not_installed", "Not installed"
        if kind == "builtin":
            state, detail = "ready", "Runs inside Vision Server"
        elif kind == "hf-transducer":
            if installed:
                state, detail = "ready", ("Vision Server loads it for its next conversation" if is_chosen
                                          else "Downloaded")
        elif kind == "nim":
            box = self.inspect(e) if installed else {"status": "absent", "restarts": 0}
            running = box["status"] in ("running", "restarting")
            if not installed:
                detail = "Not installed" if self.engine.ngc_key() else "Not installed: it needs an NGC API key (Settings tab)"
            elif running and self.nim_ready(e):
                state, detail = "ready", f"Running on {self.url(e)}"
            elif running and box["restarts"] >= 3:
                state, detail = "starting", (f"Not ready: it keeps failing (docker restarted it {box['restarts']} "
                                             "times); its log is under Details")
            elif running:
                state, detail = "starting", "Starting: loading the model (a minute or two)"
            elif is_chosen and st.get("paused"):
                state, detail = "paused", "Paused to leave the memory to the language model; it starts again once there's room"
            else:
                state, detail = "stopped", "Off: it holds no memory"
        out = {
            "key": key, "role": e.get("role"), "kind": kind, "title": e.get("title", key),
            "engine": e.get("engine", ""), "tagline": e.get("tagline", ""), "nvidia": bool(e.get("nvidia")),
            "languages": e.get("languages"), "voices": e.get("voices"), "notes": list(e.get("notes") or []),
            "repo": e.get("repo"), "install": e.get("install") or {}, "order": e.get("order", 99),
            "installed": installed, "chosen": is_chosen, "state": state, "detail": detail,
            "removable": kind != "builtin" and installed,
        }
        if kind == "nim":
            out.update({"need_gib": e.get("need_gib"), "url": self.url(e), "needs_ngc_key": bool(e.get("needs_ngc_key")),
                        "default_voice": e.get("default_voice"), "container": e.get("container")})
        if kind == "hf-transducer":
            out["folder"] = str(self.transducer_folder(e))
        return out

    def for_vision(self) -> dict:
        """What Vision Server reads from /api/status: per role, the chosen engine and whether it's ready to use.
        Anything but a ready riva-tts / sherpa-transducer means "use your own"."""
        with self._lock:
            hit = self._cache
            if hit and time.time() - hit[0] < 3:
                return hit[1]
            chosen = self.chosen()
            out: dict = {}
            for role in ROLES:
                key = chosen.get(role)
                e = self.entries.get(key) if key else None
                if not e:
                    out[role] = {"key": None, "kind": "builtin", "ready": True, "state": "ready",
                                 "title": "Vision Server's own", "detail": ""}
                    continue
                card = self.describe(key, e, chosen)
                d = {"key": key, "title": card["title"], "kind": CONTRACT.get(e.get("kind"), "builtin"),
                     "ready": card["state"] == "ready", "state": card["state"], "detail": card["detail"]}
                if e.get("kind") == "nim":
                    d.update({"url": self.url(e), "default_voice": e.get("default_voice")})
                if e.get("kind") == "hf-transducer":
                    d["folder"] = str(self.transducer_folder(e))
                out[role] = d
            self._cache = (time.time(), out)
            return out

    def status(self) -> dict:
        chosen = self.chosen()
        mem = meminfo(self.engine)
        cards = [self.describe(k, e, chosen) for k, e in self._ordered() if e.get("role") in ROLES]
        for card in cards:     # the page (not Vision Server) also gets a NIM's last lines while it isn't ready
            if card["kind"] == "nim" and card["installed"] and card["state"] in ("starting", "stopped", "paused"):
                card["log"] = self.logs(self.entries[card["key"]], 30)
        active = self.engine.status().get("active")
        m = self.engine.models.get(active) if active else None
        return {"chosen": chosen, "engines": cards, "paused": bool(self._state().get("paused")),
                "ngc_key": bool(self.engine.ngc_key()), "memory": mem,
                "serving": m["title"] if m else None, "for_vision": self.for_vision(),
                "history": list(self._state().get("history") or [])[-8:]}

    # ── choosing ──
    def choose(self, role: str, key: str, by: str = "the page") -> dict:
        """Make `key` the one Vision Server uses for `role`. An NVIDIA NIM is started (it must fit beside the model
        that's serving); a NIM no longer chosen is stopped, so its memory goes back to the model. Only one NIM of a
        role runs: the one running now stops before another starts, and the memory it gives back counts as free."""
        if role not in ROLES:
            raise ValueError("Choose a role: speak or hear.")
        e = self.entry(key)
        if e.get("role") != role:
            raise ValueError(f"{e.get('title', key)} doesn't {'speak' if role == 'speak' else 'hear'}.")
        with self._lock:
            if not self.installed(e):
                raise VoiceError(f"{e['title']} isn't installed. Install it first.")
            others = self._other_nims(key, role)
            if e.get("kind") == "nim":
                running = self.container(e)[0] in ("running", "restarting")
                if not running and self.switching():
                    raise VoiceError(f"A model is loading. Choose {e['title']} once the switch is done: the memory "
                                     "it has left decides whether there's room.")
                if not running:
                    busy = [e2 for e2 in others if self.container(e2)[0] in ("running", "restarting")]
                    # a ready one gives its share back; one still loading holds an unknown part of it, so it counts 0
                    giving = [e2 for e2 in busy if self.nim_ready(e2)]
                    freed = sum(float(e2.get("need_gib", 18)) for e2 in giving)
                    fits, available = self.room(e, freed)
                    if not fits:
                        serving = self.engine.status().get("active")
                        beside = f" next to {self.engine.models[serving]['title']}" if serving in self.engine.models else ""
                        back = (f", counting the ~{freed:.0f} GiB {' and '.join(x['title'] for x in giving)} would "
                                "give back" if giving else "")
                        raise VoiceError(
                            f"{e['title']} needs about {e.get('need_gib', 18)} GiB free; {available:.0f} GiB are free"
                            f"{beside}{back}. Switch to a smaller model on the Models tab first, or keep the built-in "
                            "voice.")
                    for e2 in busy:      # first: two loading at once could run the box out of memory
                        self.stop_nim(e2)
                        self.engine.activity(f"Voice: stopped {e2['title']} (its memory goes to {e['title']})")
                    try:
                        self.start_nim(e)
                    except Exception:
                        for e2 in busy:  # a start that fails leaves the voice as it was
                            try:
                                self.start_nim(e2)
                            except Exception:  # noqa: BLE001 — the first failure is the one to report
                                pass
                        raise
            for e2 in others:
                if self.stop_nim(e2):
                    self.engine.activity(f"Voice: stopped {e2['title']} (its memory goes back to the model)")
            chosen = {**self.chosen(), role: key}
            hist = (list(self._state().get("history") or []) + [
                {"at": time.time(), "role": role, "key": key, "by": by}])[-20:]
            self._update(chosen=chosen, paused=False if role == "speak" else self._state().get("paused", False),
                         history=hist)
        self.engine.activity(f"Vision Server {ROLE_LABEL[role]} {e['title']} now ({by})")
        return self.status()

    # ── around a model switch ──
    def switching(self) -> bool:
        """A model switch (or restart) is running: its model is loading, or about to."""
        job = self.engine.job
        return bool(job and job.state == "running")

    def at_start(self):
        """When the Swapper starts (after a reboot, or an update): docker doesn't revive the voice NIM, so start the
        chosen one here, if there's room beside the model; a switch that's running starts it when it's done."""
        with self._lock:                     # not while a choice starts one, nor a switch pauses them
            key = self.chosen()["speak"]
            e = self.entries.get(key) if key else None
            if not e or e.get("kind") != "nim" or not self.installed(e):
                return None
            if self.container(e)[0] in ("running", "restarting"):
                return None
            self._update(paused=True)
            if self.switching():
                return None
            return self.resume_after_switch(None)

    def pause_for_switch(self, job=None) -> bool:
        """Before a model loads: stop the running voice NIM (it holds memory and the GPU, and a loading model needs
        both), and remember to start it again afterwards. True if one was stopped."""
        stopped = []
        with self._lock:                     # not while a choice is starting one
            for key, e in self.entries.items():
                if e.get("kind") == "nim" and self.installed(e) and self.stop_nim(e):
                    stopped.append(e["title"])
            if stopped:
                self._update(paused=True)
        if stopped and job:
            job.say(f"Paused {', '.join(stopped)} while the model loads; Vision Server speaks with its own voice "
                    "meanwhile.")
        return bool(stopped)

    def resume_after_switch(self, job=None) -> str | None:
        """After a switch (done or failed): start the chosen voice NIM again if it was paused and there's room.
        Returns what happened, for the job's note."""
        # A choice decides which NIMs to stop by what runs at that moment, so it mustn't come between reading the
        # choice here and docker starting it: that would leave two running.
        with self._lock:
            if not self._state().get("paused"):
                return None
            key = self.chosen()["speak"]
            e = self.entries.get(key) if key else None
            if not e or e.get("kind") != "nim" or not self.installed(e):
                self._update(paused=False)
                return None
            taking, counting = self._loading(key, e.get("role"))     # another one an install is starting, say
            fits, available = self.room(e, -taking)
            if not fits:
                free = f"{max(available, 0):.0f} GiB are free" + (f"{counting}," if counting else "")
                msg = (f"{e['title']} stays paused: {free} and it needs about {e.get('need_gib', 18)}. Vision Server "
                       "speaks with Kokoro until there's room (a smaller model, or Start on the Voice tab).")
                if job:
                    job.say(msg)
                self.engine.activity(f"Voice: {e['title']} stays paused ({max(available, 0):.0f} GiB free)")
                return msg
            try:
                self.start_nim(e)
            except VoiceError as ex:
                if job:
                    job.say(f"⚠ {ex}")
                self.engine.activity(f"Voice: {ex}")
                return str(ex)
            self._update(paused=False)
        msg = f"Started {e['title']} again; Vision Server speaks with it once it's ready (a minute or two)."
        if job:
            job.say(msg)
        return msg

    # ── install and remove (run as the installer's one job) ──
    def begin_install(self, installer, key: str, allow_infra: bool = True):
        e = self.entry(key)
        kind = e.get("kind")
        if kind == "builtin":
            raise ValueError(f"{e['title']} is built into Vision Server; there is nothing to install.")
        if kind == "nim" and not self.engine.ngc_key():
            raise VoiceError(f"{e['title']} comes from NVIDIA's registry, which needs an NGC API key. Create one at "
                             "org.ngc.nvidia.com/setup/api-keys (with NGC Catalog access) and save it on the Settings "
                             "tab, then install again.")
        steps = ["requires", "pull", "start", "ready"] if kind == "nim" else ["fetch", "check"]

        def work(job):
            self._label(job)
            if kind == "nim":
                self._install_nim(installer, job, e, allow_infra)
            else:
                self._install_transducer(installer, job, e)
        return installer._begin_job(f"voice-install:{key}", steps, work)

    @staticmethod
    def _label(job):
        for st in job.steps:
            st["label"] = STEP_LABELS.get(st["key"], st["label"])

    def _install_transducer(self, installer, job, e: dict):
        job.step("fetch", "running")
        job.say(f"Installing {e['title']} — {(e.get('install') or {}).get('time', '')}".rstrip(" —"))
        if engine_mod.DEMO:
            time.sleep(1)
        elif self.engine.windows_edition:
            # plain files, fetched and checked the way a GGUF card's are (the cache's links need Developer Mode)
            installer._step_hf_files(job, {"files": self.plain_files(e)}, {"do": "hf_files"})
        else:
            installer._step_hf_snapshot(job, e, {"repo": e["repo_id"], "revision": e["revision"],
                                                 "include": list(e.get("include") or TRANSDUCER_FILES)})
        job.step("fetch", "done")
        job.step("check", "running")
        if engine_mod.DEMO:
            self._update(installed={**(self._state().get("installed") or {}), e["key"]: time.time()})
        elif not self.installed(e):
            raise VoiceError(f"{e['title']} downloaded, but {self.transducer_folder(e)} lacks one of "
                             f"{', '.join(TRANSDUCER_FILES)}.")
        self.choose(e["role"], e["key"], by="its install")
        job.say(f"✓ Vision Server {ROLE_LABEL[e['role']]} {e['title']} from its next conversation.")
        job.step("check", "done")

    def _install_nim(self, installer, job, e: dict, allow_infra: bool):
        job.step("requires", "running")
        job.say(f"Installing {e['title']} — {(e.get('install') or {}).get('time', '')}".rstrip(" —"))
        if not engine_mod.DEMO:
            for req in (e.get("install") or {}).get("requires", []):
                state = installer.check(req)
                if state.get("present"):
                    job.say(f"✓ {req}: {state.get('detail', 'present')}")
                    continue
                if not allow_infra:
                    raise VoiceError(f"{e['title']} needs {req}, which isn't installed. An admin can install it on the "
                                     "Provisioning tab, then install this.")
                job.say(f"{req} is missing — installing it first.")
                getattr(installer, f"_do_{req}")(job)
        job.step("requires", "done")

        job.step("pull", "running")
        if engine_mod.DEMO:
            time.sleep(1)
        elif self.image_present(e):
            job.say(f"{e['image']} is already here.")
        else:
            self.pull(installer, job, e)
        job.step("pull", "done")

        job.step("start", "running")
        if self.switching():
            job.say("A model is loading; waiting for that switch to finish, so there's room to judge by.")
            while self.switching():
                self.engine.check_cancel(job)
                time.sleep(1 if engine_mod.DEMO else 5)
        # Under the lock, so the room is judged by what runs: the NIM a switch just started again (resume_after_switch)
        # is running then, and counted while it loads.
        with self._lock:
            taking, counting = self._loading(e["key"], e.get("role"))
            fits, available = self.room(e, -taking)
            if not fits and self.container(e)[0] != "running":
                # another speech NIM that runs holds memory too: choosing the built-in voice stops it
                busy = [x["title"] for x in self._other_nims(e["key"], e.get("role"))
                        if self.container(x)[0] in ("running", "restarting")]
                builtin = self.entries.get(self._default(e["role"]) or "") if busy and e.get("role") in ROLES else None
                also = f", or choose {builtin['title']} first (that stops {' and '.join(busy)})" if builtin else ""
                raise VoiceError(f"{e['title']} needs about {e.get('need_gib', 18)} GiB free to start and "
                                 f"{max(available, 0):.0f} GiB are free{counting}. Switch to a smaller model on the "
                                 f"Models tab{also}, then install again: the container is already downloaded.")
            self.start_nim(e, say=job.say)
        job.step("start", "done")

        job.step("ready", "running")
        job.say("Waiting for it to be ready. The first start downloads the model from NVIDIA and prepares it for "
                "this GPU, which takes a while.")
        try:
            self.wait_ready(job, e)
        except Exception:
            self.stop_nim(e)       # not left restarting (or holding the memory) after a failed install
            raise
        self._update(installed={**(self._state().get("installed") or {}), e["key"]: time.time()})
        self.choose(e["role"], e["key"], by="its install")
        job.say(f"✓ {e['title']} is ready, and Vision Server speaks with it from its next conversation.")
        job.step("ready", "done")

    def pull(self, installer, job, e: dict):
        """Log in to nvcr.io with the NGC key in a throwaway docker config (so the key isn't left in root's), pull."""
        key = self.engine.ngc_key() or ""
        conf = Path(tempfile.mkdtemp(prefix="ngc-login-", dir=str(self.engine.state_dir)))
        try:
            os.chmod(conf, 0o700)
            env = {**os.environ, "DOCKER_CONFIG": str(conf)}
            rc, out = sh(["docker", "login", NGC_REGISTRY, "--username", "$oauthtoken", "--password-stdin"],
                         timeout=90, env=env, input_text=key)
            if rc != 0:
                raise VoiceError(f"{NGC_REGISTRY} didn't accept the NGC API key ({out.strip()[-200:]}). Check it on "
                                 "the Settings tab: it needs NGC Catalog access.")
            job.say(f"Signed in to {NGC_REGISTRY}.")
            job.say(f"$ docker pull {e['image']}")
            rc = installer._stream(job, ["docker", "pull", e["image"]], env=env, timeout=7200)
            if rc != 0:
                raise VoiceError(f"docker pull {e['image']} failed (exit {rc}). The log above says why.")
        finally:
            shutil.rmtree(conf, ignore_errors=True)

    def wait_ready(self, job, e: dict):
        deadline = time.time() + int(e.get("start_timeout_s", 2700))
        said = 0.0
        while True:
            self.engine.check_cancel(job)
            if self.nim_ready(e, fresh=True):
                return
            box = self.inspect(e)
            if box["status"] not in ("running", "restarting", "created") or box["restarts"] >= 3:
                why = f"stopped while starting ({box['status']})" if box["restarts"] < 3 else \
                    f"keeps failing (docker restarted it {box['restarts']} times)"
                raise VoiceError(f"{e['container']} {why}. Its last lines:\n" + "\n".join(self.logs(e, 12)))
            if time.time() > deadline:
                raise VoiceError(f"{e['title']} wasn't ready after {int(e.get('start_timeout_s', 2700)) // 60} minutes. "
                                 "Its last lines:\n" + "\n".join(self.logs(e, 12)))
            if time.time() - said >= 60:
                tail = self.logs(e, 1)
                job.say(f"… still starting{': ' + tail[-1][:200] if tail and tail[-1] else ''}")
                said = time.time()
            time.sleep(1 if engine_mod.DEMO else 10)

    def logs(self, e: dict, lines: int = 40) -> list[str]:
        if engine_mod.DEMO:
            return []
        rc, out = sh(["docker", "logs", "--tail", str(lines), e["container"]], timeout=20)
        return [engine_mod.ANSI.sub("", ln) for ln in out.splitlines()][-lines:] if rc == 0 else []

    def begin_remove(self, installer, key: str):
        e = self.entry(key)
        if e.get("kind") == "builtin":
            raise ValueError(f"{e['title']} is built into Vision Server; it can't be removed here.")

        def work(job):
            self._label(job)
            job.step("remove", "running")
            role = e.get("role")
            if self.chosen().get(role) == key:
                fallback = self._default(role)
                if fallback:
                    self.choose(role, fallback, by=f"removing {e['title']}")
                    job.say(f"Vision Server {ROLE_LABEL[role]} {self.entries[fallback]['title']} again.")
            freed = False
            if e.get("kind") == "nim":
                if not engine_mod.DEMO:
                    if self.container(e)[0] != "absent":
                        sh(["docker", "rm", "-f", e["container"]], timeout=120)
                        job.say(f"removed container {e['container']}")
                    if self.image_present(e):
                        users = self._image_users(key, e)
                        if users:
                            job.say(f"kept image {e['image']}: {' and '.join(users)} still "
                                    f"{'uses' if len(users) == 1 else 'use'} it")
                        else:
                            # Docker won't remove an image while any container made from it is left, even a stopped
                            # one. With no other user, a sibling's container is what an install of it that didn't
                            # finish left behind (installs run one at a time, so none is running now).
                            for e2 in self._image_siblings(key, e):
                                if self.container(e2)[0] != "absent":
                                    sh(["docker", "rm", "-f", e2["container"]], timeout=120)
                                    job.say(f"removed container {e2['container']}, left by an install of "
                                            f"{e2['title']} that didn't finish")
                            rc, out = sh(["docker", "rmi", e["image"]], timeout=300)
                            job.say(f"removed image {e['image']}" if rc == 0 else
                                    f"⚠ couldn't remove {e['image']}: {out[-200:]}")
                    freed = installer.storage.remove_path(Path(e["cache"]), job) or freed
            elif e.get("kind") == "hf-transducer" and not engine_mod.DEMO:
                if self.engine.windows_edition:
                    folder = self.transducer_folder(e)
                    freed = installer.storage.remove_path(folder, job)
                    try:
                        folder.parent.rmdir()       # its owner's folder too, once nothing else of theirs is in it
                    except OSError:
                        pass
                else:
                    freed = installer.storage.remove_path(fetch.hf_repo_dir(self.engine.hf_hub(), e["repo_id"]), job)
            marks = dict(self._state().get("installed") or {})
            marks.pop(key, None)
            self._update(installed=marks)
            self.engine.activity(f"Voice: removed {e['title']}")
            job.say(f"✓ Removed {e['title']}{'' if freed or engine_mod.DEMO else ' (nothing was left on the disk)'}.")
            job.step("remove", "done")
        return installer._begin_job(f"voice-remove:{key}", ["remove"], work)

    # ── what Storage must leave alone ──
    def claimed(self) -> tuple[set[str], list[str]]:
        """(Hugging Face repos, docker images) the voice models own: not "other" things to clean up."""
        repos = {e["repo_id"] for e in self.entries.values() if e.get("repo_id")}
        images = [e["image"] for e in self.entries.values() if e.get("image")]
        return repos, images
