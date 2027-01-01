"""Swap engine: knows how to stop, start and verify each model on the box,
and how to repoint OpenClaw at whichever one is live.

Model kinds:
  docker          one docker container kept between runs (docker start/stop), made
                  from the entry's docker_run arguments: vLLM, SGLang, TabbyAPI,
                  llama.cpp's CUDA server (DGX Spark) …
  sglang-docker   the same, under the name the first catalog entry used
  flash-vllm      the original Flash Next recipe's start.sh / stop.sh, run as root
  recipe-script   a recipe whose start.sh / stop.sh run one docker container, run
                  as the box's user (TensorFold 27B and Flash Next, Nemotron)
  llamacpp        llama.cpp's llama-server as a transient systemd unit (Strix Halo)

Everything here runs as root (docker, systemd and the root-owned Flash recipe
need it). One swap at a time; every step is logged into the Job the web UI polls.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from pathlib import Path

import config as config_mod
import dsv41
import fetch
import hardware
import memplan
import procs as procs_mod
import winplat

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
DEMO = os.environ.get("SWAPPER_DEMO", "") == "1"
ROOT = Path(__file__).resolve().parent
DEFAULT_STATE = Path("/var/lib/spark-swapper")
FRONT_CONF = Path("/etc/nginx/conf.d/spark-model-front.conf")
FRONT_MARK = "# Written by Spark Swapper"
_SECRETISH = re.compile(r"KEY|TOKEN|SECRET|PASSWORD", re.I)
# A place in a card's command line ("docker_run", llama.cpp "args") that the chosen build, window and switches fill
# with arguments of their own (Engine.fill_slots)
ARG_SLOT = re.compile(r"\{\{ARGS:([a-z0-9_]+)\}\}")
DOCKER_KINDS = ("docker", "sglang-docker")
# No engine phones home: vLLM's usage stats (stats.vllm.ai), Hugging Face's library telemetry, TensorFold's
# release check and anything that honours DO_NOT_TRACK. Every start gets these; a card's env can't turn them back on.
PRIVACY_ENV = {"VLLM_NO_USAGE_STATS": "1", "DO_NOT_TRACK": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
               "TENSORFOLD_NO_UPDATE_CHECK": "1"}
# llama.cpp b10875 (ggml-org/llama.cpp#28334) dropped these for --load-mode, and llama-server exits on an argument
# it doesn't know. Cards saved with them (models added from Hugging Face, site overrides) get the --load-mode
# they stood for.
LLAMA_LOAD_FLAGS = {"--no-mmap": "none", "--mmap": "mmap", "--mlock": "mlock", "-dio": "dio", "--direct-io": "dio",
                    "-ndio": "none", "--no-direct-io": "none"}


def llama_load_args(args: list) -> list[str]:
    """A card's llama-server arguments with the removed load flags written as --load-mode."""
    out: list[str] = []
    for a in args:
        out += ["--load-mode", LLAMA_LOAD_FLAGS[a]] if a in LLAMA_LOAD_FLAGS else [str(a)]
    return out


def key_digest(key: str) -> str:
    """How the HTTPS front's config records which API key it enforces."""
    return hashlib.sha256(key.encode()).hexdigest()


def shown_env(env: dict) -> str:
    """K=V pairs for a log line, with secret-looking values hidden."""
    return " ".join(f"{k}={'•••' if _SECRETISH.search(k) else v}" for k, v in env.items())


def app_version() -> str:
    try:
        return (ROOT / "VERSION").read_text().strip() or "0.0.0"
    except OSError:
        return "0.0.0"


# ─────────────────────────────── helpers ────────────────────────────────

def sh(cmd: list[str], timeout: float = 60, env: dict | None = None,
       input_text: str | None = None, cwd: str | None = None) -> tuple[int, str]:
    """Run a command, return (rc, combined output). Never raises on failure."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                           env=env, input=input_text, cwd=cwd,
                           # no console window flashes up when the Windows app (which has none) runs a command
                           creationflags=winplat.CREATE_NO_WINDOW if winplat.ON_WINDOWS else 0)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout:.0f}s: {' '.join(cmd[:3])}"
    except (FileNotFoundError, NotADirectoryError, PermissionError) as e:
        return 127, str(e)


def is_root() -> bool:
    """Whether this process runs as root (never on Windows, which has no euid)."""
    return hasattr(os, "geteuid") and os.geteuid() == 0


def parked_bytes(zoneinfo: str | None = None, page: int | None = None) -> int:
    """Free pages parked on the kernel's per-CPU lists, which MemAvailable and MemFree both leave out.

    A bulk free (a model server's exit, an image build, a copy) leaves 2–9 GiB there for a minute or two. GB10 engines
    that budget from the host's memory (TensorFold's cuda_memory.zig, the GLM recipe's scripts/memavail.sh) add them
    to MemAvailable, so a start gate that read MemAvailable alone would wait for memory the engine already counts.
    The rule is theirs: under each zone's `pagesets` line, sum every `count:` and every `high_min:`; parked = count -
    high_min pages (count less 512 MiB when the kernel prints no high_min, before 6.7), never below 0; any unreadable
    number counts nothing."""
    if zoneinfo is None:
        try:
            zoneinfo = Path("/proc/zoneinfo").read_text(errors="replace")
        except OSError:
            return 0
    if page is None:
        try:
            page = os.sysconf("SC_PAGE_SIZE")
        except (AttributeError, OSError, ValueError):
            page = 4096
    count = rest = 0
    listed = False
    for row in zoneinfo.splitlines():
        t = row.replace("\r", " ").strip()
        if t == "pagesets":
            listed = True
            continue
        if listed and not (row.startswith("    ") or row.startswith("  vm stats")):
            listed = False
            continue
        if not listed:
            continue
        w = t.split()
        if not w or w[0] not in ("count:", "high_min:"):
            continue
        if len(w) < 2 or not w[1].isdigit():
            return 0
        if w[0] == "count:":
            count += int(w[1])
        else:
            rest += int(w[1])
    if count <= 0:
        return 0
    resting = rest * page if rest > 0 else 512 * 2 ** 20
    return max(0, count * page - resting)


def meminfo() -> dict:
    """The box's memory in GiB: total, available (MemAvailable plus the parked per-CPU pages, as GB10 engines count
    it, at most the total), free (MemFree), and what the available figure is made of (mem_available, parked), with
    the page cache and swap for the Memory tab."""
    if winplat.ON_WINDOWS:
        return winplat.meminfo()
    out = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            out[k] = int(v.split()[0]) / 1048576  # kB -> GiB
    except OSError:
        pass
    total = out.get("MemTotal", 0)
    parked = parked_bytes() / 2 ** 30 if out else 0.0
    avail = out.get("MemAvailable", 0)
    if total:
        avail_all = min(total, avail + parked)
    else:
        avail_all = avail
    return {"total": round(total, 1),
            "available": round(avail_all, 1),
            "free": round(out.get("MemFree", 0), 1),
            "mem_available": round(avail, 1),
            "parked": round(parked, 1),
            "cached": round(out.get("Cached", 0) + out.get("Buffers", 0), 1),
            "swap_used": round(max(0.0, out.get("SwapTotal", 0) - out.get("SwapFree", 0)), 1)}


# The demo (SWAPPER_DEMO=1) has no memory to read, so it makes up a box's: 128 GiB, of which what its tenants hold now
# (the chat model and what runs beside it, as the memory bar counts them) and this much for the system (the OS, Spark
# Swapper, a browser) are in use. Engine.demo_memory works it out.
DEMO_TOTAL_GIB = 128.0
DEMO_SYSTEM_GIB = 5.6
# The fixed figure the demo had before: still what a caller without an engine is told (demo_meminfo), and its share of
# free memory (MemFree; the rest of what's available is page cache the kernel gives back) is the one demo_memory keeps.
DEMO_MEMORY = {"total": 128.0, "available": 97.4, "free": 41.2}


def demo_meminfo(engine=None) -> dict:
    """meminfo() in the demo: what `engine`'s tenants leave of the demo's box (Engine.demo_memory), the figure its
    status shows. A caller without an engine gets the old fixed one."""
    return engine.demo_memory() if isinstance(engine, Engine) else dict(DEMO_MEMORY)


def _tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # our own self-signed nginx front
    return ctx


def http_json(url: str, key: str | None = None, timeout: float = 4,
              body: dict | None = None) -> dict | None:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_tls_context()) as r:
            return json.loads(r.read().decode() or "{}")
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return None


def http_status(url: str, key: str | None = None, timeout: float = 5) -> int | None:
    """Just the HTTP status of a GET (None when nothing answered)."""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout,
                                    context=_tls_context()) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError, TimeoutError):
        return None


def port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def cert_fingerprint(cert_path: Path) -> str | None:
    """SHA-256 of the certificate's DER, as AA:BB:… (what Vision pins)."""
    try:
        pem = Path(cert_path).read_text()
    except OSError:
        return None
    m = re.search(r"-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----", pem, re.S)
    if not m:
        return None
    try:
        der = base64.b64decode("".join(m.group(1).split()))
    except ValueError:
        return None
    return ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())


def served_fingerprint(port: int, host: str = "127.0.0.1", timeout: float = 3) -> str | None:
    """SHA-256 of the certificate whatever answers https on `port` presents, as AA:BB:… — what an app connecting to
    that port must pin. It can differ from this page's own certificate: another site (an OpenClaw setup's nginx, a
    gateway with TLS of its own) can hold the model API's port. None when nothing answers over TLS."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with _tls_context().wrap_socket(raw, server_hostname=None) as tls:
                der = tls.getpeercert(binary_form=True)
    except (OSError, ssl.SSLError, ValueError):
        return None
    return ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest()) if der else None


# ─────────────────────────────── the job ────────────────────────────────

STEP_LABELS = {
    "prepare": "Getting ready",
    "stop": "Stopping the current model",
    "memory": "Waiting for memory to free up",
    "start": "Loading the new model",
    "verify": "Checking it answers (and how fast)",
    "openclaw": "Pointing OpenClaw at it",
    "rollback": "Restoring the previous model",
    "run": "Installing",
    "requires": "Checking what it needs",
    "fetch": "Downloading and setting up",
    "check": "Checking it's ready",
    "scan": "Working out what it uses",
    "remove": "Removing it",
    "refresh": "Updating the page, the disk figures and OpenClaw",
    "context": "Saving the new context window",
    "settings": "Saving the new settings",
    "pictures": "Making room: pictures",
}

# What a card lets you change on the page comes from its catalog entry, never from code:
#   "contexts": [{"tokens", "label", "detail", "pictures", "env", "args"?, "min_free_gib"?, "add_free_gib"?,
#       "add_gpu_gib"?}, …] — the windows it can be served at, each with the recipe settings that window needs
#       ("pictures": whether Qwen-Image fits beside it; "add_free_gib": memory its KV cache needs on top of the build's
#       "min_free_gib"; "add_gpu_gib": the same on top of a Strix Halo card's "gpu_gib"). The card's "context" is the
#       default.
#   "switches": [{"name", "label", "detail", "default", "on": {env}, "off": {env}, "on_args"?, "off_args"?, "warn"?,
#       "needs_hf_token"?, "gated_repo"?, "requires_file"?, "adds_input"?, "experimental"?}, …] — on/off settings, each
#       a set of env values (a recipe) or of arguments (a container).
#   "own_build" {"name", "label", "detail", "size_gb"?, "time"?} with "builds_label", and "variants" marked "choosable"
#       — builds chosen whatever the window (a GGUF card's quantizations): each variant's "fields" go over the card's.
#   "arg_slots": {slot: [arguments]} — what each "{{ARGS:slot}}" in its docker_run (or llama.cpp args) stands for by
#       default; a chosen build ("arg_slots" in its fields), window ("args") or switch ("on_args"/"off_args") puts its
#       own arguments in a slot instead.
#   "memory" and "speed_model" (the memory and speed views: memplan.py) — a build's fields, a window and a switch that
#       is on may each carry their own, which go over the card's key by key (a build changes its weights, not its KV
#       cache), not whole like the other fields.
# The choices are kept in the state dir ("builds", "contexts" and "switches" in state.json) — the site config isn't
# touched — and put into a copy of the card whenever the config is loaded (Engine._with_choices).

# Qwen-Image runs in ComfyUI as the box user's qwen-image.service, started on demand by ~/.local/bin/qwen-image, which
# refuses to start it with less than this much memory available (so it can't push the model under its watchdog's
# floor). Spark Swapper's switch is a flag file the command reads.
PICTURES_UNIT = "qwen-image.service"
PICTURES_NEED_GIB = 22
# What ComfyUI holds once it's loaded (~17 GB): what the memory bar counts while pictures run. The start check keeps
# PICTURES_NEED_GIB, which leaves room to spare.
PICTURES_HOLD_GIB = 16


class SwapFailed(Exception):
    pass


class NotInstalled(ValueError):
    pass


class Job:
    def __init__(self, target: str, source: str | None, steps: list[str]):
        self.id = uuid.uuid4().hex[:10]
        self.kind = "swap"                # swap | context | settings
        self.target = target
        self.source = source
        self.context: int | None = None   # a context or settings job: the window the model is served at afterwards
        self.change: str | None = None    # a settings job: what changes, in words ("abliterated on")
        self.cancel_by: str | None = None # who asked to cancel it: it stops at the next safe point and rolls back
        self.state = "running"          # running | done | failed
        self.error: str | None = None
        self.note: str | None = None
        self.started = time.time()
        self.finished: float | None = None
        self.log: deque[tuple[float, str]] = deque(maxlen=1500)
        self.steps = [{"key": k, "label": STEP_LABELS.get(k, k), "state": "pending",
                       "started": None, "finished": None, "detail": ""} for k in steps]
        self._lock = threading.Lock()

    def say(self, msg: str):
        msg = ANSI.sub("", msg or "").rstrip()
        if not msg:
            return
        with self._lock:
            for line in msg.splitlines():
                self.log.append((time.time(), line))

    def step(self, key: str, state: str, detail: str | None = None):
        with self._lock:
            for s in self.steps:
                if s["key"] == key:
                    s["state"] = state
                    if state == "running" and not s["started"]:
                        s["started"] = time.time()
                    if state in ("done", "failed", "skipped"):
                        s["finished"] = time.time()
                    if detail is not None:
                        s["detail"] = detail
                    return
            # steps can be added late (rollback)
            self.steps.append({"key": key, "label": STEP_LABELS.get(key, key), "state": state,
                               "started": time.time(), "finished": None, "detail": detail or ""})

    def to_dict(self, log_since: int = 0) -> dict:
        with self._lock:
            log = list(self.log)
        return {
            "id": self.id, "kind": self.kind, "target": self.target, "source": self.source, "context": self.context,
            "change": self.change, "state": self.state, "cancel_requested": bool(self.cancel_by), "error": self.error, "note": self.note,
            "started": self.started, "finished": self.finished,
            "steps": self.steps,
            "log_total": len(log),
            "log": [{"t": t, "m": m} for t, m in log[-400:]],
        }


# ─────────────────────────────── the engine ─────────────────────────────

class Engine:
    def __init__(self, config_path: Path, state_dir: Path, catalog_path: Path | None = None,
                 conf_dir: Path | None = None):
        self.config_path = Path(config_path)
        self.catalog_path = Path(catalog_path) if catalog_path else ROOT / "catalog.json"
        self.conf_dir = Path(conf_dir) if conf_dir else self.config_path.parent
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.version = app_version()
        site = config_mod.load_site(self.config_path)   # a broken config stops here, loudly
        self._site = site                               # reloads reuse it: edits to the file apply on restart
        # Model weights and llama.cpp builds live outside the 0700 state dir so a
        # sandboxed (unprivileged) llama-server can read them.
        self.runtime_dir = Path(os.environ.get("SWAPPER_RUNTIME") or site.get("runtime_dir") or (
            "/var/lib/spark-swapper-runtime" if self.state_dir == DEFAULT_STATE else self.state_dir / "runtime"))
        # llama.cpp cards run as systemd units on Linux; as detached processes on Windows (procs.py)
        self.procs = procs_mod.ProcessRunner(self.state_dir)
        if DEMO:
            # the Windows edition is always the Strix Halo catalog, so its demo is too unless another is asked for
            self.platform = os.environ.get("SWAPPER_DEMO_PLATFORM") or (
                hardware.AMD_STRIX_HALO if winplat.IS_WINDOWS else hardware.NVIDIA_GB10)
            self.platform_evidence = "demo"
            self.platform_label, self.platform_short = hardware.label(self.platform), hardware.short(self.platform)
        else:
            self.platform, self.platform_evidence = hardware.detect(sh, site.get("platform"))
            # What the page, the log and connection codes call this box. The Windows edition's platform is the Strix
            # Halo catalog whatever the PC, so another PC is called what it is (its GPU).
            self.platform_label, self.platform_short = hardware.names(self.platform)
        self.cfg = self._merged(self.load_custom())
        self.job: Job | None = None
        self._swap_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._status_cache: tuple[float, dict] | None = None
        self._install_cache: dict[str, tuple[float, dict]] = {}
        self._label_cache: dict[tuple[str, str], str] = {}   # (recipe dir, git HEAD) -> the image tag it runs
        self._mtp_cache: dict[str, bool] = {}
        self._need_memo: dict[tuple, dict] = {}       # _row_needs, until the config is loaded again
        self._need_base: dict | None = None
        self.disk_sizes: dict[str, int] = {}   # bytes each installed model takes, filled in by storage.Storage
        self.deleting: str | None = None       # the model being deleted: it can't be switched to meanwhile
        self.measuring: str | None = None      # the model whose speed is being measured again
        self._demo_removed: set[str] = set()   # demo mode only: models "deleted" in this run
        import voice as voice_mod              # the Voice tab (imported here: it imports this module)
        self.voice = voice_mod.Voice(self)
        import media as media_mod              # the Images and Video tabs (the same)
        self.images = media_mod.Media(self, "images")
        self.videos = media_mod.Media(self, "videos")
        self.music = media_mod.Media(self, "music")          # the Music tab (DGX Spark: vLLM-Omni, ACE-Step 1.5)
        self.threed = media_mod.Media(self, "threed")        # the 3D tab (DGX Spark: Sandflow's Dust on vLLM)
        import memwatch as memwatch_mod        # the Memory tab's sampler (started by the app, or the first read)
        self.memwatch = memwatch_mod.MemWatch(self)
        import crashlog as crashlog_mod        # its ring on disk, the boot record and the crash-log bundle
        self.crashlog = crashlog_mod.CrashLog(self.state_dir)
        import lowmem as lowmem_mod            # the last-resort low-memory guard (started by the app beside memwatch)
        self.lowmem = lowmem_mod.LowMemGuard(self)
        self.last_crash: dict | None = None    # the previous boot's unclean end (check_previous_boot), for the banner

    # ── persistent state ──
    @property
    def _state_file(self) -> Path:
        return self.state_dir / "state.json"

    def load_state(self) -> dict:
        try:
            return json.loads(self._state_file.read_text())
        except (OSError, ValueError):
            return {}

    def save_state(self, **kv):
        with self._state_lock:
            st = self.load_state()
            st.update(kv)
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(st, indent=2))
            winplat.replace_file(tmp, self._state_file)

    def update_state(self, key: str, fn):
        """Read-modify-write one top-level state entry under the lock."""
        with self._state_lock:
            st = self.load_state()
            st[key] = fn(st.get(key))
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(st, indent=2))
            winplat.replace_file(tmp, self._state_file)
            return st[key]

    # ── models added from Hugging Face on the page ──
    @property
    def custom_file(self) -> Path:
        return self.state_dir / "custom_models.json"

    def load_custom(self) -> dict:
        d = config_mod.load_json(self.custom_file, {})
        return d if isinstance(d, dict) else {}

    def _save_custom(self, models: dict):
        tmp = self.custom_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(models, indent=2))
        winplat.replace_file(tmp, self.custom_file)

    def _merged(self, custom: dict) -> dict:
        """The effective config for `custom` models, from the site config this process started with (so a
        half-edited file, or a changed API key, never takes effect behind a running Swapper's back)."""
        return self._with_choices(self._for_edition(config_mod.merge(
            self._site, config_mod.load_json(self.catalog_path, {}) or {}, self.platform, custom)))

    def _for_edition(self, cfg: dict) -> dict:
        """The Windows edition runs llama.cpp cards only (no Docker, recipes or vLLM there), and of the voices only
        the ones inside Vision Server and the downloaded recognizers, which it keeps as plain files (the Hugging Face
        cache's symlinked layout needs Developer Mode there): NVIDIA's speech NIMs are containers."""
        if not self.windows_edition:
            return cfg
        cfg["models"] = {k: m for k, m in (cfg.get("models") or {}).items() if m.get("kind") == "llamacpp"}
        cfg["voices"] = {k: v for k, v in (cfg.get("voices") or {}).items()
                         if v.get("kind") in ("builtin", "hf-transducer")}
        cfg["profiles"] = {k: p for k, p in (cfg.get("profiles") or {}).items()
                           if (p.get("entry") or {}).get("kind") == "llamacpp"}
        for section in ("images", "videos", "music", "threed"):   # stable-diffusion.cpp's sd-server only: no Docker here
            cfg[section] = {k: e for k, e in (cfg.get(section) or {}).items() if e.get("kind") == "sdcpp"}
        return cfg

    # ── context windows and switches chosen on the page ──
    def context_choices(self) -> dict:
        d = self.load_state().get("contexts")
        return d if isinstance(d, dict) else {}

    def switch_choices(self) -> dict:
        d = self.load_state().get("switches")
        return d if isinstance(d, dict) else {}

    def build_choices(self) -> dict:
        d = self.load_state().get("builds")
        return d if isinstance(d, dict) else {}

    @staticmethod
    def contexts_of(m: dict) -> list[dict]:
        """The windows a card can be served at (its catalog "contexts"), or [] when its window is fixed."""
        c = m.get("contexts") if m else None
        return [x for x in c if isinstance(x, dict) and isinstance(x.get("tokens"), int)
                and not isinstance(x.get("tokens"), bool)] if isinstance(c, list) else []

    @classmethod
    def context_profile(cls, m: dict, tokens) -> dict | None:
        return next((c for c in cls.contexts_of(m) if c["tokens"] == tokens), None) if isinstance(tokens, int) else None

    @staticmethod
    def switches_of(m: dict) -> list[dict]:
        """The on/off settings a card offers (its catalog "switches")."""
        s = m.get("switches") if m else None
        return [x for x in s if isinstance(x, dict) and isinstance(x.get("name"), str) and x["name"]] \
            if isinstance(s, list) else []

    @staticmethod
    def variants_of(m: dict) -> dict:
        """A card's other builds ("variants": name → {"label", "fields"}): a window can name one, and the card then runs
        from that build's checkout and container (Flash Next's 512K and 1M windows run its long-context build)."""
        v = m.get("variants") if m else None
        return {k: x for k, x in v.items() if isinstance(x, dict) and isinstance(x.get("fields"), dict)} \
            if isinstance(v, dict) else {}

    @classmethod
    def builds_of(cls, m: dict) -> dict:
        """The builds a card lets the page choose between whatever the window (its quantizations): name → info, the
        card's own build first. The own build is the card as the catalog gives it, named and labelled by its
        "own_build"; the others are its "variants" marked "choosable", whose fields go over the card's. {} when the
        card has no such choice."""
        own = m.get("own_build") if m else None
        if not isinstance(own, dict) or not isinstance(own.get("name"), str) or not own["name"]:
            return {}
        out = {own["name"]: {**own, "own": True}}
        out.update({k: v for k, v in cls.variants_of(m).items() if v.get("choosable") and k != own["name"]})
        return out

    @classmethod
    def builds_by_size(cls, m: dict) -> list[tuple[str, dict]]:
        """builds_of(m) as the page lists them: smallest first (4-bit before 8-bit), whichever is the default."""
        def size(item):
            gb = item[1].get("size_gb")
            return gb if isinstance(gb, (int, float)) and not isinstance(gb, bool) else float("inf")
        return sorted(cls.builds_of(m).items(), key=size)

    @staticmethod
    def _slot_lists(d) -> dict:
        """{slot: [arguments]} out of a catalog "arg_slots", "args", "on_args" or "off_args" (strings only)."""
        return {k: [str(a) for a in v] for k, v in d.items() if isinstance(k, str) and isinstance(v, list)} \
            if isinstance(d, dict) else {}

    @staticmethod
    def _layered(m: dict, over: dict) -> dict:
        """`over`'s "memory" and "speed_model" laid over card `m`'s key by key, to update the card with: a build,
        window or switch changes a few of those numbers (its weights, its KV cache, its drafter), not all of them."""
        return {obj: {**(m[obj] if isinstance(m.get(obj), dict) else {}), **copy.deepcopy(over[obj])}
                for obj in ("memory", "speed_model") if isinstance(over.get(obj), dict)}

    @staticmethod
    def fill_slots(args: list, slots: dict) -> list:
        """A command line with each "{{ARGS:slot}}" element replaced by that slot's arguments (none when the slot is
        empty). The card's "arg_slots" give each slot's default; the chosen build, window and switches fill theirs in."""
        out = []
        for a in args:
            hit = ARG_SLOT.fullmatch(a) if isinstance(a, str) else None
            out += slots.get(hit.group(1), []) if hit else [a]
        return out

    def _apply_choices(self, m: dict, chosen: int | None, saved: dict | None, build: str | None = None) -> dict:
        """A copy of catalog card `m` as build `build` (one of its builds_of; its own build when None or not offered),
        served at window `chosen` (its default when None or not offered) with switches `saved` (name → on; defaults
        for the rest): the build's fields, then the variant's fields when that window names one, the recipe settings
        each choice needs in its env, the arguments each puts in the command line's {{ARGS:slot}} places, the window
        as its context, `switches_on` and the inputs it takes."""
        contexts, switches, builds = self.contexts_of(m), self.switches_of(m), self.builds_of(m)
        m = copy.deepcopy(m)
        env = dict(m.get("env") or {})
        slots = self._slot_lists(m.get("arg_slots"))
        if builds:
            name = build if build in builds else next(iter(builds))
            if not builds[name].get("own"):
                fields = copy.deepcopy(builds[name]["fields"])
                env.update({k: str(v) for k, v in (fields.pop("env", None) or {}).items()})
                slots.update(self._slot_lists(fields.pop("arg_slots", None)))
                fields.update(self._layered(m, fields))
                m.update({k: v for k, v in fields.items()
                          if k not in ("contexts", "switches", "variants", "key", "own_build")})
            m["build"] = name
        if contexts:
            profile = self.context_profile(m, chosen) or self.context_profile(m, m.get("context"))
            if profile:
                variant = self.variants_of(m).get(profile.get("variant") or "")
                if variant:
                    fields = copy.deepcopy(variant["fields"])
                    env.update({k: str(v) for k, v in (fields.pop("env", None) or {}).items()})
                    slots.update(self._slot_lists(fields.pop("arg_slots", None)))
                    fields.update(self._layered(m, fields))
                    m.update({k: v for k, v in fields.items() if k not in ("contexts", "switches", "variants", "key")})
                m["variant"] = profile.get("variant") if variant else None
                m.update(self._layered(m, profile))       # the window's KV cache, say
                drop = {k for c in contexts for k in (c.get("env") or {})}
                env = {**{k: v for k, v in env.items() if k not in drop}, **(profile.get("env") or {})}
                slots.update(self._slot_lists(profile.get("args")))
                m["context"] = profile["tokens"]
                # OpenClaw is told the window the model really serves, and its name says so ("… 256K ctx)")
                m["openclaw_context"] = profile["tokens"]
                if isinstance(m.get("openclaw_model_name"), str):
                    label = profile.get("label") or self.context_label(profile["tokens"])
                    m["openclaw_model_name"] = re.sub(r"\b\d+[KM] ctx\b", f"{label} ctx", m["openclaw_model_name"])
                if isinstance(profile.get("min_free_gib"), (int, float)):
                    m["min_free_gib"] = profile["min_free_gib"]
                # a longer window needs room for its KV cache on top of what the build needs (llama.cpp's windows)
                if isinstance(profile.get("add_free_gib"), (int, float)) and isinstance(m.get("min_free_gib"), (int, float)):
                    m["min_free_gib"] = m["min_free_gib"] + profile["add_free_gib"]
                # …and on a Strix Halo, GPU memory for it (the check before a llama.cpp card starts)
                if isinstance(profile.get("add_gpu_gib"), (int, float)) and isinstance(m.get("gpu_gib"), (int, float)):
                    m["gpu_gib"] = m["gpu_gib"] + profile["add_gpu_gib"]
                # a window that serves fewer chats at once than the published "across N" figure drops it
                perf = m.get("perf")
                if isinstance(profile.get("streams"), int) and isinstance(perf, dict) \
                        and isinstance(perf.get("concurrency"), int) and perf["concurrency"] > profile["streams"]:
                    m["perf"] = {k: v for k, v in perf.items() if k not in ("decode_concurrent", "concurrency")}
        if switches:
            saved = saved if isinstance(saved, dict) else {}
            on = {s["name"]: saved[s["name"]] if isinstance(saved.get(s["name"]), bool) else bool(s.get("default"))
                  for s in switches}
            for s in switches:
                env.update({k: str(v) for k, v in (s.get("on" if on[s["name"]] else "off") or {}).items()})
                slots.update(self._slot_lists(s.get("on_args" if on[s["name"]] else "off_args")))
                if on[s["name"]]:
                    m.update(self._layered(m, s))         # a drafter's memory and speed-up count only while it's on
            m["switches_on"] = on
            if isinstance(m.get("openclaw_model_name"), str):
                m["openclaw_model_name"] += "".join(s["name_suffix"] for s in switches
                                                    if on[s["name"]] and isinstance(s.get("name_suffix"), str))
            inputs = list(m.get("inputs") or [])
            inputs += [s["adds_input"] for s in switches if on[s["name"]] and s.get("adds_input")
                       and s["adds_input"] not in inputs]
            if inputs:
                m["inputs"] = inputs
        for field in ("docker_run", "args", "spec_args"):
            if isinstance(m.get(field), list):
                m[field] = self.fill_slots(m[field], slots)
        m["env"] = env
        return m

    def _with_choices(self, cfg: dict) -> dict:
        """Put each card's chosen build, window and switches into it (_apply_choices). Where nothing was chosen, the
        card's defaults apply."""
        models = cfg.get("models") or {}
        ctx_choice, sw_choice, b_choice = self.context_choices(), self.switch_choices(), self.build_choices()
        for key, m in list(models.items()):
            if self.contexts_of(m) or self.switches_of(m) or self.builds_of(m) or m.get("arg_slots"):
                models[key] = self._apply_choices(m, ctx_choice.get(key), sw_choice.get(key), b_choice.get(key))
        return cfg

    def _base_model(self, key: str) -> dict | None:
        """Card `key` as the catalog and site config give it, before any choice made on the page."""
        return config_mod.merge(self._site, config_mod.load_json(self.catalog_path, {}) or {}, self.platform,
                                self.load_custom())["models"].get(key)

    def preview(self, key: str, tokens: int | None, switches: dict | None, build: str | None = None) -> dict | None:
        """Card `key` as it would be with window `tokens`, switches `switches` and build `build` (by default the one
        chosen now). Nothing is saved."""
        base = self._base_model(key)
        if build is None:
            build = self.build_choices().get(key)
        return self._apply_choices(base, tokens, switches, build) if base else None

    def variant_model(self, key: str, variant: str) -> dict | None:
        """Card `key` as its `variant` build: one of the builds the page chooses between (at the window it has now),
        or a window's own build (served at the first window that uses it)."""
        m = self.models.get(key)
        if m and variant in self.builds_of(m):
            return self.preview(key, m.get("context"), m.get("switches_on"), build=variant)
        tokens = next((c["tokens"] for c in self.contexts_of(m) if c.get("variant") == variant), None) if m else None
        if tokens is None:
            return None
        return self.preview(key, tokens, m.get("switches_on"))

    def variant_label(self, m: dict, variant: str) -> str:
        info = self.builds_of(m).get(variant) or self.variants_of(m).get(variant) or {}
        return str(info.get("label") or variant)

    def variant_installed(self, key: str, variant: str) -> bool:
        """Whether build `variant` of card `key` is installed (its ready checks pass), cached like install_state:
        the page asks about every build of a card on each refresh, and some checks ask docker."""
        if DEMO:
            return False
        now = time.time()
        hit = self._install_cache.get(f"{key}@{variant}")
        if hit and now - hit[0] < 20:
            return hit[1]["installed"]
        vm = self.variant_model(key, variant)
        ready = ((vm or {}).get("install") or {}).get("ready") or []
        ok = bool(vm and ready and all(self._ready(vm, c)[0] for c in ready))
        self._install_cache[f"{key}@{variant}"] = (now, {"installed": ok, "detail": ""})
        return ok

    def _choose(self, key: str, tokens: int | None = None, switches: dict | None = None, build: str | None = None):
        if tokens is not None:
            self.update_state("contexts", lambda d: {**(d if isinstance(d, dict) else {}), key: tokens})
        if switches is not None:
            self.update_state("switches", lambda d: {**(d if isinstance(d, dict) else {}), key: dict(switches)})
        if build is not None:
            self.update_state("builds", lambda d: {**(d if isinstance(d, dict) else {}), key: build})
        self.reload_models()

    def needs_hf_token(self, m: dict) -> bool:
        """A switch that is on downloads something gated (the abliteration overlay, say)."""
        on = m.get("switches_on") or {}
        return any(on.get(s["name"]) and s.get("needs_hf_token") for s in self.switches_of(m))

    def _switch_unsupported(self, m: dict, s: dict) -> str | None:
        """Why the recipe checkout card `m` runs from can't do switch `s` (a file the switch needs is missing)."""
        if not s.get("requires_file") or DEMO or not m.get("dir") or (Path(m["dir"]) / s["requires_file"]).exists():
            return None
        if m.get("variant"):
            label = next((c.get("label") for c in self.contexts_of(m) if c["tokens"] == m.get("context")), "")
            return (f"{s.get('label', s['name'])} isn't available at {label or 'this window'}: "
                    f"{self.variants_of(m)[m['variant']].get('label', 'that build')} doesn't have it.")
        return (f"{s.get('label', s['name'])} needs a newer {m['title']} recipe than the one on this box. "
                "Press Update recipe… in the card's Details first.")

    @staticmethod
    def _checkpoint_fetched(hub: Path, s: dict) -> bool:
        """A switch's own checkpoint (its "fetch") is ready: the file its "done" names (a weights overlay the fetch
        builds), else a snapshot in the cache with its marker file (or config.json)."""
        f = s.get("fetch") or {}
        if f.get("done"):
            return Path(f["done"]).is_file()
        snaps = hub / f.get("checkpoint", "") / "snapshots"
        marker = f.get("marker") or "config.json"
        return bool(f.get("checkpoint")) and snaps.is_dir() and any((p / marker).is_file() for p in snaps.iterdir())

    def _fetch_switch_checkpoints(self, m: dict, home: str, env: dict, job: Job):
        """A switch that is on and serves weights of its own (the vLLM recipe's ABLIT=1: a ~99 GiB gated checkpoint;
        GLM-5.3-Flash's abliterated overlay) gets them before the start, once: its "fetch" command runs in the recipe's
        folder, as the user the recipe runs as."""
        on = m.get("switches_on") or {}
        hub = Path(home) / ".cache/huggingface/hub"
        for s in self.switches_of(m):
            f = s.get("fetch")
            if not f or not on.get(s["name"]) or DEMO or self._checkpoint_fetched(hub, s):
                continue
            if s.get("needs_hf_token") and not env.get("HF_TOKEN"):
                raise SwapFailed(self.switch_blocker(m, s) or f"{s.get('label', s['name'])} needs a Hugging Face token.")
            job.say(f"{s.get('label', s['name'])}: " + (f.get("say") or f"downloading its checkpoint first "
                    f"({f.get('size', 'large')}, once) — this can take an hour"))
            logfile = self.state_dir / f"fetch-{s['name']}-{job.id}.log"
            argv, penv = (self.run_cmd(m, list(f["cmd"]), env) if m.get("kind") == "recipe-script"
                          else (list(f["cmd"]), env))
            with open(logfile, "w") as fh:
                proc = subprocess.Popen(argv, cwd=m["dir"], env=penv, stdout=fh, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, start_new_session=True)
                deadline = time.time() + float(f.get("timeout", 21600))
                while proc.poll() is None:
                    if job.cancel_by or time.time() > deadline:
                        try:
                            os.killpg(proc.pid, 15)
                        except OSError:
                            pass
                        proc.wait(timeout=30)
                        self.check_cancel(job)
                        raise SwapFailed(f"{s.get('label', s['name'])}: the {f.get('what', 'download')} timed out.")
                    time.sleep(1)
            if proc.returncode != 0 or not self._checkpoint_fetched(hub, s):
                tail = logfile.read_text(errors="replace")[-600:]
                gate = (f" Accept its terms at https://huggingface.co/{s['gated_repo']} (signed in to the account "
                        "whose token is saved)." if s.get("gated_repo") else "")
                raise SwapFailed(f"{s.get('label', s['name'])}: the {f.get('what', 'download')} failed "
                                 f"(exit {proc.returncode}).{gate}\n{tail}")
            job.say(f"{s.get('label', s['name'])}: " + (f.get("said") or "checkpoint downloaded."))

    def switch_blocker(self, m: dict, s: dict) -> str | None:
        """Why switch `s` of card `m` can't be turned on yet, or None."""
        unsupported = self._switch_unsupported(m, s)
        if unsupported:
            return unsupported
        if s.get("needs_hf_token") and not self.hf_token() and not DEMO:
            gate = f" after accepting its terms at https://huggingface.co/{s['gated_repo']} (signed in)" \
                if s.get("gated_repo") else ""
            return (f"{s.get('label', s['name'])} downloads a gated file from Hugging Face, so it needs a token: save "
                    f"one on the Settings tab ▸ Hugging Face{gate}.")
        return None

    # ── what changed, for the page (a small rotating file next to the state) ──
    @property
    def activity_file(self) -> Path:
        return self.state_dir / "activity.log"

    def activity(self, msg: str):
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {ANSI.sub('', msg).strip()}\n"
        with self._state_lock:
            try:
                f = self.activity_file
                if f.exists() and f.stat().st_size > 256 * 1024:
                    f.write_text("".join(f.read_text(errors="replace").splitlines(keepends=True)[-500:]))
                with f.open("a") as fh:
                    fh.write(line)
            except OSError:
                pass

    def activity_tail(self, n: int = 60) -> list[str]:
        try:
            return self.activity_file.read_text(errors="replace").splitlines()[-n:]
        except OSError:
            return []

    def _apply(self, new: dict):
        """Swap a new config in. The installer and the storage scanner keep a reference to `self.cfg`, so it is
        updated in place, a key at a time (never cleared first): request threads read self.cfg["models"]."""
        for k in [k for k in self.cfg if k not in new]:
            del self.cfg[k]
        self.cfg.update(new)
        self._need_memo, self._need_base = {}, None
        self.forget_install_cache()

    def reload_models(self):
        self._apply(self._merged(self.load_custom()))

    def add_custom_model(self, key: str, entry: dict):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", key):
            raise ValueError("bad model key")
        if key in self.models and self.models[key].get("source") != "custom":
            raise ValueError(f"{key} is already a catalog model")
        with self._state_lock:
            custom = self.load_custom()
            custom[key] = entry
            new = self._merged(custom)       # can fail: nothing is written until it has worked
            self._save_custom(custom)
        self._apply(new)

    def remove_custom_model(self, key: str):
        with self._state_lock:
            custom = self.load_custom()
            if custom.pop(key, None) is None:
                return
            new = self._merged(custom)
            self._save_custom(custom)
        self._apply(new)

    # ── Hugging Face cache ──
    def hf_hubs(self) -> list[Path]:
        """The Hugging Face caches models may be in: the box user's first (recipes run as that
        user), then root's (the original Flash recipe runs as root), then $HF_HOME."""
        hubs = []
        for h in (self.home, "/root"):
            p = Path(h) / ".cache/huggingface/hub"
            if p not in hubs:
                hubs.append(p)
        if os.environ.get("HF_HOME"):
            p = Path(os.environ["HF_HOME"]) / "hub"
            if p not in hubs:
                hubs.append(p)
        return hubs

    def hf_hub(self) -> Path:
        """Where the Swapper downloads to: the box user's cache, which every recipe reads."""
        return Path(self.home) / ".cache/huggingface/hub"

    def hf_status(self, repo: str, revision: str | None = None, home: str | None = None, include=None) -> dict:
        """Is `repo` fully downloaded (or, with `include`, the files of it that match)? In the cache of
        `home`, or — by default — the box user's: the one the containers mount and the recipes read.
        (A copy under /root or $HF_HOME isn't theirs.)"""
        hubs = [Path(home) / ".cache/huggingface/hub"] if home else [self.hf_hub()]
        best = None
        for hub in hubs:
            st = fetch.hf_snapshot_status(hub, repo, revision, include)
            st["hub"] = str(hub)
            if st["complete"]:
                return st
            if best is None or (st["present"] and not best["present"]):
                best = st
        return best or {"present": False, "complete": False, "detail": f"{repo} isn't downloaded"}

    def carry_pins(self) -> list[str]:
        """A download pinned to a commit Hugging Face no longer has (its repo's history was rewritten) is pinned anew
        in the catalog, which lists the old commit as "carry_from" when the files are the same: what is already on the
        disk at the old commit is linked into the new one, so nothing is downloaded again and a container finds the
        files where the new pin says. Returns "repo@commit" for each snapshot that was carried."""
        if DEMO:
            return []
        done, owner = [], self.box_owner()
        for key, m in self.models.items():
            # the card as the catalog gives it: its own build's download too, whichever build is chosen now
            base = self._base_model(key) or m
            installs = [base.get("install") or {}] + [(v["fields"].get("install") or {})
                                                       for v in self.variants_of(base).values()]
            for step in (s for inst in installs for s in inst.get("steps") or []):
                olds = step.get("carry_from") if step.get("do") == "hf_snapshot" else None
                repo, rev, include = step.get("repo"), step.get("revision"), step.get("include") or None
                if not olds or not repo or not rev or self.hf_status(repo, rev, include=include)["complete"]:
                    continue
                for old in olds:
                    try:
                        n = fetch.hf_carry_snapshot(self.hf_hub(), repo, old, rev, include, owner)
                    except (OSError, fetch.FetchError) as e:
                        self.activity(f"{m['title']}: couldn't link its download at {old[:8]} into {rev[:8]}: {e}")
                        continue
                    if n:
                        self.activity(f"{m['title']}: {repo} moved from commit {old[:8]} to {rev[:8]} (the same "
                                      f"files); linked the {n} already downloaded, nothing to fetch again")
                        done.append(f"{repo}@{rev}")
                        self.forget_install_cache()
                        break
        return done

    def hf_token_source(self) -> tuple[str | None, str | None]:
        """(token, where it came from): the one saved on the Settings tab, else the site config's
        "hf_token", the service's HF_TOKEN, or the box user's own `hf auth login`."""
        for source, tok in (("settings", self.load_state().get("hf_token")), ("config", self.cfg.get("hf_token")),
                            ("environment", os.environ.get("HF_TOKEN"))):
            if tok:
                return str(tok), source
        for rel in (".cache/huggingface/token", ".huggingface/token"):
            try:
                tok = (Path(self.home) / rel).read_text().strip()
            except OSError:
                continue
            if tok:
                return tok, "the box user's Hugging Face login"
        return None, None

    def hf_token(self) -> str | None:
        return self.hf_token_source()[0]

    def ngc_key_source(self) -> tuple[str | None, str | None]:
        """(NGC API key, where it came from): the one saved on the Settings tab, else the site config's
        "ngc_api_key" or the service's NGC_API_KEY. NVIDIA's registry (nvcr.io) and its speech NIMs need it."""
        for source, key in (("settings", self.load_state().get("ngc_api_key")), ("config", self.cfg.get("ngc_api_key")),
                            ("environment", os.environ.get("NGC_API_KEY"))):
            if key:
                return str(key), source
        return None, None

    def ngc_key(self) -> str | None:
        return self.ngc_key_source()[0]

    def box_owner(self) -> tuple[int, int] | None:
        """(uid, gid) of the box's user when the Swapper runs as root: files it puts in that
        user's home are handed to them, so the recipes (which run as them) can use them."""
        if self.user == "root" or not is_root():
            return None
        try:
            import pwd
            pw = pwd.getpwnam(self.user)
        except (KeyError, ImportError):
            return None
        return pw.pw_uid, pw.pw_gid

    @property
    def models(self) -> dict:
        return self.cfg["models"]

    @property
    def key(self) -> str:
        return self.cfg.get("api_key", "vllm-local")

    @property
    def api_port(self) -> int:
        return int(self.cfg.get("api_port", 8888))

    @property
    def user(self) -> str:
        return (self.cfg.get("openclaw") or {}).get("user") or "root"

    @property
    def home(self) -> str:
        return config_mod.site_values(self.cfg)["HOME"]

    @property
    def models_dir(self) -> Path:
        return self.runtime_dir / "models"

    @staticmethod
    def own_key(m: dict) -> bool:
        """Whether the model's server checks the API key itself. Recipe scripts
        whose servers can't (TensorFold 27B, Nemotron) rely on the HTTPS front."""
        if "own_key" in m:
            return bool(m["own_key"])
        return m["kind"] != "recipe-script"

    def updating(self) -> bool:
        """A self-update has been handed to deploy/update.sh and hasn't reported back."""
        try:
            r = json.loads((self.state_dir / "update-result.json").read_text())
        except (OSError, ValueError):
            return False
        return r.get("state") == "running" and time.time() - (r.get("started") or 0) < 1800

    def hostname(self) -> str:
        return os.uname().nodename if hasattr(os, "uname") else socket.gethostname()

    # ── observation ──
    def running_containers(self) -> set[str]:
        if self.windows_edition:     # no Docker: and a stopped Docker Desktop would hold up every poll
            return set()
        rc, out = sh(["docker", "ps", "--format", "{{.Names}}"], timeout=15)
        return set(out.split()) if rc == 0 else set()

    def active_units(self) -> set[str]:
        """Our llama.cpp units that systemd says are running (or starting)."""
        if not any(m["kind"] == "llamacpp" for m in self.models.values()):
            return set()
        if self.llama_runner == "process":
            return self.procs.active()
        rc, out = sh(["systemctl", "list-units", "--type=service", "--all", "--no-legend", "--plain",
                      "swapper-llama-*"], timeout=10)
        units = set()
        if rc == 0:
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 4 and parts[2] in ("active", "activating", "reloading"):
                    units.add(parts[0].removesuffix(".service"))
        return units

    def container_exists(self, name: str) -> bool:
        return sh(["docker", "inspect", name], timeout=15)[0] == 0

    @staticmethod
    def docker_args(m: dict) -> list[str]:
        """The docker run arguments for a docker card: its own, with the engines' phone-home switched off first."""
        return [a for k, v in PRIVACY_ENV.items() for a in ("-e", f"{k}={v}")] + list(m.get("docker_run") or [])

    @classmethod
    def args_hash(cls, m: dict) -> str:
        return hashlib.sha256(json.dumps(cls.docker_args(m)).encode()).hexdigest()[:16]

    def container_current(self, m: dict) -> bool:
        """Whether the existing container was created with the docker_run we'd
        use now. Containers we made carry a hash label; older ones (made by 1.x
        or by hand) are kept unless they use a different API key or port."""
        rc, out = sh(["docker", "inspect", "-f", '{{index .Config.Labels "swapper.args"}}|{{json .Args}}',
                      m["container"]], timeout=15)
        if rc != 0:
            return False
        label, _, args_json = out.partition("|")
        if label and label != "<no value>":
            return label == self.args_hash(m)
        try:
            args = json.loads(args_json) or []
        except ValueError:
            return True

        def val(flag):
            return args[args.index(flag) + 1] if flag in args and args.index(flag) + 1 < len(args) else None
        return val("--api-key") in (None, self.key) and val("--port") in (None, str(self.api_port))

    def memory_holders(self, limit: int = 6) -> list[dict]:
        """What holds the most memory now (containers, then processes outside one): [{"name", "gib"}]. Never raises."""
        try:
            return self.memwatch.holders(limit)
        except Exception:  # noqa: BLE001
            return []

    def image_exists(self, name: str) -> bool:
        return sh(["docker", "image", "inspect", name], timeout=15)[0] == 0

    @staticmethod
    def git_head(d: Path) -> str:
        """The commit a checkout has out (read from .git, so no git runs as root in the box user's repository)."""
        try:
            head = (d / ".git" / "HEAD").read_text().strip()
            if head.startswith("ref: "):
                ref = head[5:]
                p = d / ".git" / ref
                if p.is_file():
                    return p.read_text().strip()
                for line in (d / ".git" / "packed-refs").read_text().splitlines():
                    if line.endswith(" " + ref):
                        return line.split()[0]
                return ""
            return head
        except OSError:
            return ""

    def git_head_ready(self, check: dict) -> tuple[bool, str]:
        """A recipe the card pins to a commit whose scripts changed but whose engine image didn't (so the image check
        alone would pass): the checkout must have that commit out, or an Update is asked for before the next start."""
        d = Path(check.get("git_head") or "")
        want = str(check.get("ref") or "")
        have = self.git_head(d)
        if not have:
            return False, f"recipe not at {d}"
        if want and not have.startswith(want) and not want.startswith(have):
            return False, f"the recipe is at {have[:8]}, the card pins {want[:8]} — press Update"
        return True, ""

    def recipe_image_ready(self, check: dict, m: dict | None = None) -> tuple[bool, str]:
        """A recipe whose engine image is tagged with a hash of its own inputs (the GLM recipe's
        tensorfold-glm53-spark:<patch hash>): the recipe says which tag it would run ("label_cmd", run in its folder,
        prints the hash) and the image must exist with that tag and that label. Without it a switch would build the
        engine — about an hour — inside the start. The recipe's answer is kept per checkout (its git HEAD)."""
        repo = check["recipe_image"]
        d = Path(check.get("dir") or "")
        if not (d / ".git").exists() and not d.is_dir():
            return False, f"recipe not at {d}"
        head = ""
        try:
            head_ref = (d / ".git" / "HEAD").read_text().strip()
            if head_ref.startswith("ref: "):
                head = (d / ".git" / head_ref[5:]).read_text().strip()
            else:
                head = head_ref
        except OSError:
            pass
        key = (str(d), head)
        tag = self._label_cache.get(key)
        if tag is None:
            # as the recipe's own user (it sources the recipe's config, and local.sh if there is one)
            argv, env = self.run_cmd(m or {}, [str(x) for x in check.get("label_cmd") or []],
                                     (m or {}).get("env") or {})
            rc, out = sh(argv, timeout=60, cwd=str(d), env=env)
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            tag = lines[-1] if rc == 0 and lines and re.fullmatch(r"[0-9a-f]{8,64}", lines[-1]) else ""
            if tag:
                self._label_cache[key] = tag
        if not tag:
            return False, f"can't tell which {repo} image the recipe runs"
        image = f"{repo}:{check.get('tag_prefix', '')}{tag}"
        rc, out = sh(["docker", "image", "inspect", "-f",
                      "{{index .Config.Labels \"%s\"}}" % (check.get("label") or "tf.patches"), image], timeout=15)
        if rc != 0:
            return False, f"engine image {image} not built yet"
        if check.get("label") and out.strip() != tag:
            return False, f"engine image {image} carries another label"
        return True, ""

    def model_running(self, key: str, containers: set[str], units: set[str]) -> bool:
        m = self.models[key]
        if m["kind"] == "llamacpp":
            return m.get("unit") in units
        return bool(m.get("container")) and (m["container"] in containers or
               any(name in containers for name in m.get("legacy_containers") or []))

    def served(self) -> dict | None:
        d = http_json(f"http://127.0.0.1:{self.api_port}/v1/models", self.key, timeout=3)
        if not d or not d.get("data"):
            return None
        m = d["data"][0]
        # The window the server was started with: vLLM and SGLang report it as max_model_len, llama.cpp as meta.n_ctx
        # (its --ctx-size). meta.n_ctx_train beside it is only the model's training length, and meta is null while
        # llama.cpp loads the model.
        ctx = m.get("max_model_len")
        if ctx is None:
            # ds4-server and OpenRouter-style lists: context_length
            for name in ("context_length", "max_context_length"):
                v = m.get(name)
                if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                    ctx = v
                    break
        if ctx is None:
            meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
            n_ctx = meta.get("n_ctx")
            ctx = n_ctx if isinstance(n_ctx, int) and not isinstance(n_ctx, bool) and n_ctx > 0 else None
        return {"id": m.get("id"), "context": ctx}

    @staticmethod
    def serves(m: dict, served: dict | None) -> bool:
        if not served or not served.get("id"):
            return False
        sid = str(served["id"])
        return sid == m["served_id"] or bool(m.get("served_match") and m["served_match"] in sid)

    # ── installs ──
    def local_file(self, repo: str, path: str) -> Path:
        return self.models_dir / repo / path

    @staticmethod
    def split_ref(ref: str) -> tuple[str, str]:
        """"owner/repo/dir/file.gguf" → ("owner/repo", "dir/file.gguf")."""
        owner, _, rest = ref.partition("/")
        repo, _, path = rest.partition("/")
        return f"{owner}/{repo}", path

    def file_verified(self, repo: str, path: str) -> bool:
        f = self.local_file(repo, path)
        marker = f.with_name(f.name + ".ok")
        try:
            info = json.loads(marker.read_text())
            return f.is_file() and f.stat().st_size == info.get("size")
        except (OSError, ValueError):
            return False

    @property
    def windows_edition(self) -> bool:
        """The Windows edition: llama.cpp only, the page and the model API on this PC (127.0.0.1, plain HTTP), no
        nginx front or OpenClaw. SWAPPER_EDITION=windows shows it on another OS (the demo and the tests)."""
        return winplat.IS_WINDOWS

    @property
    def llama_runner(self) -> str:
        """How llama.cpp cards run: "systemd" (transient units, Linux) or "process" (detached processes: Windows,
        or "llamacpp_runner": "process" in the site config)."""
        if winplat.IS_WINDOWS or self.cfg.get("llamacpp_runner") == "process":
            return "process"
        return "systemd"

    def llama_server(self) -> Path | None:
        info = self.load_state().get("llamacpp") or {}
        p = Path(info.get("bin") or "/nonexistent")
        return p if p.is_file() else None

    def llama_build(self) -> int | None:
        """The upstream build number of the installed llama.cpp ("b12858-mix-86f7dbf" → 12858), or None."""
        tag = str((self.load_state().get("llamacpp") or {}).get("tag") or "")
        hit = re.match(r"b(\d+)", tag)
        return int(hit.group(1)) if hit else None

    def mtp_supported(self, exe: Path, spec_type: str = "draft-mtp") -> bool:
        """Whether this llama-server knows the draft type a card asks for (--spec-type): MTP heads by default, or
        another, such as Ripple's DFlash2 drafter (draft-dflash2), which older builds don't have."""
        k = str(exe) if spec_type == "draft-mtp" else str(exe) + "|" + spec_type
        if k not in self._mtp_cache:
            rc, out = sh([str(exe), "--help"], timeout=30,
                         env={**os.environ, "LD_LIBRARY_PATH": str(exe.parent)})
            self._mtp_cache[k] = spec_type in out
        return self._mtp_cache[k]

    @staticmethod
    def spec_type(m: dict) -> str:
        """The draft type a card's drafts use: the value after --spec-type in its spec args, else draft-mtp."""
        a = [str(x) for x in (m.get("spec_args") or [])]
        for i, x in enumerate(a[:-1]):
            if x == "--spec-type":
                return a[i + 1]
        return "draft-mtp"

    def _ready(self, m: dict, check: dict) -> tuple[bool, str]:
        if "file" in check:
            ok = Path(check["file"]).is_file()
            return ok, "" if ok else f"missing {check['file']}"
        if "hf_cached" in check:
            repo = check["hf_cached"]
            home = check.get("home") or self.home
            snaps = Path(home) / ".cache/huggingface/hub" / f"models--{repo.replace('/', '--')}" / "snapshots"
            ok = any(p.is_dir() for p in snaps.glob("*")) if snaps.is_dir() else False
            return ok, "" if ok else f"{repo} not downloaded"
        if "hf_snapshot" in check:
            st = self.hf_status(check["hf_snapshot"], check.get("revision"), check.get("home"), check.get("include"))
            return bool(st["complete"]), "" if st["complete"] else st["detail"]
        if "docker_image_or_container" in check:
            ok = self.image_exists(check["docker_image_or_container"]) or \
                 (bool(check.get("container")) and self.container_exists(check["container"]))
            return ok, "" if ok else f"image {check['docker_image_or_container']} not pulled"
        if "recipe_image" in check:
            return self.recipe_image_ready(check, m)
        if "git_head" in check:
            return self.git_head_ready(check)
        if "hf_files" in check:
            missing = [f["path"] for f in m.get("files", []) if not self.file_verified(f["repo"], f["path"])]
            if missing:
                return False, f"{len(missing)} file(s) not downloaded"
            if not self.llama_server():
                return False, "llama.cpp isn't installed"
            return True, ""
        return True, ""

    def install_state(self, key: str, fresh: bool = False) -> dict:
        """{"installed": bool, "detail": str}, cached for 20 s (some checks ask docker)."""
        now = time.time()
        hit = self._install_cache.get(key)
        if hit and not fresh and now - hit[0] < 20:
            return hit[1]
        m = self.models[key]
        if DEMO:
            demo_missing = {"nemotron", "halo27b-q8", "haloflash", "flash", "bolt", "laguna", "ornith",
                            "vllmfp4", "qwen4", "qwen4nvfp4", "qwen4vllm", "haloqwen4",
                            "ripple", "haloripple", "deepseek", "glm53",
                            "deepseek1214", "youngai"} | self._demo_removed \
                | {k for k, x in self.models.items() if x.get("source") == "custom"}
            st = {"installed": key not in demo_missing, "detail": "" if key not in demo_missing else "not downloaded"}
        elif m["kind"] == "flash-vllm":
            d = Path(m.get("dir", ""))
            ok = (d / "start.sh").is_file() and (d / ".env").is_file()
            st = {"installed": ok, "detail": "" if ok else f"recipe not at {d}"}
        elif m["kind"] in DOCKER_KINDS and not (m.get("install") or {}).get("ready"):
            st = {"installed": True, "detail": ""}
        else:
            results = [self._ready(m, c) for c in (m.get("install") or {}).get("ready", [])]
            bad = [why for ok, why in results if not ok]
            st = {"installed": not bad, "detail": "; ".join(bad)}
        self._install_cache[key] = (now, st)
        return st

    def forget_install_cache(self):
        self._install_cache.clear()
        self._status_cache = None

    # ── status ──
    def front_state(self) -> dict:
        """Is the :11443 HTTPS front up, did Spark Swapper write it, and does it
        check the API key this box uses now (it records a hash of the key)."""
        if self.windows_edition:
            # no nginx front on Windows: the model API is llama-server itself, on this PC only, checking the key
            return {"up": True if DEMO else port_open(self.api_port), "ours": True, "enforces_key": bool(self.key),
                    "local": True, "port": self.api_port}
        if DEMO:
            return {"up": True, "ours": True, "enforces_key": True}
        try:
            text = FRONT_CONF.read_text(errors="replace")
        except OSError:
            text = ""
        ours = FRONT_MARK in text
        enforces = ours and bool(self.key) and f"# api-key-sha256: {key_digest(self.key)}" in text
        port = self.cfg.get("nginx_port", 11443)
        up = port_open(port)
        # Our config on disk isn't enough: another site listening on the same port can be the one that answers, with
        # its own certificate and its own idea of the API key. Only our certificate on the port means our front.
        served = served_fingerprint(port) if up else None
        mine = cert_fingerprint(self.conf_dir / "tls.crt") if self.conf_dir else None
        serving = bool(ours and served and mine and served == mine)
        return {"up": up, "ours": ours, "enforces_key": enforces, "serving": serving, "served_fingerprint": served}

    def model_summary(self, key: str, m: dict, running: bool, healthy: bool, served: dict | None,
                      measured: dict) -> dict:
        inst = self.install_state(key)
        install = m.get("install") or {}
        mine = self.measured_for(measured, key, m.get("build"))
        needs = self._row_needs(key, m)
        return {
            "key": key, "title": m["title"], "tagline": m.get("tagline", ""),
            "engine": m.get("engine", ""), "context": m["context"],
            "served_context": (served or {}).get("context") if healthy else None,
            "served_id": m["served_id"], "vision": m.get("vision", False),
            "running": running, "healthy": healthy,
            "order": m.get("order", 9),
            "platform": self.platform,
            "family": m.get("family"),
            "kind": m["kind"],
            "installed": inst["installed"],
            "install_detail": inst["detail"],
            "install": {"size_gb": install.get("size_gb"), "time": install.get("time"),
                        "requires": install.get("requires", []), "note": install.get("note")} if install else None,
            # a recipe kept as a git checkout: installing again pulls the newest version and prepares it
            "updatable": any(s.get("do") == "git" for s in install.get("steps", [])),
            "perf": m.get("perf"),
            "measured": mine,
            "recommended": bool(m.get("recommended")),
            "superseded_by": m.get("superseded_by"),
            "eta": m.get("eta"),
            "repo": m.get("repo"),
            "anthropic_api": bool(m.get("anthropic_api")),
            "experimental": bool(m.get("experimental")),
            # what kind of model it is beyond a general chat model, shown as a label on its card ("medical")
            "category": m.get("category") if isinstance(m.get("category"), str) else None,
            "custom": m.get("source") == "custom",
            "hf_repos": self.model_hf_repos(m),
            "disk_bytes": self.disk_sizes.get(key),
            "notes": m.get("notes") or [],
            # what the page can change: the build (quantization) it runs, the windows it can be served at, and its
            # on/off settings
            "builds": [self._build_summary(key, m, name, info, inst["installed"], needs.get(("build", name)))
                       for name, info in self.builds_by_size(m)] or None,
            "build": m.get("build"),
            "builds_label": m.get("builds_label") or "Build",
            "contexts": [self._context_summary(key, m, c, inst["installed"], needs.get(("window", c["tokens"])))
                         for c in self.contexts_of(m)] or None,
            "variant": m.get("variant"),
            "switches": [self._switch_summary(m, s) for s in self.switches_of(m)] or None,
            # what it takes as input besides text ("images", "video", "PDFs"); None: images and video if "vision"
            "inputs": list(m["inputs"]) if isinstance(m.get("inputs"), list) else None,
            # the memory and speed views, at the build, window and switches chosen now (estimates)
            **self._plans(m, mine),
        }

    def bandwidth(self) -> dict | None:
        """This box's memory bandwidth figures (hardware.bandwidth, or the site config's "bandwidth_gbs"). On the
        Windows edition on a PC that isn't a Strix Halo they are still a Strix Halo's, and say so."""
        bw = hardware.bandwidth(self.platform, self.cfg.get("bandwidth_gbs"))
        not_strix = self.windows_edition and self.platform_short != hardware.short(self.platform)
        if bw and not_strix and bw["source"] == "spec":
            bw["note"] = f"{bw.get('note') or hardware.WINDOWS_NOTE}. These are a Strix Halo's figures, not this PC's."
        return bw

    def _plans(self, m: dict, measured: dict | None) -> dict:
        """{"memory": memplan.memory_plan, "speed": memplan.speed_plan} for card `m` at its window, for the page. A plan
        that can't be made is None: they are estimates, never a reason for the status poll to fail."""
        out = {"memory": None, "speed": None}
        try:
            out["memory"] = memplan.memory_plan(m, self.platform, m.get("context"))
        except Exception:  # noqa: BLE001 — see above
            pass
        try:
            out["speed"] = memplan.speed_plan(m, self.platform, m.get("context"), measured, bandwidth=self.bandwidth())
        except Exception:  # noqa: BLE001
            pass
        return out

    def memory_use(self, st: dict) -> dict:
        """What holds the box's memory now, for the memory bar: {"total_gib", "available_gib", "parts": [{"kind":
        chat|voice|pictures|image|video|other, "key", "label", "gib", "estimate": True, "capped"?}], "capped": bool},
        plus "gpu_total_gib" and "gpu_used_gib" on a Strix Halo where known. Each tenant counts what it holds: the chat
        model serving or loading (memplan.holds: what llama.cpp loads, or the start gate of an engine that reserves
        its memory up front), the voice NIM, ComfyUI while pictures run, and the image and video servers. "other" is
        the rest of what is in use (total less available), so the parts and what's free add up to the total. `st` is
        the status being made (its models and memory). A part that can't be worked out is left out.

        The demo has no memory to read: its status's memory is what these same tenants leave of its box (demo_memory),
        set here from the parts the bar shows, so the two agree."""
        parts = self._tenant_parts(st)
        if DEMO:
            st["memory"] = self.demo_memory(parts)
        mem = st.get("memory") or {}
        total, available = memplan.num(mem.get("total")), memplan.num(mem.get("available"))
        out = {"total_gib": total, "available_gib": available, "parts": parts, "capped": False}
        if total is not None and available is not None:
            # what is in use, in tenths of a GiB as the parts are rounded. The tenants' figures are estimates (a start
            # gate is the most an engine takes, and one still loading holds less), so they can come to more than that:
            # then they are scaled down to fit and marked, and the parts and what's free still add up to the total
            used = max(0, round((total - available) * 10))
            tenths = [round(p["gib"] * 10) for p in parts]
            if sum(tenths) > used:
                tenths = memplan.fit(tenths, used)
                for p, t in zip(parts, tenths):
                    p.update(gib=t / 10, capped=True)
                out["capped"] = True
            parts.append({"kind": "other", "key": "other", "label": "Everything else", "gib": (used - sum(tenths)) / 10,
                          "estimate": True})
        gpu = st.get("gpu")
        if isinstance(gpu, dict):
            for k, field in (("total_gib", "gpu_total_gib"), ("used_gib", "gpu_used_gib")):
                if memplan.num(gpu.get(k)) is not None:
                    out[field] = gpu[k]
        return out

    def _tenant_parts(self, st: dict) -> list[dict]:
        """memory_use's tenants, each with what it holds now, the chat model's as status `st` has it: [{"kind": chat|
        voice|pictures|image|video, "key", "label", "gib", "estimate": True}]."""
        parts: list[dict] = []

        def add(kind: str, key, label, gib):
            gib = memplan.num(gib)
            if gib:
                parts.append({"kind": kind, "key": key, "label": str(label), "gib": round(gib, 1), "estimate": True})
        key = st.get("active") or st.get("loading")
        chat = (st.get("models") or {}).get(key) if key else None
        if chat and DEMO and self._demo_runs_instead():
            chat = None     # the demo's chat model keeps serving while a model runs in its place; a box stops it
        if chat:
            add("chat", key, chat.get("title") or key, memplan.holds(self.models.get(key) or {}, chat.get("memory")))
        try:
            voices = self.voice.entries
            if any(isinstance(e, dict) and e.get("kind") == "nim" for e in voices.values()):
                for v in self.voice.for_vision().values():
                    e = voices.get(v.get("key")) if v.get("key") else None
                    # a NIM holds its memory from the moment its container runs, ready or still loading
                    if isinstance(e, dict) and e.get("kind") == "nim" and v.get("state") in ("ready", "starting"):
                        add("voice", v["key"], v.get("title") or v["key"], e.get("need_gib", 18))
        except Exception:  # noqa: BLE001 — the memory bar never breaks the status poll
            pass
        try:
            if self.pictures_running():
                add("pictures", "pictures", "Pictures (Qwen-Image)", PICTURES_HOLD_GIB)
        except Exception:  # noqa: BLE001
            pass
        for attr, kind in (("images", "image"), ("videos", "video"), ("music", "music"), ("threed", "threed")):
            try:
                media = getattr(self, attr, None)
                for p in (media.memory_parts() if callable(getattr(media, "memory_parts", None)) else None) or []:
                    if isinstance(p, dict):
                        add(p["kind"] if p.get("kind") in ("image", "video", "music", "threed") else kind, p.get("key"),
                            p.get("label") or p.get("key") or kind, p.get("gib"))
            except Exception:  # noqa: BLE001
                pass
        return parts

    # ── the demo's memory ──
    def demo_memory(self, parts: list[dict] | None = None) -> dict:
        """The demo's memory, as meminfo() gives a box's: of DEMO_TOTAL_GIB, what the tenants hold (memory_use's
        `parts`) and DEMO_SYSTEM_GIB for the system are in use, and the rest is available (MemFree keeps the old fixed
        figure's share of it). So the memory bar adds up as on a box, and what wouldn't fit beside them on a box
        doesn't fit in the demo either.

        Without `parts` the tenants are counted now, the chat model the demo serves first (_demo_serving): that's the
        room checks of the Images, Video and Voice tabs (media.meminfo, voice.meminfo), which see what runs at that
        moment, as on a box. Never through status() or memory_use(): the status is cached for a few seconds, and is
        made from what those tabs report, so it would go round in circles should one of them ever check the room. The
        tenants' own reports (the voice's for_vision, the servers' memory_parts) never ask for the memory."""
        if parts is None:
            parts = self._tenant_parts(self._demo_serving())
        held = sum(round(p["gib"] * 10) for p in parts)          # in tenths of a GiB, as memory_use counts them
        available = max(0, round(DEMO_TOTAL_GIB * 10) - held - round(DEMO_SYSTEM_GIB * 10)) / 10
        free = round(available * DEMO_MEMORY["free"] / DEMO_MEMORY["available"], 1)
        return {"total": DEMO_TOTAL_GIB, "available": available, "free": free}

    def _demo_served(self) -> dict | None:
        """What the demo's model API answers: its recommended card (or its first) serves, at the card's window."""
        key = next((k for k, m in self.models.items() if m.get("recommended")), None) or next(iter(self.models), None)
        return {"id": self.models[key]["served_id"], "context": self.models[key]["context"]} if key else None

    def _demo_serving(self) -> dict:
        """The part of the demo's status that memory_use reads for the chat model, without making the status: the
        card that answers to the demo's served id (the last, as status() finds it) and its memory plan."""
        served = self._demo_served()
        models = list(self.models.items())
        key = next((k for k, m in reversed(models) if self.serves(m, served)), None)
        m = dict(models).get(key) if key else None
        if not m:
            return {"active": None, "models": {}}
        try:
            plan = memplan.memory_plan(m, self.platform, m.get("context"))
        except Exception:  # noqa: BLE001 — an estimate, as in _plans
            plan = None
        return {"active": key, "models": {key: {"title": m["title"], "memory": plan}}}

    def _demo_runs_instead(self) -> bool:
        """A picture, video or music model runs instead of the chat model in the demo, whose chat model never stops."""
        for section in ("images", "videos", "music", "threed"):
            try:
                if getattr(self, section).instead_alive():
                    return True
            except Exception:  # noqa: BLE001 — the memory bar never breaks the status poll
                pass
        return False

    def _context_summary(self, key: str, m: dict, c: dict, installed: bool, need: float | None = None) -> dict:
        """One window of a card for the page; a window that runs another build says which, and whether it's installed.
        "need_gib" is what the card needs to start at that window (_row_needs), when that's known."""
        out = {"tokens": c["tokens"], "label": c.get("label") or self.context_label(c["tokens"]),
               "detail": c.get("detail", ""), "pictures": bool(c.get("pictures")), "variant": c.get("variant")}
        if need is not None:
            out["need_gib"] = need
        v = c.get("variant")
        if v and v in self.variants_of(m):
            info = self.variants_of(m)[v]
            out["variant_label"] = info.get("label", v)
            out["installed"] = installed if m.get("variant") == v else self.variant_installed(key, v)
            out["install"] = {"size_gb": info.get("size_gb"), "time": info.get("time")}
        else:
            out["installed"] = installed if not m.get("variant") else self._default_build_installed(key)
        return out

    def _build_summary(self, key: str, m: dict, name: str, info: dict, installed: bool,
                       need: float | None = None) -> dict:
        """One build of a card for the page (a quantization): whether it is the one chosen, and whether it's installed.
        "need_gib" is what the card needs to start with that build (_row_needs), when that's known."""
        chosen = name == m.get("build")
        out = {"name": name, "label": info.get("label", name), "detail": info.get("detail", ""), "chosen": chosen,
               "installed": installed if chosen else self.variant_installed(key, name),
               "install": {"size_gb": info.get("size_gb"), "time": info.get("time")}}
        if need is not None:
            out["need_gib"] = need
        return out

    def _row_needs(self, key: str, m: dict) -> dict:
        """What card `key` needs to start (memplan.gate, in GiB) at each of its windows and with each of its builds,
        its other choices staying as `m` has them: {("window", tokens) or ("build", name): GiB}, for the Options
        dialog's "+N GiB". Each one is a copy of the catalog card with that choice put in (_apply_choices), so they are
        kept until the config is loaded again. {} when they can't be worked out: they are estimates, never a reason
        for the status poll to fail."""
        if not (self.contexts_of(m) or self.builds_of(m)):
            return {}
        try:
            switches = m.get("switches_on") if isinstance(m.get("switches_on"), dict) else {}
            memo_key = (key, m.get("build"), m.get("context"), tuple(sorted(switches.items())))
            if memo_key in self._need_memo:
                return self._need_memo[memo_key]
            if self._need_base is None:       # the catalog's cards before any choice: one merge for every card
                self._need_base = config_mod.merge(self._site, config_mod.load_json(self.catalog_path, {}) or {},
                                                   self.platform, self.load_custom())["models"]
            base = self._need_base.get(key)
            if not isinstance(base, dict):
                return {}

            def need(tokens, build) -> float:
                # rounded as memplan.memory_plan rounds the chosen one, so the chosen row matches the strip
                return round(memplan.gate(self._apply_choices(base, tokens, switches, build), self.platform)[1]
                             * 10) / 10
            out = {("window", c["tokens"]): need(c["tokens"], m.get("build")) for c in self.contexts_of(m)}
            out.update({("build", name): need(m.get("context"), name) for name in self.builds_of(m)})
            if len(self._need_memo) > 256:
                self._need_memo.clear()
            self._need_memo[memo_key] = out
            return out
        except Exception:  # noqa: BLE001 — see above
            return {}

    def _default_build_installed(self, key: str) -> bool:
        """Whether the card's own build (not a variant) is installed, while a variant's window is chosen."""
        base = self._base_model(key)
        ready = ((base or {}).get("install") or {}).get("ready") or []
        return bool(base and all(self._ready(base, c)[0] for c in ready))

    def _switch_summary(self, m: dict, s: dict) -> dict:
        on = bool((m.get("switches_on") or {}).get(s["name"], s.get("default")))
        blocker = None if on else self.switch_blocker(m, s)
        return {"name": s["name"], "label": s.get("label", s["name"]), "off_label": s.get("off_label"),
                "detail": s.get("detail", ""), "admin_only": bool(s.get("admin_only")),
                "on": on, "default": bool(s.get("default")), "warn": s.get("warn"),
                "experimental": bool(s.get("experimental")), "needs_hf_token": bool(s.get("needs_hf_token")),
                "adds_input": s.get("adds_input"),
                "gated_repo": s.get("gated_repo"), "available": blocker is None, "why": blocker}

    @staticmethod
    def model_hf_repos(m: dict) -> list[str]:
        """The Hugging Face repos whose files this model runs from (in the shared HF cache)."""
        repos: list[str] = []
        inst = m.get("install") or {}
        for step in inst.get("steps", []):
            if step.get("do") == "hf_snapshot" and step.get("repo"):
                repos.append(step["repo"])
        for check in inst.get("ready", []):
            for k in ("hf_snapshot", "hf_cached"):
                if check.get(k):
                    repos.append(check[k])
        repos += (m.get("footprint") or {}).get("hf", [])
        return list(dict.fromkeys(repos))

    def status(self, fresh: bool = False) -> dict:
        now = time.time()
        if not fresh and self._status_cache and now - self._status_cache[0] < 2.5:
            return self._status_cache[1]
        st = self.load_state()
        measured = st.get("measured") or {}
        if DEMO:
            containers, units = set(), set()
            served = self._demo_served()
        else:
            containers = self.running_containers()
            units = self.active_units()
            served = self.served()
        models = {}
        active = None
        for key, m in list(self.models.items()):
            try:
                is_running = self.model_running(key, containers, units)
                healthy = self.serves(m, served)
                if healthy:
                    active = key
                    is_running = True
                models[key] = self.model_summary(key, m, is_running, healthy, served, measured)
            except KeyError:        # a model added from Hugging Face was removed while this poll ran
                continue
        loading = [k for k, v in models.items() if v["running"] and not v["healthy"]]
        out = {
            "active": active,
            "loading": loading[0] if loading and not active else None,
            "desired": st.get("desired"),
            "last_swap": st.get("last_swap"),
            "models": models,
            # the demo's is what its tenants leave; memory_use sets it again from the parts it shows, so they agree
            "memory": self.demo_memory() if DEMO else meminfo(),
            "openclaw_primary": self.openclaw_primary() if not DEMO else
                (f"{self.models[active]['openclaw_provider']}/{self.models[active]['served_id']}" if active else None),
            "nginx": True if DEMO else port_open(self.cfg.get("nginx_port", 11443)),
            "front": self.front_state(),
            "gateway": True if DEMO else port_open(self.cfg["openclaw"].get("gateway_port", 18789)),
            "openclaw_in_use": True if DEMO else self.openclaw_in_use(),
            "vision": self.vision_state(),
            "busy": bool(self.job and self.job.state == "running"),
            "measuring": self.measuring,
            "version": self.version,
            "platform": self.platform,
            "platform_label": self.platform_label,
            "hostname": self.hostname(),
            "disk": self.disk_summary(),
        }
        if self.platform == hardware.AMD_STRIX_HALO:
            out["gpu"] = {"vram_gib": 0.5, "gtt_gib": 108.0, "total_gib": 108.5} if DEMO else hardware.amd_gpu_memory()
        # a hard crash of the boot before this one, the low-memory guard's last stop and a latched GPU: the banners
        out.update(self.crash_status(st))
        # the memory and bandwidth views: what bounds the decode speed, and what holds the memory now (estimates)
        out["bandwidth"] = self.bandwidth()
        try:
            out["memory_use"] = self.memory_use(out)
        except Exception:  # noqa: BLE001 — the memory bar never breaks the status poll
            out["memory_use"] = None
        self._status_cache = (now, out)
        return out

    def disk_summary(self) -> dict | None:
        """Total and free bytes of the disk the models' downloads go to (the Hugging Face cache's)."""
        if DEMO:
            return {"total": 3_840_000_000_000, "free": 1_880_000_000_000}
        p = self.hf_hub()
        while not p.exists() and p != p.parent:
            p = p.parent
        try:
            u = shutil.disk_usage(p)
        except OSError:
            return None
        return {"total": u.total, "free": u.free}

    # ── OpenClaw ──
    def _oc_env(self) -> dict:
        oc = self.cfg["openclaw"]
        uid = self._uid(oc["user"])
        return {
            "HOME": oc["home"], "USER": oc["user"], "LOGNAME": oc["user"],
            "PATH": f"{Path(oc['bin']).parent}:/usr/local/bin:/usr/bin:/bin",
            "XDG_RUNTIME_DIR": f"/run/user/{uid}",
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus",
        }

    @staticmethod
    def _uid(user: str) -> int:
        import pwd
        return pwd.getpwnam(user).pw_uid

    def _as_oc_user(self, cmd: list[str]) -> list[str]:
        oc = self.cfg["openclaw"]
        if is_root():
            envs = [f"{k}={v}" for k, v in self._oc_env().items()]
            return ["runuser", "-u", oc["user"], "--", "env", *envs, *cmd]
        return cmd

    def openclaw_config(self) -> dict:
        try:
            return json.loads((Path(self.cfg["openclaw"]["home"]) / ".openclaw/openclaw.json").read_text())
        except (OSError, ValueError):
            return {}

    def openclaw_primary(self) -> str | None:
        return (((self.openclaw_config().get("agents") or {}).get("defaults") or {})
                .get("model") or {}).get("primary")

    def openclaw_refs(self) -> list[str]:
        """Every model reference OpenClaw's defaults point at: main, image, compaction and memory-flush."""
        d = (self.openclaw_config().get("agents") or {}).get("defaults") or {}
        comp = d.get("compaction") or {}
        refs = [(d.get("model") or {}).get("primary"), d.get("imageModel"), comp.get("model"),
                (comp.get("memoryFlush") or {}).get("model")]
        return [r for r in refs if isinstance(r, str)]

    def openclaw_ref(self, key: str) -> str:
        m = self.models[key]
        return f"{m['openclaw_provider']}/{m['served_id']}"

    def openclaw_installed(self) -> bool:
        oc = self.cfg.get("openclaw") or {}
        return bool(oc.get("bin")) and Path(oc["bin"]).exists()

    def openclaw_in_use(self) -> bool:
        """OpenClaw is installed and still the box's assistant: not switched off with "enabled": false in the site
        config's "openclaw" section, and its gateway's unit not disabled. A box whose OpenClaw was replaced (by Vision
        Server, say) keeps OpenClaw's files but disables the unit — and switching models must not start it again, which
        repointing would (it restarts the gateway). Asked at most every 30 s."""
        oc = self.cfg.get("openclaw") or {}
        if oc.get("enabled") is False or not self.openclaw_installed():
            return False
        now = time.time()
        cached = getattr(self, "_oc_in_use", None)
        if cached and now - cached[0] < 30:
            return cached[1]
        rc, out = sh(self._as_oc_user(["systemctl", "--user", "is-enabled", oc.get("unit") or "openclaw-gateway.service"]),
                     timeout=10)
        state = out.strip().splitlines()[-1].strip() if out.strip() else ""
        # Only an explicit "disabled" or "masked" counts: a gateway started some other way keeps being repointed.
        in_use = state not in ("disabled", "masked")
        self._oc_in_use = (now, in_use)
        return in_use

    def vision_state(self) -> dict:
        """Vision Server on this box — the assistant that replaces OpenClaw, with real-time voice: whether its HTTPS
        port answers. It finds the serving model by itself, so a switch needs nothing from it."""
        port = int(self.cfg.get("vision_port", 8443))
        return {"port": port, "up": True if DEMO else port_open(port)}

    def openclaw_point_to(self, key: str, job: Job):
        m = self.models[key]
        ref = self.openclaw_ref(key)
        window = m.get("openclaw_context", m["context"])
        # a recipe that fits its window to the memory it finds (GLM's CONTEXT=auto) may serve less than it was asked
        # for: OpenClaw is told what the server reports, so it compacts before a request would be refused
        served = self.served() if not DEMO else None
        sctx = (served or {}).get("context") if self.serves(m, served) else None
        if isinstance(sctx, int) and 8192 <= sctx < window:
            job.say(f"The server fitted its window to {sctx:,} tokens; OpenClaw is told that.")
            window = sctx
        provider = {
            "baseUrl": f"http://127.0.0.1:{self.api_port}/v1",
            "apiKey": self.key,
            "api": "openai-completions",
            "timeoutSeconds": 10800,
            "models": [{
                "id": m["served_id"],
                "name": m.get("openclaw_model_name", m["title"]),
                "api": "openai-completions",
                "reasoning": True,
                "input": ["text", "image"] if m.get("vision") else ["text"],
                "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                "contextWindow": window,
                "contextTokens": window,
                "maxTokens": 32768,
                "compat": {"supportsTools": True, "supportsUsageInStreaming": True},
            }],
        }
        defaults = {
            "model": {"primary": ref},
            "compaction": {"model": ref, "memoryFlush": {"model": ref}},
        }
        if m.get("vision"):
            defaults["imageModel"] = ref
        else:
            job.say("This model can't see images, so OpenClaw's image model is left as it was.")
        patch = {
            "models": {"providers": {m["openclaw_provider"]: provider}},
            "agents": {"defaults": defaults},
        }
        oc_bin = self.cfg["openclaw"]["bin"]
        replace = f"models.providers.{m['openclaw_provider']}.models"
        cmd = self._as_oc_user([oc_bin, "config", "patch", "--stdin", "--replace-path", replace])
        rc, out = sh(cmd, timeout=120, input_text=json.dumps(patch))
        job.say(out)
        if rc != 0:
            raise SwapFailed(f"OpenClaw rejected the config change (exit {rc}).")
        job.say(f"OpenClaw primary model → {ref}")

        unit = self.cfg["openclaw"]["unit"]
        rc, out = sh(self._as_oc_user(["systemctl", "--user", "restart", unit]), timeout=60)
        if rc != 0:
            job.say(out)
            job.say("Could not restart the OpenClaw gateway via systemd; it will pick the change up on its next restart.")
        else:
            job.say("OpenClaw gateway restarted.")
            gp = self.cfg["openclaw"].get("gateway_port", 18789)
            for _ in range(60):
                if port_open(gp):
                    job.say(f"OpenClaw gateway is listening on :{gp}.")
                    break
                time.sleep(1)
            else:
                job.say("OpenClaw gateway did not come back within 60s — check `systemctl --user status openclaw-gateway`.")
        got = self.openclaw_primary()
        if got != ref:
            raise SwapFailed(f"OpenClaw read-back shows {got!r}, expected {ref!r}.")

    # ── running things as the box's user ──
    def user_env(self, extra: dict | None = None) -> dict:
        home, user = self.home, self.user
        env = {"HOME": home, "USER": user, "LOGNAME": user, "LANG": "C.UTF-8",
               "PATH": f"{home}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
        env.update({k: str(v) for k, v in (extra or {}).items()})
        return env

    def as_user(self, cmd: list[str], env: dict | None = None) -> tuple[list[str], dict]:
        """(argv, env) running `cmd` as the box's user with a clean environment.
        setpriv keeps the process in our process group (runuser starts a new
        session), so a timeout can stop everything the command started; the
        environment is passed directly, so values like API keys never show up
        in `ps`."""
        envd = self.user_env(env)
        if is_root() and self.user != "root":
            import pwd
            import shutil
            pw = pwd.getpwnam(self.user)
            if shutil.which("setpriv"):
                return ["setpriv", f"--reuid={pw.pw_uid}", f"--regid={pw.pw_gid}", "--init-groups", "--", *cmd], envd
            return ["runuser", "-u", self.user, "--", *cmd], envd
        return list(cmd), envd

    def run_cmd(self, m_or_step: dict, cmd: list[str], env: dict | None = None) -> tuple[list[str], dict]:
        """(argv, env) for a recipe command honouring "as" / "run_as" (user | root)."""
        who = m_or_step.get("as") or m_or_step.get("run_as") or "root"
        if who == "user":
            return self.as_user(cmd, env)
        return list(cmd), {**os.environ, "HOME": "/root", **{k: str(v) for k, v in (env or {}).items()}}

    def ensure_docker_group(self, job: Job):
        """Recipes run their containers as the box's user, who must be in the docker group."""
        if DEMO or self.user == "root" or not is_root():
            return
        rc, out = sh(["id", "-nG", self.user], timeout=10)
        if rc == 0 and "docker" not in out.split():
            rc2, out2 = sh(["usermod", "-aG", "docker", self.user], timeout=20)
            job.say(f"Added {self.user} to the docker group so recipes can start their container."
                    if rc2 == 0 else f"Couldn't add {self.user} to the docker group: {out2}")

    # ── per-backend stop / start ──
    def stop_model(self, key: str, job: Job):
        m = self.models[key]
        kind = m["kind"]
        if kind in DOCKER_KINDS:
            # Keep the container (fast restart) but stop docker from reviving it at boot.
            sh(["docker", "update", "--restart", "no", m["container"]], timeout=20)
            job.say(f"docker stop {m['container']} (up to 60s for a clean shutdown)")
            rc, out = sh(["docker", "stop", "-t", "60", m["container"]], timeout=90)
            job.say(out)
        elif kind == "flash-vllm":
            job.say("Running the Flash recipe's stop.sh (graceful, frees shared memory)")
            rc, out = sh(["bash", "./stop.sh"], cwd=m["dir"], timeout=120,
                         env={**os.environ, "HOME": "/root"})
            job.say(out)
            if m["container"] in self.running_containers():
                sh(["docker", "rm", "-f", m["container"]], timeout=60)
        elif kind == "recipe-script":
            job.say(f"Running {m['title']}'s stop script")
            argv, env = self.run_cmd(m, m.get("stop") or ["bash", "./stop.sh"],
                                     {"PORT": self.api_port, **(m.get("env") or {})})
            rc, out = sh(argv, cwd=m["dir"], timeout=180, env=env)
            job.say(out)
            if m["container"] in self.running_containers():
                sh(["docker", "rm", "-f", m["container"]], timeout=60)
        elif kind == "llamacpp" and self.llama_runner == "process":
            job.say(f"Stopping llama-server ({m['unit']})")
            self.procs.stop(m["unit"], timeout=60)
        elif kind == "llamacpp":
            job.say(f"systemctl stop {m['unit']}")
            rc, out = sh(["systemctl", "stop", m["unit"]], timeout=60)
            job.say(out)
        if m.get("legacy_containers"):
            # An older engine for this card is a running source too, not only a target-side
            # migration concern: switching away or Stop must release its GPU and API port.
            self.stop_legacy_containers(key, job)
        for _ in range(60):
            if not self.model_running(key, self.running_containers(), self.active_units()):
                job.say(f"{m['title']} is stopped.")
                return
            time.sleep(1)
        raise SwapFailed(f"{m['title']} would not stop.")

    def stop_legacy_containers(self, key: str, job: Job):
        """Stop containers left by an earlier recipe for this same card, before its replacement starts."""
        m = self.models[key]
        running = self.running_containers()
        for name in m.get("legacy_containers") or []:
            if name not in running:
                continue
            job.say(f"Stopping {name}, left by {m['title']}'s older recipe")
            sh(["docker", "update", "--restart", "no", name], timeout=20)
            rc, out = sh(["docker", "stop", "-t", "60", name], timeout=90)
            job.say(out)
            if rc != 0:
                raise SwapFailed(f"Couldn't stop the older recipe's container {name}.")
            sh(["docker", "rm", "-f", name], timeout=60)

    def gpu_tenants(self) -> list[str]:
        if self.platform != hardware.NVIDIA_GB10:
            return []
        rc, out = sh(["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
                      "--format=csv,noheader"], timeout=20)
        return [l.strip() for l in out.splitlines() if l.strip()] if rc == 0 else []

    def wait_memory(self, key: str, job: Job):
        self.wait_free(self.models[key].get("min_free_gib", 95), job)

    def wait_free(self, need: float, job: Job):
        """Wait until `need` GiB are available (3 minutes at most), the GPU's processes gone first."""
        # The Flash launcher refuses to start while any process holds the GPU;
        # give a stopped server's workers time to exit first.
        for i in range(60):
            self.check_cancel(job)
            tenants = self.gpu_tenants()
            if not tenants:
                if i:
                    job.say("GPU is idle.")
                break
            if i == 0:
                job.say("Waiting for GPU processes to exit: " + "; ".join(tenants))
            time.sleep(2)
        else:
            job.say("Still on the GPU after 2 minutes: " + "; ".join(self.gpu_tenants()))
        deadline = time.time() + 180
        last = -1.0
        while True:
            self.check_cancel(job)
            mem = meminfo()
            if mem["available"] >= need:
                job.say(f"Memory available: {mem['available']:.0f} GiB of {mem['total']:.0f} GiB. Good to go.")
                return
            if abs(mem["available"] - last) >= 2:
                job.say(f"Memory available: {mem['available']:.0f} GiB (waiting for ~{need} GiB)")
                last = mem["available"]
            if time.time() > deadline:
                job.say(f"Only {mem['available']:.0f} GiB free after 3 minutes — something else is using memory. Trying anyway.")
                holders = self.memory_holders(limit=6)
                if holders:
                    job.say("What holds the most memory now: " + "; ".join(
                        f"{h['name']} {h['gib']:.1f} GiB" for h in holders) + " (the Memory tab shows the rest).")
                return
            time.sleep(3)

    def _checkpoint_home(self, m: dict) -> str | None:
        name = m.get("checkpoint")
        if not name:
            return "/root"
        import pwd
        homes = ["/root", self.cfg.get("openclaw", {}).get("home", ""),
                 pwd.getpwuid(os.getuid()).pw_dir]
        for home in homes:
            if home and (Path(home) / ".cache/huggingface/hub" / name).is_dir():
                return home
        return None

    def tune_host(self, key: str, job: Job):
        """Apply launch-time host work that needs root after the previous model has released its memory."""
        m = self.models[key]
        if m.get("host_preflight") != "dsv41":
            return
        job.say("Applying DeepSeek's GB10 memory tuning, dropping caches and compacting free memory…")
        try:
            # Never execute the user-owned recipe checkout as root: the pinned HEAD does not
            # protect against working-tree edits. These are the same small procfs operations
            # as setup-host-gb10.sh, performed by Spark Swapper's trusted installed code.
            job.say(dsv41.apply_host_tuning())
        except (OSError, subprocess.SubprocessError) as e:
            raise SwapFailed(f"DeepSeek's GB10 host tuning failed: {e}")

    def preflight(self, key: str, job: Job):
        m = self.models[key]
        kind = m["kind"]
        if kind == "flash-vllm":
            d = Path(m["dir"])
            if not (d / "start.sh").is_file() or not (d / ".env").is_file():
                raise SwapFailed(f"Flash recipe not found at {d} (need start.sh and .env).")
            if not self._checkpoint_home(m):
                raise SwapFailed(f"Flash checkpoint {m['checkpoint']} is not in any Hugging Face cache. Run download.sh first.")
        elif kind in DOCKER_KINDS:
            if not self.container_exists(m["container"]):
                job.say(f"Container {m['container']} is missing — it will be recreated from the saved recipe.")
        elif kind == "recipe-script":
            if not (Path(m["dir"]) / "start.sh").is_file():
                raise SwapFailed(f"{m['title']} isn't installed (no recipe at {m['dir']}). Install it from the Models tab.")
            # a recipe that would have to build or download in the middle of a start (its engine image missing, a
            # pinned checkout moved, weights not linked) is refused here, before the running model is stopped
            if any("recipe_image" in c for c in (m.get("install") or {}).get("ready", [])):
                st = self.install_state(key, fresh=True)
                if not st["installed"]:
                    raise SwapFailed(f"{m['title']} isn't ready to start: {st['detail']}. Press Install (or Update) on "
                                     "its card first — the engine is built there once, not during a switch.")
            if m.get("host_preflight") == "dsv41":
                host = dsv41.host_state()
                if not host["present"]:
                    if host["pending_reboot"]:
                        raise SwapFailed(
                            f"{m['title']} needs the one-time host reboot that its Install staged. Reboot the Spark "
                            "to disable the desktop, apply kho=off and finish spark-attic automatically, then switch "
                            "again. The current model has not been stopped.")
                    raise SwapFailed(
                        f"{m['title']}'s dedicated Spark host isn't ready: {host['detail']}. Press Install on its "
                        "card (or Provisioning ▸ DeepSeek 1214 host setup) as an admin, then switch again. The "
                        "current model has not been stopped.")
            if m.get("run_as") == "user":
                self.ensure_docker_group(job)
        if not self.own_key(m) and self.key and not self.cfg.get("allow_open_front"):
            front = self.front_state()
            if front["up"] and not front["enforces_key"]:
                ng = self.cfg.get("nginx_port", 11443)
                why = "it was set up for a different key" if front["ours"] else "Spark Swapper didn't set it up"
                raise SwapFailed(
                    f"{m['title']}'s server doesn't check the API key, and the HTTPS front on :{ng} doesn't "
                    f"either ({why}) — anyone on your network could use the model. Run Provisioning ▸ "
                    f"HTTPS front, then switch again. (To allow it anyway, set \"allow_open_front\": true "
                    f"in {self.config_path}.)")
        elif kind == "llamacpp":
            if not self.llama_server():
                raise SwapFailed("llama.cpp isn't installed. Install it from the Provisioning tab.")
            need_build, have_build = m.get("llamacpp_min_build"), self.llama_build()
            if isinstance(need_build, int) and have_build is not None and have_build < need_build:
                raise SwapFailed(
                    f"{m['title']} needs llama.cpp b{need_build} or newer; this box has b{have_build}. Update it on "
                    "the Provisioning tab (\"llama.cpp\"), then switch again. If the newest build is still older, "
                    "its maintainers haven't published one with this model's support yet: try again in a day or two.")
            missing = [f["path"] for f in m.get("files", []) if not self.file_verified(f["repo"], f["path"])]
            if missing:
                raise SwapFailed(f"{m['title']} isn't downloaded yet ({len(missing)} file(s) missing). Install it from the Models tab.")
            gpu = hardware.amd_gpu_memory()
            need = m.get("gpu_gib")
            if gpu and need and gpu["total_gib"] < need:
                if winplat.ON_WINDOWS:
                    raise SwapFailed(
                        f"{m['title']} needs about {need} GiB of GPU memory, but the GPU may only use "
                        f"{gpu['total_gib']:.0f} GiB right now ({gpu['vram_gib']:.0f} GiB dedicated + "
                        f"{gpu['shared_gib']:.0f} GiB shared). Raise Variable Graphics Memory in AMD Software: "
                        "Adrenalin Edition (Performance › Tuning), restart Windows, then try again.")
                raise SwapFailed(
                    f"{m['title']} needs about {need} GiB of GPU memory, but the GPU may only use "
                    f"{gpu['total_gib']:.0f} GiB right now. Raise the limit on the Provisioning tab "
                    f"(\"GPU memory limit\"), reboot, then try again.")
        mem = meminfo()
        job.say(f"Host memory: {mem['available']:.0f} GiB available of {mem['total']:.0f} GiB.")

    def llama_argv(self, key: str) -> list[str]:
        m = self.models[key]
        exe = self.llama_server()
        if not exe:
            raise SwapFailed("llama.cpp isn't installed.")
        argv = [str(exe), "--model", str(self.local_file(*self.split_ref(m["model_file"]))),
                "--alias", m["served_id"],
                "--host", "127.0.0.1", "--port", str(self.api_port)]
        if self.key:
            argv += ["--api-key", self.key]
        if m.get("mmproj_file"):
            # the vision projector: the card reads images
            argv += ["--mmproj", str(self.local_file(*self.split_ref(m["mmproj_file"])))]
        argv += llama_load_args(m.get("args") or [])
        if m.get("spec_args") and self.mtp_supported(exe, self.spec_type(m)):
            if m.get("draft_file"):
                argv += ["-md", str(self.local_file(*self.split_ref(m["draft_file"])))]
            argv += list(m["spec_args"])
        return argv

    def start_model(self, key: str, job: Job):
        m = self.models[key]
        timeout = m.get("start_timeout_s", 1800)
        kind = m["kind"]
        if kind in DOCKER_KINDS:
            exists = self.container_exists(m["container"])
            if exists and not self.container_current(m):
                job.say(f"{m['container']} was created with other settings (API key, port or arguments); "
                        "recreating it — the weights are cached, so only the start takes time.")
                sh(["docker", "rm", "-f", m["container"]], timeout=60)
                exists = False
            if exists:
                sh(["docker", "update", "--restart", "unless-stopped", m["container"]], timeout=20)
                rc, out = sh(["docker", "start", m["container"]], timeout=60)
                job.say(f"docker start {m['container']}: {out}")
                if rc != 0:
                    raise SwapFailed(f"docker start failed: {out}")
            else:
                rc, out = sh(["docker", "run", "-d", "--name", m["container"],
                              "--label", f"swapper.args={self.args_hash(m)}", *self.docker_args(m)], timeout=300)
                job.say(out)
                if rc != 0:
                    raise SwapFailed(f"docker run failed: {out[-400:]}")
            self._wait_healthy(key, job, timeout, proc=None, logfile=None)
        elif kind == "flash-vllm":
            home = self._checkpoint_home(m) or "/root"
            env = {**os.environ, "HOME": home,
                   "PORT": str(self.api_port), "BIND": "127.0.0.1",
                   "API_KEY": self.key, "READY_TIMEOUT_S": str(timeout)}
            env.update({k: str(v) for k, v in (m.get("env") or {}).items()})
            env.update(PRIVACY_ENV)
            # the recipe's docker run passes only the variables it names; EXTRA_DOCKER_ARGS is its way in
            env["EXTRA_DOCKER_ARGS"] = " ".join([env.get("EXTRA_DOCKER_ARGS", "").strip()]
                                                + [f"-e {k}={v}" for k, v in PRIVACY_ENV.items()]).strip()
            if self.needs_hf_token(m) and self.hf_token():
                env["HF_TOKEN"] = self.hf_token()
            self._fetch_switch_checkpoints(m, home, env, job)
            logfile = self.state_dir / f"flash-start-{job.id}.log"
            job.say(f"./start.sh  (PORT={env['PORT']} BIND=127.0.0.1, "
                    + " ".join(f"{k}={v}" for k, v in (m.get('env') or {}).items())
                    + ") — a cold start takes about 10–12 minutes")
            with open(logfile, "w") as fh:
                proc = subprocess.Popen(["bash", "./start.sh"], cwd=m["dir"], env=env,
                                        stdout=fh, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, start_new_session=True)
            self._wait_healthy(key, job, timeout + 120, proc=proc, logfile=logfile)
        elif kind == "recipe-script":
            self.keep_crashed_run(key)
            env = {"PORT": self.api_port, **(m.get("env") or {}), **PRIVACY_ENV}
            if self.needs_hf_token(m) and self.hf_token():
                # a switch that is on downloads a gated file on its first start (the abliteration overlay); the
                # token goes to the recipe's own Hugging Face download, and the log line hides it
                env["HF_TOKEN"] = self.hf_token()
            # a switch whose weights are built before the start (GLM-5.3-Flash's abliterated overlay) builds them now
            self._fetch_switch_checkpoints(m, self.home, env, job)
            argv, penv = self.run_cmd(m, m.get("start") or ["bash", "./start.sh"], env)
            logfile = self.state_dir / f"start-{key}-{job.id}.log"
            job.say(f"{' '.join(m.get('start') or ['./start.sh'])} in {m['dir']}  ({shown_env(env)})")
            with open(logfile, "w") as fh:
                proc = subprocess.Popen(argv, cwd=m["dir"], env=penv, stdout=fh, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, start_new_session=True)
            self._wait_healthy(key, job, timeout + 120, proc=proc, logfile=logfile)
        elif kind == "llamacpp":
            argv = self.llama_argv(key)
            exe = Path(argv[0])
            spec = self.spec_type(m)
            if m.get("spec_args") and not self.mtp_supported(exe, spec):
                name = {"draft-mtp": "MTP", "draft-dflash2": "DFlash2"}.get(spec, spec)
                job.say(f"This llama.cpp build has no {name} drafts (--spec-type {spec}), so the model runs "
                        "without them, more slowly. Update llama.cpp on the Provisioning tab.")
            unit = m["unit"]
            if self.llama_runner == "process":
                shown = ["•••" if a == self.key else a for a in argv[1:]]
                job.say(f"{exe.name} " + " ".join(shown))
                try:
                    pid = self.procs.start(unit, argv, cwd=str(exe.parent))
                except OSError as e:
                    raise SwapFailed(f"llama-server wouldn't start: {e}") from e
                job.say(f"Started as process {pid}; its log is {self.procs.log_path(unit)}.")
                self._wait_healthy(key, job, timeout, proc=None, logfile=None, unit=unit)
                return
            sh(["systemctl", "stop", unit], timeout=30)
            sh(["systemctl", "reset-failed", unit], timeout=10)
            cmd = ["systemd-run", f"--unit={unit}", "--collect", "--quiet",
                   "--description", f"Spark Swapper: {m['title']}",
                   "-p", "Restart=no", "-p", "LimitMEMLOCK=infinity",
                   f"--setenv=LD_LIBRARY_PATH={exe.parent}", *self.llama_sandbox(), "--", *argv]
            shown = ["•••" if a == self.key else a for a in argv[1:]]
            job.say("llama-server " + " ".join(shown))
            rc, out = sh(cmd, timeout=30)
            if rc != 0:
                raise SwapFailed(f"systemd-run failed: {out[-400:]}")
            self._wait_healthy(key, job, timeout, proc=None, logfile=None, unit=unit)

    def llama_sandbox(self) -> list[str]:
        """systemd-run options that run llama-server as a throwaway unprivileged
        user with a read-only system, the GPU's device groups and its own cache
        directory (Mesa keeps compiled shaders there). "llamacpp_sandbox": false
        in the site config runs it as root instead."""
        cache = "/var/cache/spark-swapper-llama"
        if self.cfg.get("llamacpp_sandbox", True) is False:
            Path(cache).mkdir(parents=True, exist_ok=True)
            return [f"--setenv=HOME={cache}", f"--setenv=XDG_CACHE_HOME={cache}"]
        import grp
        opts = ["-p", "DynamicUser=yes", "-p", "CacheDirectory=spark-swapper-llama",
                "-p", "ProtectSystem=strict", "-p", "ProtectHome=yes", "-p", "PrivateTmp=yes",
                "-p", "NoNewPrivileges=yes",
                f"--setenv=HOME={cache}", f"--setenv=XDG_CACHE_HOME={cache}"]
        for group in ("render", "video"):
            try:
                grp.getgrnam(group)
                opts += ["-p", f"SupplementaryGroups={group}"]
            except KeyError:
                pass
        return opts

    def _journal(self, unit: str, since: float) -> list[str]:
        if self.llama_runner == "process":
            return self.procs.log_lines(unit, since)
        rc, out = sh(["journalctl", "-u", unit, "--since", f"@{int(since)}", "-o", "cat", "--no-pager"], timeout=15)
        return out.splitlines() if rc == 0 else []

    def _wait_healthy(self, key: str, job: Job, timeout: float, proc, logfile: Path | None,
                      unit: str | None = None):
        m = self.models[key]
        t0 = time.time()
        pos = 0
        journal_seen = 0
        last_beat = t0
        seen_running = False
        while True:
            if job.cancel_by and job.state == "running":
                if proc is not None and proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGTERM)
                self.check_cancel(job)
            # stream the launcher's output (recipe scripts)
            if logfile and logfile.exists():
                with open(logfile, errors="replace") as fh:
                    fh.seek(pos)
                    chunk = fh.read()
                    pos = fh.tell()
                if chunk:
                    job.say(chunk)
            if unit:
                lines = self._journal(unit, t0 - 5)
                if len(lines) > journal_seen:
                    job.say("\n".join(lines[journal_seen:][-60:]))
                    journal_seen = len(lines)
            s = self.served()
            if self.serves(m, s):
                ctx = s.get("context")
                job.say(f"{m['title']} is serving" + (f" (context {ctx:,} tokens)" if isinstance(ctx, int) else "")
                        + f" after {int(time.time()-t0)}s.")
                if proc is not None and proc.poll() is None:
                    # start.sh prints a summary right after the server answers; give it a moment.
                    try:
                        proc.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        pass
                    if logfile:
                        with open(logfile, errors="replace") as fh:
                            fh.seek(pos)
                            job.say(fh.read())
                return
            running = self.model_running(key, self.running_containers(), self.active_units())
            seen_running |= running
            if proc is not None and proc.poll() is not None and proc.returncode != 0:
                raise SwapFailed(f"{m['title']} launcher exited with code {proc.returncode}. See the log above.")
            if proc is None and seen_running and not running:
                if unit:
                    tail = self._journal(unit, t0 - 5)[-25:]
                    job.say("\n".join(tail))
                    if self.llama_runner == "process":
                        if any(w in " ".join(tail).lower() for w in ("vk_error", "no vulkan devices",
                                                                     "failed to allocate", "out of memory")):
                            job.say("llama-server couldn't get the GPU or enough of its memory. Check the AMD driver "
                                    "and the GPU memory on the Provisioning tab.")
                    elif any(w in " ".join(tail).lower() for w in ("permission denied", "vk_error_initialization_failed",
                                                                   "no vulkan devices")):
                        job.say("If llama-server couldn't open the GPU from its sandbox, set "
                                "\"llamacpp_sandbox\": false in /etc/spark-swapper/models.json and switch again.")
                else:
                    _, logs = sh(["docker", "logs", "--tail", "25", m["container"]], timeout=20)
                    job.say(logs)
                raise SwapFailed(f"{m['title']} exited while loading.")
            if proc is None and not running and time.time() - t0 > 60:
                raise SwapFailed(f"{m['title']} is not running.")
            if proc is not None and proc.poll() == 0 and not running and time.time() - t0 > 90:
                raise SwapFailed(f"{m['title']}'s start script finished but nothing is serving.")
            if time.time() - t0 > timeout:
                if proc is not None and proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGTERM)
                raise SwapFailed(f"{m['title']} did not become ready within {int(timeout/60)} minutes.")
            if proc is None and not unit and time.time() - last_beat >= 30:
                last_beat = time.time()
                _, tail = sh(["docker", "logs", "--tail", "1", m["container"]], timeout=10)
                mem = meminfo()
                job.say(f"…still loading ({int(time.time()-t0)}s, {mem['available']:.0f} GiB free)"
                        + (f"  {tail[-160:]}" if tail else ""))
            time.sleep(3)

    @staticmethod
    def _chat_extras(m: dict) -> dict:
        """Ask for a plain, non-thinking reply in the speed check — unless the engine refuses the field.
        A model whose template switches thinking off another way names its own kwargs (a dict)."""
        tk = m.get("template_kwargs", True)
        if isinstance(tk, dict):
            return {"chat_template_kwargs": dict(tk)} if tk else {}
        return {"chat_template_kwargs": {"enable_thinking": False}} if tk else {}

    def measure(self, key: str, job: Job | None = None, usage: bool = True) -> dict | None:
        """Stream one ~256-token reply and time it: decode tokens per second after
        the first token. Returns {"decode", "ttft", "tokens", "reply"} or None when
        the request failed. Without `usage` the server isn't asked for token counts
        (for servers that refuse stream_options) and streamed chunks are counted."""
        m = self.models[key]
        body = {"model": m["served_id"], "max_tokens": 256, "temperature": 0, "stream": True,
                "messages": [{"role": "user", "content":
                              "In one paragraph of about 150 words, explain why the sky is blue."}],
                **self._chat_extras(m)}
        if usage:
            body["stream_options"] = {"include_usage": True}
        req = urllib.request.Request(f"http://127.0.0.1:{self.api_port}/v1/chat/completions",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {self.key}"})
        t0 = time.time()
        first = last = None
        chunks = 0
        usage = None
        text = []
        try:
            with urllib.request.urlopen(req, timeout=240) as r:
                for raw in r:
                    line = raw.decode(errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        ev = json.loads(data)
                    except ValueError:
                        continue
                    if ev.get("usage"):
                        usage = ev["usage"]
                    for ch in ev.get("choices") or []:
                        delta = ch.get("delta") or {}
                        piece = delta.get("content") or delta.get("reasoning_content") or ""
                        if piece:
                            now = time.time()
                            first = first or now
                            last = now
                            chunks += 1
                            text.append(piece)
        except (urllib.error.URLError, OSError, ValueError, TimeoutError) as e:
            if job:
                job.say(f"Speed check failed: {e}")
            return None
        tokens = int((usage or {}).get("completion_tokens") or chunks)
        if not first or not last or last <= first or tokens < 8:
            return {"decode": None, "ttft": round(first - t0, 2) if first else None, "tokens": tokens,
                    "reply": "".join(text)[:80]}
        return {"decode": round((tokens - 1) / (last - first), 1), "ttft": round(first - t0, 2),
                "tokens": tokens, "reply": "".join(text)[:80]}

    def _verify_chat_json(self, m: dict, body: dict, job: Job, timeout: int = 120) -> dict | None:
        """A test prompt, allowing DeepSeek's brief post-boot memory-pressure drain to clear.

        TensorFold can answer /v1/models while its guard refuses chat requests with 503 for a
        few hundred milliseconds. Retry only that model and only for a bounded period; other
        failures and every other model keep the existing immediate behavior.
        """
        url = f"http://127.0.0.1:{self.api_port}/v1/chat/completions"
        for attempt in range(46):
            r = http_json(url, self.key, timeout=timeout, body=body)
            if r and r.get("choices"):
                return r
            if m.get("host_preflight") != "dsv41" or attempt == 45:
                return r
            if attempt % 5 == 0:
                job.say("DeepSeek isn't accepting test prompts yet (often a short memory-pressure "
                        "drain after boot); retrying for up to 90 seconds…")
            time.sleep(2)
        return None  # the loop always returns at attempt 45

    def verify(self, key: str, job: Job):
        m = self.models[key]
        ng = self.cfg.get("nginx_port", 11443)
        if self.windows_edition:
            # no nginx front: apps use llama-server itself, on 127.0.0.1
            ok = self.serves(m, self.served())
            job.say(f"Model API http://127.0.0.1:{self.api_port}/v1 → {m['served_id']} ✓" if ok else
                    f"Warning: the model API on 127.0.0.1:{self.api_port} did not return {m['served_id']}.")
        else:
            d = http_json(f"https://127.0.0.1:{ng}/v1/models", self.key, timeout=8)
            if d and d.get("data") and self.serves(m, {"id": d["data"][0].get("id")}):
                job.say(f"nginx https://…:{ng}/v1 → {d['data'][0].get('id')} ✓")
            else:
                job.say(f"Warning: nginx on :{ng} did not return {m['served_id']} (got {d}).")
        front = self.front_state()
        if front["up"] and not front["enforces_key"] and m["kind"] in ("recipe-script",):
            job.say(f"Note: this model's server has no API key of its own, and the HTTPS front on :{ng} "
                    "wasn't set up by Spark Swapper, so it doesn't check the key either. Run "
                    f"Provisioning ▸ HTTPS front once to make :{ng} require the API key.")
        # The first request after a load is slow (shader and graph compilation on
        # some engines); warm up so the speed shown is the one you'll get.
        self._verify_chat_json(m, {"model": m["served_id"], "max_tokens": 16, "temperature": 0,
                                   "messages": [{"role": "user", "content": "Say hello."}],
                                   **self._chat_extras(m)}, job)
        result = self.measure(key, job) or self.measure(key, job, usage=False)
        if not result or not result.get("tokens"):
            # Some servers don't stream the way the speed check expects; a plain
            # request still proves the model answers (and one that refuses
            # chat_template_kwargs gets it without).
            body = {"model": m["served_id"], "max_tokens": 24, "temperature": 0,
                    "messages": [{"role": "user", "content": "Reply with exactly: ready"}]}
            r = self._verify_chat_json(m, {**body, **self._chat_extras(m)}, job, timeout=180)
            if not (r and r.get("choices")) and m.get("template_kwargs", True):
                r = self._verify_chat_json(m, body, job, timeout=180)
            if not (r and r.get("choices")):
                raise SwapFailed("The model is up but did not answer a test prompt.")
            txt = (r["choices"][0].get("message") or {}).get("content") or ""
            job.say(f"Test reply: {txt.strip()[:80]!r} (speed not measured)")
            return
        job.say(f"Test reply: {result.get('reply', '').strip()!r}")
        if result.get("decode"):
            job.say(f"Speed here: {result['decode']} tokens/s decode, first token after {result['ttft']} s "
                    f"({result['tokens']} tokens, thinking off).")
            self._save_measured(key, result)

    def _save_measured(self, key: str, result: dict):
        # Kept per build as well ("builds": name → figure), because a figure measured with one quantization says
        # nothing about another. The card's own fields stay the newest figure, as before.
        build = (self.models.get(key) or {}).get("build")

        def put(cur):
            cur = dict(cur or {})
            rec = {"decode": result["decode"], "ttft": result.get("ttft"), "at": time.time()}
            if isinstance(build, str) and build:
                old = cur.get(key) if isinstance(cur.get(key), dict) else {}
                builds = old.get("builds") if isinstance(old.get("builds"), dict) else {}
                rec = {**rec, "build": build, "builds": {**builds, build: rec}}
            cur[key] = rec
            return cur
        self.update_state("measured", put)

    @staticmethod
    def measured_for(measured: dict, key: str, build: str | None) -> dict | None:
        """The speed measured here for card `key` as build `build`, out of the state's "measured": that build's own
        figure, or one saved before figures were kept per build. Never another build's: a UD-Q8 figure isn't shown
        once the card runs UD-Q4."""
        rec = measured.get(key) if isinstance(measured, dict) else None
        if not isinstance(rec, dict):
            return None
        per = rec.get("builds") if isinstance(rec.get("builds"), dict) else {}
        if build and isinstance(per.get(build), dict):
            return {**per[build], "build": build}
        if build and rec.get("build") and rec["build"] != build:
            return None
        return {k: v for k, v in rec.items() if k != "builds"}

    # ── measure again: the speed check on the model that is serving, without a switch ──
    def begin_measure(self, by: str = "the page") -> str:
        """Time one reply from the serving model again, in the background (the card's "Measure speed"). Returns the
        model's key; `status()["measuring"]` names it until the result is saved."""
        if self.updating():
            raise RuntimeError("Spark Swapper is updating itself — try again in a minute.")
        if self.job and self.job.state == "running":
            raise RuntimeError("A switch is in progress — measure when it has finished.")
        key = self.status(fresh=True).get("active")
        if not key:
            raise ValueError("No model is serving.")
        with self._state_lock:
            if self.measuring:
                raise RuntimeError("Already measuring.")
            self.measuring = key
        title = self.models[key]["title"]

        def run():
            try:
                if DEMO:
                    time.sleep(2)
                    base = (self.models[key].get("perf") or {}).get("decode") or 40.0
                    result = {"decode": round(base * 0.97, 1), "ttft": 0.2, "tokens": 256}
                else:
                    result = self.measure(key) or self.measure(key, usage=False)
                if result and result.get("decode"):
                    self._save_measured(key, result)
                    self.activity(f"{title} measured again ({by}): {result['decode']} tok/s")
                else:
                    self.activity(f"Measuring {title} again ({by}) failed: it didn't stream a reply")
            except Exception as e:  # noqa: BLE001 — a background check must not take the service down
                self.activity(f"Measuring {title} again failed: {e}")
            finally:
                self.measuring = None
                self._status_cache = None
        threading.Thread(target=run, daemon=True).start()
        self._status_cache = None
        return key

    # ── cancelling a switch ──
    def cancel_job(self, by: str) -> Job:
        """Ask the running switch or restart to stop. It stops at its next safe point (while it waits for memory or
        for the model to answer) and goes back to what was serving, the way a failed switch does."""
        job = self.job
        if not job or job.state != "running":
            raise ValueError("Nothing is switching right now.")
        if not job.cancel_by:
            job.cancel_by = by
            job.say(f"Cancel asked for by {by}: stopping at the next safe point and bringing back what was serving…")
            self.activity(f"{by} cancelled {'the switch to' if job.kind == 'swap' else 'the restart of'} "
                          f"{self.models.get(job.target, {}).get('title', job.target)}")
        return job

    def _voice(self, what: str, job: Job):
        """Around a model load: pause the voice NIM (it holds memory and the GPU) and start it again afterwards.
        A voice problem is said in the log and never fails or holds up the switch."""
        voice = getattr(self, "voice", None)
        if voice is None:
            return
        try:
            getattr(voice, what)(job)
        except Exception as e:  # noqa: BLE001
            job.say(f"⚠ Voice: {e}")

    def _media(self, what: str, job: Job):
        """The same for the Images and Video tabs' servers (media.py): paused before the voice NIM, started again
        after it. A picture or video problem is said in the log and never fails or holds up the switch."""
        for section in ("images", "videos", "music", "threed"):
            media = getattr(self, section, None)
            if media is None:
                continue
            try:
                getattr(media, what)(job)
            except Exception as e:  # noqa: BLE001
                job.say(f"⚠ {media.tab}: {e}")

    @staticmethod
    def check_cancel(job: Job | None):
        # only while the job runs: the rollback that follows a cancel (the job is "failed" by then) must not stop too
        if job is not None and job.cancel_by and job.state == "running":
            raise SwapFailed(f"Cancelled by {job.cancel_by}.")

    # ── the swap ──
    def begin_swap(self, target: str) -> Job:
        if target not in self.models:
            raise ValueError("unknown model")
        if self.updating():
            raise RuntimeError("Spark Swapper is updating itself — try again in a minute.")
        if self.deleting == target:
            raise RuntimeError(f"{self.models[target]['title']} is being deleted.")
        if not self.install_state(target, fresh=True)["installed"]:
            raise NotInstalled(f"{self.models[target]['title']} isn't installed yet. Install it first.")
        if not self._swap_lock.acquire(blocking=False):
            raise RuntimeError("A swap is already in progress.")
        try:
            st = self.status(fresh=True)
            source = st["active"] or st["loading"]
            # no OpenClaw in the Windows edition, so no step for it (Vision Server finds the serving model by itself)
            steps = ["prepare", "stop", "memory", "start", "verify"] + ([] if self.windows_edition else ["openclaw"])
            job = Job(target, source, steps)
            self.job = job
            threading.Thread(target=self._run_swap, args=(job,), daemon=True).start()
            return job
        except Exception:
            self._swap_lock.release()
            raise

    def stop_serving(self) -> str:
        """Stop the model that is serving (or loading) and keep it stopped: it isn't brought back when Spark Swapper
        next starts. The Windows edition's "Stop it", which gives the PC its GPU memory back. Returns its title."""
        if self.updating():
            raise RuntimeError("Spark Swapper is updating itself — try again in a minute.")
        if not self._swap_lock.acquire(blocking=False):
            raise RuntimeError("A swap is in progress: cancel it, or wait for it to finish.")
        try:
            st = self.status(fresh=True)
            key = st["active"] or st["loading"]
            if not key:
                raise ValueError("No model is running.")
            title = self.models[key]["title"]
            job = Job("stop", key, ["stop"])
            self.stop_model(key, job)
            self.save_state(desired=None)
            self._status_cache = None
            self.activity(f"Stopped {title}; it stays stopped until a model is switched to.")
            return title
        finally:
            self._swap_lock.release()

    def _run_swap(self, job: Job):
        target, source = job.target, job.source
        cur = None
        try:
            cur = "prepare"; job.step(cur, "running")
            self.preflight(target, job)
            containers, units = self.running_containers(), self.active_units()
            legacy = set(self.models[target].get("legacy_containers") or []) & containers
            # The old llama.cpp 1214 container served the same model ID as TensorFold. Its API
            # response alone must not trick us into skipping the new engine's first load.
            already = self.status(fresh=True)["active"] == target and not legacy
            job.step(cur, "done")

            cur = "stop"; job.step(cur, "running")
            others = [k for k in self.models if k != target and self.model_running(k, containers, units)]
            if not others and not legacy:
                job.say("Nothing else is running.")
            for k in others:
                self.stop_model(k, job)
            self.stop_legacy_containers(target, job)
            job.step(cur, "done" if others or legacy else "skipped")

            if already:
                job.say(f"{self.models[target]['title']} is already serving — skipping the load.")
                job.step("memory", "skipped"); job.step("start", "skipped")
            else:
                if self.model_running(target, self.running_containers(), self.active_units()):
                    job.say("Target is half-loaded; restarting it cleanly.")
                    self.stop_model(target, job)
                cur = "memory"; job.step(cur, "running")
                self.check_cancel(job)
                self._media("pause_for_switch", job)
                self._voice("pause_for_switch", job)
                self.tune_host(target, job)
                self.wait_memory(target, job)
                job.step(cur, "done")
                cur = "start"; job.step(cur, "running")
                self.check_cancel(job)
                self.start_model(target, job)
                job.step(cur, "done")

            cur = "verify"; job.step(cur, "running")
            self.check_cancel(job)
            self.verify(target, job)
            job.step(cur, "done")

            oc_note = None
            if not self.windows_edition:    # the Windows edition has no OpenClaw (and no step for it: begin_swap)
                cur = "openclaw"; job.step(cur, "running")
                if not self.openclaw_installed():
                    job.say("OpenClaw isn't installed on this box — skipping. (Install it on the Provisioning tab.)")
                    job.step(cur, "skipped")
                elif not self.openclaw_in_use():
                    job.say("OpenClaw is switched off on this box (its gateway is disabled) — not repointing it. "
                            "Vision Server follows the new model by itself.")
                    job.step(cur, "skipped")
                elif self.openclaw_primary() == self.openclaw_ref(target) and already:
                    job.say("OpenClaw already points here.")
                    job.step(cur, "skipped")
                else:
                    try:
                        self.openclaw_point_to(target, job)
                        job.step(cur, "done")
                        oc_note = ("Existing OpenClaw chats may still remember the old model — start a new chat if "
                                   "one errors.")
                    except SwapFailed as e:
                        # The model is serving; only OpenClaw is behind. Don't throw the switch away.
                        job.say(f"⚠ {e}")
                        job.step(cur, "failed", str(e))
                        oc_note = f"The model is serving, but OpenClaw wasn't repointed: {e}"
            self.save_state(desired=target, last_swap={"to": target, "from": source, "at": time.time(), "ok": True})
            self.activity(f"Switched to {self.models[target]['title']}" + (f" (from {self.models[source]['title']})"
                                                                           if source in self.models else ""))
            job.state = "done"
            job.note = oc_note
        except Exception as e:  # noqa: BLE001 — every failure must reach the UI
            msg = str(e) if isinstance(e, SwapFailed) else f"{type(e).__name__}: {e}"
            job.say(f"✗ {msg}")
            if cur:
                job.step(cur, "failed", msg)
            job.error = msg
            job.state = "failed"
            self.save_state(last_swap={"to": target, "from": source, "at": time.time(), "ok": False, "error": msg})
            self.activity(f"Switching to {self.models[target]['title']} failed: {msg}")
            if source and source != target and cur in ("start", "verify", "memory"):
                self._rollback(job, source)
            elif job.cancel_by and cur in ("start", "verify"):
                # nothing to go back to: don't leave a half-loaded model holding the memory
                try:
                    if self.model_running(target, self.running_containers(), self.active_units()):
                        self.stop_model(target, job)
                except Exception as e2:  # noqa: BLE001
                    job.say(f"Couldn't stop it: {e2}")
        finally:
            self._voice("resume_after_switch", job)
            self._media("resume_after_switch", job)
            job.finished = time.time()
            self._status_cache = None
            self._swap_lock.release()

    def _rollback(self, job: Job, source: str):
        job.step("rollback", "running")
        job.say(f"Bringing {self.models[source]['title']} back so you are not left without a model…")
        try:
            if self.model_running(job.target, self.running_containers(), self.active_units()):
                self.stop_model(job.target, job)
            self.tune_host(source, job)
            self.wait_memory(source, job)
            self.start_model(source, job)
            if self.openclaw_in_use() and self.openclaw_primary() != self.openclaw_ref(source):
                self.openclaw_point_to(source, job)
            job.step("rollback", "done")
            job.note = f"{self.models[source]['title']} was restored and is serving again."
            self.save_state(desired=source)
        except Exception as e:  # noqa: BLE001
            job.step("rollback", "failed", str(e))
            job.say(f"✗ Rollback failed too: {e}")

    # ── a card's window and switches: saved for its next start, or a restart when it is serving ──
    @staticmethod
    def context_label(tokens: int | None) -> str:
        if not isinstance(tokens, int) or not tokens:
            return "?"
        return f"{tokens // 1048576}M" if tokens % 1048576 == 0 else f"{tokens // 1024}K"

    def describe_settings(self, m: dict, tokens: int | None, switches: dict | None, old_tokens: int | None = None,
                          old_switches: dict | None = None, build: str | None = None,
                          old_build: str | None = None) -> str:
        """What a change does, in words: "UD-Q5_K_M → UD-Q6_K, 256K → 128K, abliterated on"."""
        parts = []
        if build is not None and old_build is not None and build != old_build:
            parts.append(f"{self.variant_label(m, old_build)} → {self.variant_label(m, build)}")
        if tokens is not None and old_tokens is not None and tokens != old_tokens:
            parts.append(f"{self.context_label(old_tokens)} → {self.context_label(tokens)}")
        labels = {s["name"]: s.get("label", s["name"]) for s in self.switches_of(m)}
        for name, on in (switches or {}).items():
            if old_switches is None or bool(old_switches.get(name)) != bool(on):
                label = labels.get(name, name)
                label = label if re.match(r"[A-Z]{2}", label) else label[:1].lower() + label[1:]
                parts.append(f"{label} {'on' if on else 'off'}")
        return ", ".join(parts) or "no change"

    def begin_context(self, key: str, tokens: int) -> Job | None:
        """Serve card `key` at `tokens` of context (one of its catalog "contexts"). See begin_settings."""
        return self.begin_settings(key, context=tokens)

    def begin_settings(self, key: str, context: int | None = None, switches: dict | None = None,
                       build: str | None = None) -> Job | None:
        """Change card `key`'s build (quantization), window and/or switches. The choice is saved; when that model is
        the one serving, it restarts with it — a job like a switch (steps, a log, and the old settings back if the new
        ones won't start). None when there's nothing to restart: the model isn't serving (the choice applies the next
        time it's switched to) or already serves those settings."""
        m = self.models.get(key)
        if not m:
            raise ValueError("Unknown model.")
        contexts, offered = self.contexts_of(m), {s["name"]: s for s in self.switches_of(m)}
        builds = self.builds_of(m)
        if context is not None:
            if not contexts:
                raise ValueError(f"{m['title']}'s context can't be changed here.")
            if not self.context_profile(m, context):
                labels = " or ".join(c.get("label") or self.context_label(c["tokens"]) for c in contexts)
                raise ValueError(f"{m['title']} can be served at {labels} only.")
        if build is not None:
            if not builds:
                raise ValueError(f"{m['title']} comes in one build only.")
            if build not in builds:
                names = [str(info.get("label", b)) for b, info in self.builds_by_size(m)]
                labels = f"{', '.join(names[:-1])} or {names[-1]}" if len(names) > 1 else names[0]
                raise ValueError(f"{m['title']} comes as {labels} only.")
        switches = dict(switches or {})
        for name, on in switches.items():
            if name not in offered:
                raise ValueError(f"{m['title']} has no setting called {name!r}." if offered
                                 else f"{m['title']} has no settings to change here.")
            if not isinstance(on, bool):
                raise ValueError(f"Say true or false for {name}.")
        if context is None and not switches and build is None:
            raise ValueError("Nothing to change.")
        old_sw = dict(m.get("switches_on") or {})
        changed = {n: v for n, v in switches.items() if bool(old_sw.get(n)) != v}
        old_build = m.get("build") if builds else None
        new_build = (build if build is not None else old_build) if builds else None
        build_changed = new_build != old_build
        # the card as it would be: another window can mean another build (a variant) with other abilities
        moved = context is not None and context != m.get("context")
        target = self.preview(key, context if moved else m.get("context"), {**old_sw, **switches},
                              build=new_build) if moved or build_changed else m
        target = target or m
        for name, on in changed.items():
            why = self.switch_blocker(target, offered[name]) if on else None
            if why:
                raise ValueError(why)
        # a build that isn't downloaded yet can be chosen while the card has nothing installed (then its Install
        # fetches that one); otherwise it is installed first, from Options…, so the card never stops being usable
        if build_changed and self.install_state(key)["installed"] and not self.variant_installed(key, new_build):
            raise ValueError(f"{self.variant_label(m, new_build)} isn't installed yet. Install it from Options… on the "
                             "card first (the model that is serving keeps serving).")
        if target is not m:
            for name, on in {**old_sw, **switches}.items():
                why = self._switch_unsupported(target, offered[name]) if on and name in offered else None
                if why:
                    raise ValueError(f"{why} Turn it off first, or keep the window as it is.")
            variant = target.get("variant")
            if variant and variant != m.get("variant") and not self.variant_installed(key, variant):
                label = self.variants_of(target)[variant].get("label", "another build")
                raise ValueError(f"{self.context_label(context)} runs {label}, which isn't installed yet. Install it "
                                 "from Options… on the card first (the model that is serving keeps serving).")
            if not variant and m.get("variant") and not DEMO and not self._default_build_installed(key):
                raise ValueError(f"{self.context_label(context)} runs {m['title']}'s own build, which isn't installed "
                                 "any more. Install it again from the card first.")
        if self.updating():
            raise RuntimeError("Spark Swapper is updating itself — try again in a minute.")
        if self.job and self.job.state == "running":
            raise RuntimeError("A switch is already in progress.")
        st = self.status(fresh=True)
        old = int(m["context"])
        new = context if context is not None else old
        new_sw = {**old_sw, **switches} if offered else None
        what = self.describe_settings(m, new, changed, old, old_sw, new_build, old_build)
        if key not in (st["active"], st["loading"]):
            if old != new or changed or build_changed:
                self._choose(key, new if contexts else None, new_sw, new_build)
                said = what if changed or build_changed else f"context set to {self.context_label(new)}"
                self.activity(f"{m['title']}: {said} — it applies the next time it's switched to")
            return None
        served = (st["models"].get(key) or {}).get("served_context")
        if old == new and served in (None, new) and not changed and not build_changed:
            return None
        if not self._swap_lock.acquire(blocking=False):
            raise RuntimeError("A switch is already in progress.")
        try:
            kind = "settings" if changed or build_changed else "context"
            job = Job(key, key, [kind, "pictures", "stop", "memory", "start", "verify"])
            job.kind, job.context, job.change = kind, new, what
            self.job = job
            threading.Thread(target=self._run_settings,
                             args=(job, served or old, old_sw if offered else None, new_sw, old_build, new_build),
                             daemon=True).start()
            return job
        except Exception:
            self._swap_lock.release()
            raise

    def _run_settings(self, job: Job, old: int, old_sw: dict | None, new_sw: dict | None,
                      old_build: str | None = None, new_build: str | None = None):
        key, tokens = job.target, job.context
        m0 = self.models[key]
        title, has_contexts = m0["title"], bool(self.contexts_of(m0))
        new, what = self.context_label(tokens), job.change or ""
        settings = job.kind == "settings"
        profile = self.context_profile(m0, tokens)
        cur = None
        try:
            cur = job.steps[0]["key"]; job.step(cur, "running")
            job.say(f"{title}: {what}")
            self.activity(f"{title}: changing {what}")
            job.step(cur, "done")

            cur = "pictures"; job.step(cur, "running")
            if profile and not profile.get("pictures") and self.pictures_installed() and self.pictures_enabled():
                self.set_pictures(False, by=f"the switch to {new}", job=job)
                job.step(cur, "done", f"pictures turned off — there's no room for them next to {new}")
            else:
                job.step(cur, "skipped")

            # stopped with the settings it was started with (another window can mean another build and container),
            # and only then the new ones are saved
            cur = "stop"; job.step(cur, "running")
            self.stop_model(key, job)
            self._choose(key, tokens if has_contexts else None, new_sw, new_build)
            m = self.models[key]
            touched = set((profile or {}).get("env") or {})
            for s in self.switches_of(m):
                touched |= set(s.get("on") or {}) | set(s.get("off") or {})
            # a recipe takes its settings in its environment; a container's are in its command line (docker_run)
            shown = shown_env({k: v for k, v in (m.get('env') or {}).items() if k in touched}) or what
            job.say(f"New settings: {shown}" + (f" — runs from {m['dir']}" if m.get("variant") and m.get("dir") else ""))
            job.step(cur, "done")
            cur = "memory"; job.step(cur, "running")
            self.check_cancel(job)
            self._media("pause_for_switch", job)
            self._voice("pause_for_switch", job)
            self.tune_host(key, job)
            self.wait_memory(key, job)
            job.step(cur, "done")
            cur = "start"; job.step(cur, "running")
            self.check_cancel(job)
            self.start_model(key, job)
            job.step(cur, "done")
            cur = "verify"; job.step(cur, "running")
            self.check_cancel(job)
            self.verify(key, job)
            served = (self.served() or {}).get("context")
            if has_contexts and served and served != tokens:
                raise SwapFailed(f"The model came back serving {self.context_label(served)}, not {new}.")
            job.say(f"Serving with {what} ✓" if settings else f"Serving {new} ✓")
            job.step(cur, "done")

            self.save_state(last_context={"model": key, "to": tokens, "from": old, "change": what,
                                          "at": time.time(), "ok": True})
            self.activity(f"{title} serves with {what} now" if settings else f"{title} serves {new} now")
            job.state = "done"
            if profile and profile.get("pictures") and self.pictures_installed() and not self.pictures_enabled():
                job.note = "There's room for pictures now — turn them on below."
        except Exception as e:  # noqa: BLE001 — every failure must reach the UI
            msg = str(e) if isinstance(e, SwapFailed) else f"{type(e).__name__}: {e}"
            job.say(f"✗ {msg}")
            if cur:
                job.step(cur, "failed", msg)
            job.error = msg
            job.state = "failed"
            self.save_state(last_context={"model": key, "to": tokens, "from": old, "change": what,
                                          "at": time.time(), "ok": False, "error": msg})
            self.activity(f"{title}: changing {what} failed: {msg}")
            if cur in ("memory", "start", "verify"):
                self._settings_rollback(job, key, old if has_contexts else None, old_sw, old_build)
        finally:
            self._voice("resume_after_switch", job)
            self._media("resume_after_switch", job)
            job.finished = time.time()
            self._status_cache = None
            self._swap_lock.release()

    def _settings_rollback(self, job: Job, key: str, old: int | None, old_sw: dict | None,
                           old_build: str | None = None):
        title = self.models[key]["title"]
        settings = job.kind == "settings" or old is None
        was = "its previous settings" if settings else self.context_label(old)
        job.step("rollback", "running")
        job.say(f"Bringing {title} back {'with' if settings else 'at'} {was} so you are not left without a model…")
        try:
            new_container = self.models[key].get("container")
            if self.model_running(key, self.running_containers(), self.active_units()):
                self.stop_model(key, job)          # whatever the new settings started
            self._choose(key, old, old_sw, old_build)
            if self.models[key].get("container") != new_container and \
                    self.model_running(key, self.running_containers(), self.active_units()):
                self.stop_model(key, job)
            self.tune_host(key, job)
            self.wait_memory(key, job)
            self.start_model(key, job)
            job.step("rollback", "done")
            job.note = f"{title} is serving again {'with' if settings else 'at'} {was}."
            self.activity(f"{title} is back {'with' if settings else 'at'} {was}")
        except Exception as e:  # noqa: BLE001
            job.step("rollback", "failed", str(e))
            job.say(f"✗ Bringing it back failed too: {e}")
            self.activity(f"{title}: bringing it back failed too: {e}")

    # ── pictures: Qwen-Image in ComfyUI (the box user's qwen-image.service, started on demand by qwen-image) ──
    def _pictures_paths(self) -> dict:
        home = Path(self.home)
        return {"cli": home / ".local" / "bin" / "qwen-image",
                "unit": home / ".config" / "systemd" / "user" / PICTURES_UNIT,
                "flag": home / "qwen-image" / "enabled.json",
                "stamp": home / "qwen-image" / "last-used"}

    def pictures_installed(self) -> bool:
        if DEMO:
            return True
        p = self._pictures_paths()
        return p["cli"].is_file() and p["unit"].is_file()

    def pictures_enabled(self) -> bool:
        """The switch on the page. Before it was ever used: on, if pictures are installed."""
        if DEMO:
            return bool((self.load_state().get("demo_pictures") or {"enabled": True})["enabled"])
        try:
            return bool(json.loads(self._pictures_paths()["flag"].read_text()).get("enabled", True))
        except (OSError, ValueError, AttributeError):
            return self.pictures_installed()

    def _user_systemctl(self, *args: str, timeout: float = 30) -> tuple[int, str]:
        uid = self._uid(self.user)
        argv, env = self.as_user(["systemctl", "--user", *args],
                                 {"XDG_RUNTIME_DIR": f"/run/user/{uid}",
                                  "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus"})
        return sh(argv, timeout=timeout, env=env)

    def _user_journal(self, lines: int = 40) -> list[str]:
        uid = self._uid(self.user)
        argv, env = self.as_user(["journalctl", "--user", "-u", PICTURES_UNIT, "-n", str(lines), "--no-pager",
                                  "-o", "short-iso"], {"XDG_RUNTIME_DIR": f"/run/user/{uid}"})
        rc, out = sh(argv, timeout=15, env=env)
        return [ANSI.sub("", ln) for ln in out.splitlines()][-lines:] if rc == 0 else [out.strip()]

    def pictures_running(self) -> bool:
        if DEMO or not self.pictures_installed():
            return False
        return self._user_systemctl("is-active", PICTURES_UNIT, timeout=10)[1].strip() == "active"

    def _picture_room(self, st: dict) -> tuple[dict | None, int | None, bool | None, str | None]:
        """(serving card, its window, whether Qwen-Image fits beside that window, the label of a window that leaves
        room). The room is None when the card's window isn't one of its catalog contexts (nothing to say then)."""
        active = st.get("active")
        m = self.models.get(active) if active else None
        if not m:
            return None, None, None, None
        served = (st["models"].get(active) or {}).get("served_context") or m.get("context")
        profile = self.context_profile(m, served)
        roomy = next((c.get("label") or self.context_label(c["tokens"]) for c in self.contexts_of(m)
                      if c.get("pictures")), None)
        return m, served, (bool(profile.get("pictures")) if profile else None), roomy

    def pictures_status(self, log: bool = False) -> dict:
        """Whether pictures can be made now, and every check that says so."""
        installed = self.pictures_installed()
        enabled = installed and self.pictures_enabled()
        running = installed and self.pictures_running()
        st = self.status()
        active = st.get("active")
        m, served, room, roomy = self._picture_room(st)
        available = float((st.get("memory") or {}).get("available") or 0)
        try:
            last_used = self._pictures_paths()["stamp"].stat().st_mtime if not DEMO else None
        except OSError:
            last_used = None
        checks = [
            {"key": "installed", "ok": installed,
             "text": "qwen-image and its service are installed" if installed else
                     "Not installed on this box (~/.local/bin/qwen-image and qwen-image.service)"},
            {"key": "switch", "ok": enabled,
             "text": "Turned on here" if enabled else "Turned off here — qwen-image says so instead of drawing"},
        ]
        if m and room is not None:
            checks.append({"key": "context", "ok": room,
                           "text": f"{m['title']} serves {self.context_label(served)} — there's room" if room else
                                   f"{m['title']} serves {self.context_label(served)}: no room for pictures next to "
                                   f"it{f' (switch to {roomy})' if roomy else ''}"})
        elif not active:
            checks.append({"key": "context", "ok": False, "text": "No model is serving"})
        if running:
            checks.append({"key": "memory", "ok": True,
                           "text": f"ComfyUI is loaded (it holds ~17 GB); {available:.1f} GiB free"})
        else:
            checks.append({"key": "memory", "ok": available >= PICTURES_NEED_GIB,
                           "text": f"{available:.1f} GiB free; a picture needs {PICTURES_NEED_GIB} GiB free to start"})
        ready = all(c["ok"] for c in checks)
        out = {
            "installed": installed, "enabled": enabled, "running": running, "ready": ready,
            "room": room, "available_gib": available, "need_gib": PICTURES_NEED_GIB, "last_used": last_used,
            "unit": PICTURES_UNIT, "checks": checks,
            "summary": ("Off" if not enabled else
                        "Running — ComfyUI is loaded" if running else
                        "On — starts when a picture is asked for" if ready else
                        next(c["text"] for c in checks if not c["ok"])) if installed else "Not installed",
        }
        if log:
            out["log"] = [] if DEMO or not installed else self._user_journal()
            out["activity"] = self.activity_tail()
        return out

    def set_pictures(self, enabled: bool, by: str = "the page", job: Job | None = None) -> dict:
        """Turn pictures on or off. Off stops ComfyUI at once (its memory goes back to the model); on only allows them —
        ComfyUI starts when a picture is asked for."""
        if enabled and not self.pictures_installed():
            raise ValueError("Pictures aren't installed on this box (~/.local/bin/qwen-image).")
        if enabled:
            m, served, room, roomy = self._picture_room(self.status(fresh=True))
            if room is False:
                raise RuntimeError(f"{m['title']} serves {self.context_label(served)}, which leaves no room for "
                                   f"pictures.{f' Switch it to {roomy} first.' if roomy else ''}")
        say = job.say if job else (lambda _m: None)
        flag = {"enabled": bool(enabled), "by": by, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        if DEMO:
            self.save_state(demo_pictures=flag)
        else:
            path = self._pictures_paths()["flag"]
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(flag) + "\n")
            owner = self.box_owner()
            if owner and is_root():
                os.chown(tmp, *owner)
            tmp.replace(path)
            if not enabled and self.pictures_running():
                rc, out = self._user_systemctl("stop", PICTURES_UNIT, timeout=60)
                say(f"Stopped {PICTURES_UNIT}" if rc == 0 else f"Couldn't stop {PICTURES_UNIT}: {out.strip()}")
        say(f"Pictures turned {'on' if enabled else 'off'}")
        self.activity(f"Pictures turned {'on' if enabled else 'off'} ({by})")
        return self.pictures_status()

    # ── crashes: the boot before this one, the low-memory guard ──
    def check_previous_boot(self) -> dict | None:
        """Judge how the boot before this one ended (crashlog.Boots.previous_boot; journalctl the first time, then
        its kept verdict) and keep the banner's summary in last_crash when it ended without a shutdown."""
        try:
            v = self.crashlog.previous_boot()
        except Exception as e:  # noqa: BLE001 — never stops the service
            self.activity(f"Couldn't judge how the last boot ended: {e}")
            return None
        import crashlog as crashlog_mod
        summary = crashlog_mod.crash_summary(v)
        if summary and summary.get("key") in self.models and not summary.get("title"):
            summary["title"] = self.models[summary["key"]]["title"]
        self.last_crash = summary
        return summary

    def crash_status(self, st: dict | None = None) -> dict:
        """The status's "last_crash" (until dismissed), "guard_stop" (the low-memory guard's last stop, until
        dismissed) and "critical" (a latched GPU or a chip at 100 °C, from the last memory sample). Never raises."""
        st = self.load_state() if st is None else st
        out = {"last_crash": None, "guard_stop": None, "critical": []}
        try:
            if DEMO and self.last_crash is None:
                self.check_previous_boot()
            lc = self.last_crash
            if lc and st.get("crash_ack") != lc.get("boot_id"):
                out["last_crash"] = lc
            gs = st.get("guard_stop")
            if isinstance(gs, dict) and st.get("guard_ack") != gs.get("t"):
                out["guard_stop"] = gs
            out["critical"] = self.crashlog.critical()
        except Exception:  # noqa: BLE001 — the banners never break the status poll
            pass
        return out

    def ack_crash(self, what: str = "crash") -> bool:
        """Dismiss the banner of the previous boot's crash ("crash") or of the guard's last stop ("guard")."""
        st = self.load_state()
        if what == "guard":
            gs = st.get("guard_stop")
            if not isinstance(gs, dict):
                return False
            self.save_state(guard_ack=gs.get("t"))
        else:
            if not self.last_crash:
                return False
            self.save_state(crash_ack=self.last_crash.get("boot_id"))
        self._status_cache = None
        return True

    def note_guard_stop(self, rec: dict):
        """The low-memory guard killed the serving model: say so, keep it from coming back by itself (a restart of
        the Swapper would bring the last chosen model back) and let the next status poll see it gone."""
        self.activity(rec.get("text") or f"Spark Swapper stopped {rec.get('title')}: memory ran out")
        try:
            self.memwatch._add("guard", rec.get("text") or "low-memory guard", rec.get("t") or time.time())
        except Exception:  # noqa: BLE001
            pass
        st = self.load_state()
        self.save_state(guard_stop={k: rec.get(k) for k in ("t", "key", "title", "available_gib", "psi_full",
                                                            "reason", "method", "text")},
                        **({"desired": None} if st.get("desired") == rec.get("key") else {}))
        self._status_cache = None

    def keep_crashed_run(self, key: str) -> list[str]:
        """Before a recipe card starts again: its container's log and inspect, if the last run exited without the
        Swapper stopping it (a crash, a kill, the box going down) — the recipe's own cleanup would remove them."""
        m = self.models.get(key) or {}
        if not m.get("container") or DEMO:
            return []
        import crashlog as crashlog_mod
        try:
            prev = self.crashlog.boots._verdict_for or (self.last_crash or {}).get("boot_id")
            got = crashlog_mod.keep_exited_run(self.state_dir, m["container"], self.crashlog.boots.current,
                                               secrets=crashlog_mod.secrets_of(self), prev_boot=prev,
                                               boot_start=crashlog_mod.boot_started(self.crashlog.root))
        except Exception:  # noqa: BLE001 — never holds up a start
            return []
        if got:
            self.activity(f"Kept the log of {m['title']}'s last run (its container had exited) in "
                          f"{Path(got[0]).parent}")
        return got

    # ── boot reconcile ──
    def reconcile_at_boot(self):
        """Bring the last chosen model back (see _reconcile_model), then the voice NIM Vision Server was using, then
        the picture and video servers that ran beside it: after the model, so a loading model always gets its memory
        first. Downloads whose pin moved to a new commit are linked into it first (carry_pins). How the last boot
        ended is judged first: a model that served when the box went down isn't started again by itself."""
        self.check_previous_boot()
        try:
            self.carry_pins()
        except Exception as e:  # noqa: BLE001 — never stops the service
            self.activity(f"Couldn't link a moved download into its new commit: {e}")
        try:
            self._reconcile_model()
        finally:
            self._reconcile_voice()
            self._reconcile_media()

    def _reconcile_voice(self):
        voice = getattr(self, "voice", None)
        if voice is None:
            return
        try:
            for _ in range(90):             # a model docker revived by itself may still be loading
                if not self.status(fresh=True).get("loading"):
                    break
                time.sleep(10)
            msg = voice.at_start()
            if msg:
                self.activity(f"Voice, at start: {msg}")
        except Exception as e:  # noqa: BLE001 — never stops the service
            self.activity(f"Voice: couldn't start it at boot: {e}")

    def _reconcile_media(self):
        """The Images and Video tabs' servers (media.Media.at_start): one that ran instead of the chat model is
        forgotten, one that ran beside it starts again if there's room."""
        for section in ("images", "videos", "music", "threed"):
            media = getattr(self, section, None)
            if media is None:
                continue
            try:
                msg = media.at_start()
                if msg:
                    self.activity(f"{media.tab}, at start: {msg}")
            except Exception as e:  # noqa: BLE001 — never stops the service
                self.activity(f"{media.tab}: couldn't start it at boot: {e}")

    def _hold_docker_after_crash(self, keys: list) -> str:
        """The boot breaker for docker-kind models: dockerd starts their containers by itself at boot (restart=
        unless-stopped), before the Swapper runs. Turn that policy off and stop the container if it already runs, so
        the model the box went down with stays off. What was done, as a clause for the activity line ("" when none
        of `keys` is a docker-kind model)."""
        said = []
        for key in dict.fromkeys(k for k in keys if k):
            m = self.models.get(key) or {}
            if m.get("kind") not in DOCKER_KINDS or not m.get("container"):
                continue
            c = m["container"]
            rc, out = sh(["docker", "update", "--restart", "no", c], timeout=20)
            if c in self.running_containers():
                rc2, out2 = sh(["docker", "stop", "-t", "60", c], timeout=90)
                said.append(f"docker had started {m.get('title') or key} again by itself at boot: stopped it"
                            + ("" if rc2 == 0 else f" (docker stop failed: {out2.strip()[-200:]})")
                            + " and turned off its restart policy" + ("" if rc == 0 else " (that failed)"))
            elif rc == 0:
                said.append(f"turned off docker's restart policy for {m.get('title') or key}, so it stays stopped")
            else:
                said.append(f"couldn't turn off docker's restart policy for {m.get('title') or key}: "
                            f"{out.strip()[-200:]}")
        return "; " + "; ".join(said) if said else ""

    def _reconcile_model(self):
        """If nothing is serving a few minutes after the service starts, bring
        up the model that was last chosen. Docker already revives SGLang on its
        own (restart=unless-stopped), so in practice this restarts the recipe
        scripts and llama.cpp, whose servers don't survive a reboot."""
        st0 = self.load_state()
        if "desired" not in st0:
            # First run: adopt whatever is serving now as the baseline.
            active = self.status(fresh=True)["active"]
            if active:
                self.save_state(desired=active)
        if not self.cfg.get("boot_autostart", True):
            return
        desired = self.load_state().get("desired")
        if desired not in self.models:
            return
        crash = self.last_crash
        if crash and crash.get("key") and not self.cfg.get("boot_autostart_after_crash", False):
            # the box went down hard while a model served: starting it again could take it down again, unwatched
            crash["autostart_blocked"] = desired
            title = crash.get("title") or self.models.get(crash["key"], {}).get("title") or crash["key"]
            import crashlog as crashlog_mod
            said = self._hold_docker_after_crash([crash["key"], desired])
            self.activity(f"The box went down at {crashlog_mod._when(crash.get('t'))} while {title} was serving; "
                          f"not starting {self.models[desired]['title']} again by itself{said} (start it on the "
                          "Models tab, or set boot_autostart_after_crash)")
            return
        time.sleep(120)
        if self.job and self.job.state == "running":
            return
        st = self.status(fresh=True)
        if st["active"] or st["loading"] or port_open(self.api_port):
            return
        # a picture or video model runs instead of the chat model (the Swapper restarted meanwhile): leave it be
        try:
            instead = any(getattr(self, s).instead_alive() for s in ("images", "videos", "music", "threed") if hasattr(self, s))
        except Exception:  # noqa: BLE001 — a picture or video problem never keeps the chat model away
            instead = False
        if instead:
            return
        try:
            self.begin_swap(desired)
        except (RuntimeError, ValueError):
            pass

    # ── credentials / connecting ──
    def public_host(self, request_host: str | None = None) -> str:
        """The address other machines should use: the one the browser used to
        reach this page (unless that was localhost), else the configured one."""
        if request_host:
            h = request_host.strip()
            if h.startswith("["):
                h = h[1:h.index("]")] if "]" in h else h
            elif h.count(":") == 1:
                h = h.split(":", 1)[0]
            if h and h not in ("localhost", "127.0.0.1", "::1"):
                return h
        return self.cfg.get("public_host") or "127.0.0.1"

    def connect_info(self, cert_path: Path, port: int, request_host: str | None = None) -> dict:
        host = self.public_host(request_host)
        hp = f"[{host}]" if ":" in host else host
        ng = self.cfg.get("nginx_port", 11443)
        st = self.status()
        active = st["models"].get(st["active"] or "") or {}
        kind = self.platform_short
        if self.windows_edition:
            # this PC only, over plain HTTP: the page and llama-server listen on 127.0.0.1
            swapper_url, api_base = f"http://127.0.0.1:{port}", f"http://127.0.0.1:{self.api_port}/v1"
        else:
            swapper_url, api_base = f"https://{hp}:{port}", f"https://{hp}:{ng}/v1"
        return {
            "name": f"{kind} ({self.hostname()})",
            "hostname": self.hostname(),
            "platform": self.platform,
            "edition": "windows" if self.windows_edition else "linux",
            "version": self.version,
            "swapper_url": swapper_url,
            "api_base": api_base,
            "api_key": self.key,
            "model": active.get("served_id"),
            "context": active.get("served_context") or active.get("context"),
            "fingerprint": None if self.windows_edition else
                cert_fingerprint(cert_path) or (":".join(["00"] * 32) if DEMO else None),
            # The certificate the model API's port presents, which apps pin for their model route: this page's own
            # when Spark Swapper's front serves it, but whatever really answers there otherwise.
            "api_fingerprint": None if self.windows_edition else
                (served_fingerprint(ng) if not DEMO else None)
                or cert_fingerprint(cert_path) or (":".join(["00"] * 32) if DEMO else None),
            "anthropic_api": bool(active.get("anthropic_api")),
            "title": active.get("title"),
            # what the serving model takes besides text, for the image example on the Connect tab
            "inputs": active.get("inputs") or (["images", "video"] if active.get("vision") else []),
            # the models that speak the Anthropic Messages API (installed ones first), for the Claude Code guide
            "anthropic_models": [m["title"] for m in sorted(st["models"].values(), key=lambda x: x.get("order", 9))
                                 if m.get("anthropic_api") and m.get("installed")]
                                or [m["title"] for m in sorted(st["models"].values(), key=lambda x: x.get("order", 9))
                                    if m.get("anthropic_api")],
            # the installed models that read images, for "switch to one of these" when the serving one doesn't
            "vision_models": [m["title"] for m in sorted(st["models"].values(), key=lambda x: x.get("order", 9))
                              if m.get("vision") and m.get("installed")],
        }

    def credentials(self, request_host: str | None = None) -> dict:
        host = self.public_host(request_host)
        hp = f"[{host}]" if ":" in host else host
        ng = self.cfg.get("nginx_port", 11443)
        if self.windows_edition:
            st = self.status()
            return {
                "openclaw": {"token": None, "password": None, "auth_mode": None, "dashboard_url": None},
                "api": {"key": self.key, "base_url": f"http://127.0.0.1:{self.api_port}/v1",
                        "model": st["models"].get(st["active"] or "", {}).get("served_id"),
                        "found_in": [], "other_keys": {}, "openclaw_provider_keys": []},
                "windows": True, "demo": DEMO,
            }
        if DEMO:
            return {
                "openclaw": {"token": None, "password": None, "auth_mode": None,
                             "dashboard_url": f"https://{hp}:{ng}/"},
                "api": {"key": self.key, "base_url": f"https://{hp}:{ng}/v1",
                        "model": self.status()["models"].get(self.status()["active"] or "", {}).get("served_id"),
                        "found_in": [], "other_keys": {}, "openclaw_provider_keys": []},
                "demo": True,
            }
        oc = self.openclaw_config()
        gw = (oc.get("gateway") or {})
        auth = gw.get("auth") or {}
        token = auth.get("token")
        if not token:
            p = Path(self.cfg["openclaw"]["home"]) / ".openclaw/gateway_token"
            try:
                token = p.read_text().strip() or None
            except OSError:
                pass
        password = auth.get("password")

        found_keys: dict[str, list[str]] = {}
        for f in self.cfg.get("credential_sources", []):
            try:
                txt = Path(f).read_text(errors="replace")
            except OSError:
                continue
            for k in re.findall(r"--api-key\s+['\"]?([A-Za-z0-9._\-]+)", txt) + \
                     re.findall(r"API_KEY=['\"]?([A-Za-z0-9._\-]+)", txt) + \
                     re.findall(r"Bearer ([A-Za-z0-9._\-]+)", txt) + \
                     re.findall(r"API key:\s*([A-Za-z0-9._\-]+)", txt):
                if k.startswith("$"):
                    continue
                found_keys.setdefault(k, []).append(Path(f).name)
        provider_keys = {name: p.get("apiKey") for name, p in
                         ((oc.get("models") or {}).get("providers") or {}).items() if p.get("apiKey")}
        api_key = self.key
        st = self.status()
        return {
            "openclaw": {
                "token": token,
                "password": password,
                "auth_mode": auth.get("mode"),
                "dashboard_url": f"https://{hp}:{ng}/" + (f"#token={token}" if token else ""),
            },
            "api": {
                "key": api_key,
                "base_url": f"https://{hp}:{ng}/v1",
                "model": st["models"].get(st["active"] or "", {}).get("served_id"),
                "found_in": sorted(set(found_keys.get(api_key, []))),
                "other_keys": {k: sorted(set(v)) for k, v in found_keys.items() if k != api_key},
                "openclaw_provider_keys": sorted({k for k in provider_keys.values()}),
            },
        }
