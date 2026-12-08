"""Tests for the Voice tab (2.5): the speech models Vision Server talks with, which Spark Swapper installs,
starts, pauses around model switches and tells Vision Server about (/api/status "voice").

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import config  # noqa: E402
import fetch  # noqa: E402
import storage  # noqa: E402
import voice as voice_mod  # noqa: E402
import winplat  # noqa: E402
from engine import Engine, Job  # noqa: E402
from installer import Installer  # noqa: E402
from test_swapper import TempDir, free_port, site  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"
CATALOG = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
KEY = "nvapi-" + "k" * 64
KEY2 = "nvapi-" + "z" * 64
MAGPIE = "swapper-voice-magpie"
ZEROSHOT = "swapper-voice-magpie-zeroshot"


def wait(job, timeout=30.0):
    end = time.time() + timeout
    while job.state == "running" and time.time() < end:
        time.sleep(0.05)
    return job


def log_of(job) -> str:
    return "\n".join(m for _, m in job.log)


# ─────────────────────────────── the catalog ───────────────────────────────

class VoiceCatalogTests(unittest.TestCase):
    def test_entries_are_well_formed(self):
        voices = {k: v for k, v in CATALOG["voices"].items() if isinstance(v, dict)}
        self.assertEqual(set(voices), {"kokoro", "magpie", "magpie-zeroshot", "parakeet-v2", "parakeet-v3",
                                       "parakeet-ultra"})
        # each speech NIM has its own container, port and model cache; two may share an image
        nims = [v for v in voices.values() if v.get("kind") == "nim"]
        for f in ("container", "port", "cache"):
            self.assertEqual(len({v[f] for v in nims}), len(nims), f"two speech NIMs share a {f}")
        for v in nims:      # nor the model API's, the page's or the Images and Video servers' port
            self.assertNotIn(v["port"], (8888, 8898, 8899, 8999), v["title"])
        zeroshot = voices["magpie-zeroshot"]
        self.assertEqual(zeroshot["image"], voices["magpie"]["image"], "NVIDIA ships Zeroshot in Magpie's image")
        self.assertIn("name=magpie-tts-zeroshot", zeroshot["profile"], "without name= the image loads Multilingual")
        self.assertEqual(zeroshot["platforms"], ["nvidia-gb10"])
        self.assertEqual(sorted(voices["parakeet-ultra"]["platforms"]), ["amd-strix-halo", "nvidia-gb10"])
        for key, v in voices.items():
            self.assertIn(v["role"], voice_mod.ROLES, key)
            self.assertIn(v["kind"], voice_mod.CONTRACT, key)
            for f in ("title", "engine", "tagline", "platforms", "order"):
                self.assertIn(f, v, f"{key} lacks {f}")
            if v["kind"] == "nim":
                for f in ("image", "profile", "container", "port", "cache", "need_gib", "default_voice",
                          "start_timeout_s", "install"):
                    self.assertIn(f, v, f"{key} lacks {f}")
                self.assertTrue(v["image"].startswith("nvcr.io/nim/nvidia/"))
                self.assertTrue(v["container"].startswith("swapper-voice-"))
                self.assertTrue(v["cache"].startswith("{{HOME}}/"), "the NIM's cache lives in the box user's home")
                self.assertIn("docker", v["install"]["requires"])
            if v["kind"] == "hf-transducer":
                fetch.check_repo_id(v["repo_id"])
                self.assertRegex(v["revision"], r"^[0-9a-f]{40}$", "pinned to a commit")
                self.assertEqual(sorted(v["include"]), sorted(voice_mod.TRANSDUCER_FILES))
        for role, key in voice_mod.DEFAULTS.items():
            self.assertEqual((voices[key]["role"], voices[key]["kind"]), (role, "builtin"))
            self.assertEqual(sorted(voices[key]["platforms"]), ["amd-strix-halo", "nvidia-gb10"])

    def test_each_platform_gets_its_own_voices(self):
        gb10 = config.merge(site(), CATALOG, "nvidia-gb10")["voices"]
        halo = config.merge(site(), CATALOG, "amd-strix-halo")["voices"]
        self.assertIn("magpie", gb10)
        self.assertNotIn("magpie", halo, "the speech NIM is a DGX Spark (CUDA) container")
        self.assertIn("parakeet-v3", halo)
        self.assertNotIn("_comment", gb10)
        self.assertEqual(gb10["magpie"]["key"], "magpie")
        self.assertEqual(gb10["magpie"]["cache"], "/home/pat/.cache/nim/magpie-tts-multilingual")
        self.assertEqual(config.merge(site(), {"models": {}}, "nvidia-gb10")["voices"], {})


# ─────────────────────────────── a box with docker, faked ───────────────────────────────

class FakeDocker:
    """Just enough of the docker CLI for a speech NIM: inspect, image inspect, login, run, start, stop, rm, rmi, logs."""

    def __init__(self, good_key):
        self.good_key = good_key
        self.images: set[str] = set()
        self.containers: dict[str, dict] = {}
        self.calls: list[list[str]] = []
        self.logins: list[dict] = []
        self.crash = False
        self.broken: set[str] = set()      # containers docker can't start (a port already taken, say)
        self.exits: set[str] = set()       # containers that stop as soon as they start (Zeroshot before NVIDIA's OK)

    def __call__(self, cmd, timeout=60, env=None, input_text=None, cwd=None):
        self.calls.append(list(cmd))
        if cmd[:2] == ["docker", "inspect"]:
            c = self.containers.get(cmd[-1])
            return (0, f"{c['status']}|{c['restarts']}|{c['label']}") if c else (1, "Error: No such object")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return (0, "[]") if cmd[3] in self.images else (1, "Error: No such image")
        if cmd[:2] == ["docker", "login"]:
            conf = Path(env["DOCKER_CONFIG"])
            self.logins.append({"argv": list(cmd), "password": input_text, "config": conf, "existed": conf.is_dir()})
            return (0, "Login Succeeded") if input_text == self.good_key else (1, "unauthorized: authentication required")
        if cmd[:2] == ["docker", "run"]:
            name = cmd[cmd.index("--name") + 1]
            if name in self.broken:
                return 125, "docker: Error response from daemon: port is already allocated."
            label = next(a.split("=", 1)[1] for a in cmd if a.startswith("swapper.args="))
            status = "exited" if name in self.exits else "restarting" if self.crash else "running"
            self.containers[name] = {"status": status, "label": label, "restarts": 5 if self.crash else 0,
                                     "env": dict(env or {}), "argv": list(cmd), "image": cmd[-1]}
            return 0, "abc123"
        if cmd[:2] == ["docker", "start"]:
            if cmd[2] in self.broken:
                return 1, "Error response from daemon: port is already allocated"
            self.containers[cmd[2]]["status"] = "exited" if cmd[2] in self.exits else "running"
            return 0, cmd[2]
        if cmd[:2] == ["docker", "stop"]:
            if cmd[-1] in self.containers:
                self.containers[cmd[-1]]["status"] = "exited"
            return 0, cmd[-1]
        if cmd[:3] == ["docker", "rm", "-f"]:
            self.containers.pop(cmd[3], None)
            return 0, cmd[3]
        if cmd[:2] == ["docker", "rmi"]:
            using = [n for n, c in self.containers.items() if c.get("image") == cmd[2]]
            if using:      # as docker does: not while a container made from it is left, even a stopped one
                return 1, (f'Error response from daemon: conflict: unable to remove repository reference "{cmd[2]}" '
                           f"(must force) - container {using[0]} is using its referenced image")
            self.images.discard(cmd[2])
            return 0, f"Untagged: {cmd[2]}"
        if cmd[:2] == ["docker", "logs"]:
            return 0, "line one\nline two"
        return 127, f"unexpected command: {cmd}"


class HealthBase(http.server.BaseHTTPRequestHandler):
    """The NIM's readiness check: 503 while it loads, 200 once it's ready."""
    ready = False

    def do_GET(self):
        ok = self.path == "/v1/health/ready" and type(self).ready
        body = json.dumps({"object": "health.response", "status": "ready" if ok else "not ready"}).encode()
        self.send_response(200 if ok else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class WatchedLock:
    """Voice's lock (an RLock) for a race test: sets `waiting` when a thread has to wait because another holds it, so
    the test knows when to let the holder go on."""

    def __init__(self, waiting: threading.Event):
        self._lock = threading.RLock()
        self.waiting = waiting

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            self.waiting.set()
            self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()


class VoiceBase(TempDir):
    def make(self, available=60.0, key=KEY):
        # The speech NIMs belong to the Linux edition (DGX Spark): these tests run as it, the way VoiceWindowsTests runs
        # as the Windows edition, so they run on a Windows PC too.
        self.addCleanup(setattr, winplat, "IS_WINDOWS", winplat.IS_WINDOWS)
        winplat.IS_WINDOWS = False
        os.environ["SWAPPER_PLATFORM"] = "nvidia-gb10"
        self.addCleanup(os.environ.pop, "SWAPPER_PLATFORM", None)
        self.home = self.tmp / "home"
        self.home.mkdir(exist_ok=True)
        cfg = self.tmp / "models.json"
        cfg.write_text(json.dumps(site(openclaw={"user": "pat", "home": str(self.home)})))
        eng = Engine(cfg, self.tmp / "state", catalog_path=CATALOG_PATH, conf_dir=self.tmp)
        eng.status = lambda fresh=False: {"active": None, "loading": None}
        if key:
            eng.save_state(ngc_api_key=key)
        self.docker = FakeDocker(key)
        self.mem = {"total": 121.0, "available": available, "free": 10.0}
        for name, value in (("sh", self.docker), ("meminfo", lambda engine=None: dict(self.mem))):
            old = getattr(voice_mod, name)
            setattr(voice_mod, name, value)
            self.addCleanup(setattr, voice_mod, name, old)
        # Magpie's HTTP API: a stand-in on a free port
        self.Health = type("Health", (HealthBase,), {"ready": False})
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.Health)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.magpie = eng.cfg["voices"]["magpie"]
        self.magpie["port"] = srv.server_address[1]
        self.magpie["start_timeout_s"] = 5
        self.eng, self.v = eng, eng.voice
        return eng

    def installer(self) -> Installer:
        ins = Installer(self.eng)
        ins.check = lambda req: {"present": True, "detail": "26.1.0"}
        return ins

    def pulled(self):
        """Magpie as it is once installed: its image here and the install recorded."""
        self.docker.images.add(self.magpie["image"])
        self.v._update(installed={"magpie": time.time()})

    def zeroshot(self) -> dict:
        """A second speech NIM in Magpie's image, as NVIDIA ships Magpie TTS Zeroshot: its own profile, container,
        port (a stand-in of its own, like Magpie's) and model cache."""
        self.ZHealth = type("Health", (HealthBase,), {"ready": False})
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.ZHealth)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        z = {**self.magpie, "key": "magpie-zeroshot", "order": 3, "title": "NVIDIA Magpie TTS Zeroshot",
             "profile": "name=magpie-tts-zeroshot,batch_size=8", "container": ZEROSHOT, "port": srv.server_address[1],
             "cache": str(self.home / ".cache/nim/magpie-tts-zeroshot"),
             "default_voice": "Magpie-ZeroShot-Multilingual.Female"}
        self.eng.cfg["voices"]["magpie-zeroshot"] = z
        return z

    def both_installed(self) -> dict:
        """Magpie and Zeroshot installed: one image, two install marks."""
        z = self.zeroshot()
        self.pulled()
        self.v._update(installed={"magpie": time.time(), "magpie-zeroshot": time.time()})
        return z

    def fresh(self):
        self.v._cache = None
        self.v._health.clear()

    def running(self) -> set[str]:
        return {n for n, c in self.docker.containers.items() if c["status"] in ("running", "restarting")}

    def failed_install_then_remove(self, kept: str, failing: str) -> Job:
        """`kept` installed and chosen; then an install of `failing`, the other NIM in the same image, fails the way
        Zeroshot's first start does before NVIDIA has granted the account access: its container stops while starting.
        Then `kept` is removed. Returns the removal."""
        self.zeroshot()
        bad = self.eng.cfg["voices"][failing]
        self.docker.images.add(self.magpie["image"])
        self.v._update(installed={kept: time.time()})
        self.v.choose("speak", kept)
        self.docker.exits.add(bad["container"])
        job = wait(self.v.begin_install(self.installer(), failing))
        self.assertEqual(job.state, "failed")
        self.assertIn(f"{bad['container']} stopped while starting (exited)", job.error)
        self.assertEqual(self.docker.containers[bad["container"]]["status"], "exited",
                         "a failed install keeps its container, so trying again is quick")
        self.assertFalse(self.v.installed(bad))
        return wait(self.v.begin_remove(self.installer(), kept))

    def resume_racing(self, other):
        """Magpie is chosen and was paused by a switch that is done now: resume_after_switch starts it again, which
        docker takes a moment to do. `other` runs on another thread in that moment; returns what it returned."""
        self.v.choose("speak", "magpie")
        job = Job("x", None, ["memory"])
        self.assertTrue(self.v.pause_for_switch(job))
        go = threading.Event()      # `other` is done, or waits for the voice lock: the resume holds it
        self.v._lock = WatchedLock(go)
        resume = threading.Thread(target=self.v.resume_after_switch, args=(job,), daemon=True)
        starting = threading.Event()
        docker = voice_mod.sh

        def sh(cmd, **kw):
            if cmd[:2] == ["docker", "inspect"] and cmd[-1] == MAGPIE and threading.current_thread() is resume:
                starting.set()      # start_nim looks before it starts Magpie
                go.wait(10)
            return docker(cmd, **kw)
        voice_mod.sh = sh
        got: dict = {}

        def run():
            try:
                got["out"] = other()
            except Exception as ex:  # noqa: BLE001 — raised again on the test's own thread
                got["error"] = ex
            finally:
                go.set()
        racer = threading.Thread(target=run, daemon=True)
        resume.start()
        self.assertTrue(starting.wait(10), "the resume never started Magpie")
        racer.start()
        for t in (resume, racer):
            t.join(30)
            self.assertFalse(t.is_alive(), "stuck")
        voice_mod.sh = docker
        if "error" in got:
            raise got["error"]
        return got.get("out")


class VoiceTests(VoiceBase):
    def test_the_built_in_models_until_something_else_is_chosen(self):
        self.make()
        self.assertEqual(self.v.chosen(), {"speak": "kokoro", "hear": "parakeet-v2"})
        fv = self.v.for_vision()
        self.assertEqual((fv["speak"]["key"], fv["speak"]["kind"], fv["speak"]["ready"]), ("kokoro", "builtin", True))
        self.assertEqual((fv["hear"]["key"], fv["hear"]["kind"], fv["hear"]["ready"]), ("parakeet-v2", "builtin", True))
        self.assertEqual(self.docker.calls, [], "nothing asks docker while only built-in models are chosen")
        self.assertFalse(self.v.pause_for_switch(Job("x", None, ["memory"])))
        self.assertIsNone(self.v.resume_after_switch(None))
        # a choice that went away (an older catalog's key) falls back to the built-in one
        self.v._update(chosen={"speak": "gone", "hear": "kokoro"})
        self.assertEqual(self.v.chosen(), {"speak": "kokoro", "hear": "parakeet-v2"})

    def test_the_nim_answers_on_loopback_only_and_never_shows_the_key(self):
        self.make()
        args = self.v.nim_args(self.magpie)
        self.assertEqual(args[-1], "nvcr.io/nim/nvidia/magpie-tts-multilingual:1.11.0")
        joined = " ".join(args)
        self.assertIn(f"-p 127.0.0.1:{self.magpie['port']}:9000", joined)
        self.assertNotIn("50051:", joined, "the gRPC port isn't published")
        self.assertIn("NIM_TAGS_SELECTOR=name=magpie-tts-multilingual", args)
        self.assertIn(f"{self.home}/.cache/nim/magpie-tts-multilingual:/opt/nim/.cache", args)
        self.assertEqual(args[args.index("NGC_API_KEY") - 1], "-e", "the key comes from docker's environment")
        self.assertNotIn(KEY, joined)
        self.assertNotIn("--user", args, "it runs as its own user, as NVIDIA runs it")
        first = self.v.args_hash(self.magpie)
        self.eng.save_state(ngc_api_key=KEY2)
        self.assertNotEqual(first, self.v.args_hash(self.magpie), "a new key makes a new container")
        self.assertNotIn(KEY2, self.v.args_hash(self.magpie))

    def test_choosing_magpie_needs_it_installed_and_room_for_it(self):
        self.make(available=12.0)
        with self.assertRaisesRegex(voice_mod.VoiceError, "isn't installed"):
            self.v.choose("speak", "magpie")
        self.pulled()
        with self.assertRaisesRegex(voice_mod.VoiceError, "needs about 18 GiB free; 12 GiB are free"):
            self.v.choose("speak", "magpie")
        self.assertNotIn(MAGPIE, self.docker.containers)
        self.assertEqual(self.v.chosen()["speak"], "kokoro")
        with self.assertRaisesRegex(ValueError, "doesn't hear"):
            self.v.choose("hear", "magpie")
        with self.assertRaises(ValueError):
            self.v.choose("speak", "nope")
        with self.assertRaises(ValueError):
            self.v.choose("sing", "kokoro")

    def test_choosing_it_starts_it_and_vision_follows_once_it_is_ready(self):
        self.make()
        self.pulled()
        self.v.choose("speak", "magpie", by="pat on the page")
        c = self.docker.containers[MAGPIE]
        self.assertEqual(c["status"], "running")
        self.assertEqual(c["env"]["NGC_API_KEY"], KEY)
        self.assertEqual(c["label"], self.v.args_hash(self.magpie))
        self.assertTrue(Path(self.magpie["cache"]).is_dir())
        fv = self.v.for_vision()["speak"]
        self.assertEqual((fv["key"], fv["kind"], fv["state"], fv["ready"]), ("magpie", "riva-tts", "starting", False))
        self.Health.ready = True
        self.fresh()
        fv = self.v.for_vision()["speak"]
        self.assertEqual((fv["state"], fv["ready"], fv["default_voice"]), ("ready", True, "Magpie-Multilingual.EN-US.Aria"))
        self.assertEqual(fv["url"], f"http://127.0.0.1:{self.magpie['port']}")
        card = next(x for x in self.v.status()["engines"] if x["key"] == "magpie")
        self.assertEqual((card["chosen"], card["state"], card["container"]), (True, "ready", MAGPIE))
        self.assertNotIn("log", card, "the log is only for one that isn't ready")
        # back to Kokoro: the NIM stops and its memory goes back to the model
        self.v.choose("speak", "kokoro")
        self.assertEqual(self.docker.containers[MAGPIE]["status"], "exited")
        self.assertEqual(self.v.for_vision()["speak"]["kind"], "builtin")
        self.assertIn("stopped NVIDIA Magpie", "\n".join(self.eng.activity_tail()))

    def test_a_new_key_remakes_the_container_and_otherwise_it_is_only_started(self):
        self.make()
        self.pulled()
        self.v.choose("speak", "magpie")
        self.v.stop_nim(self.magpie)
        self.eng.save_state(ngc_api_key=KEY2)
        self.v.start_nim(self.magpie)
        self.assertEqual(sum(c[:3] == ["docker", "rm", "-f"] for c in self.docker.calls), 1)
        self.assertEqual(self.docker.containers[MAGPIE]["env"]["NGC_API_KEY"], KEY2)
        self.v.stop_nim(self.magpie)
        n = len(self.docker.calls)
        self.v.start_nim(self.magpie)
        self.assertIn(["docker", "start", MAGPIE], self.docker.calls[n:])
        self.assertFalse(any(c[:2] == ["docker", "run"] for c in self.docker.calls[n:]))

    def test_a_model_switch_pauses_it_and_it_starts_again_once_there_is_room(self):
        self.make()
        self.pulled()
        self.v.choose("speak", "magpie")
        job = Job("x", None, ["memory"])
        self.assertTrue(self.v.pause_for_switch(job))
        self.assertEqual(self.docker.containers[MAGPIE]["status"], "exited")
        self.assertIn("Paused NVIDIA Magpie TTS Multilingual", log_of(job))
        fv = self.v.for_vision()["speak"]
        self.assertEqual((fv["state"], fv["ready"]), ("paused", False), "Vision speaks with Kokoro meanwhile")
        self.mem["available"] = 15.0         # the new model left too little
        self.assertIn("stays paused", self.v.resume_after_switch(job))
        self.assertEqual(self.docker.containers[MAGPIE]["status"], "exited")
        card = next(x for x in self.v.status()["engines"] if x["key"] == "magpie")
        self.assertEqual(card["state"], "paused")
        self.assertEqual(card["log"], ["line one", "line two"])
        self.mem["available"] = 40.0
        self.assertIn("Started", self.v.resume_after_switch(job))
        self.assertEqual(self.docker.containers[MAGPIE]["status"], "running")
        self.assertIsNone(self.v.resume_after_switch(job), "nothing more to do once it runs again")

    def test_docker_never_revives_it_the_swapper_starts_it_after_the_model(self):
        eng = self.make()
        self.pulled()
        self.assertEqual(self.v.nim_args(self.magpie)[self.v.nim_args(self.magpie).index("--restart") + 1], "no")
        self.v.choose("speak", "magpie")
        self.docker.containers[MAGPIE]["status"] = "exited"           # the box rebooted
        eng.job = Job("tfflash", None, ["memory"])                     # … and the model is still loading
        self.assertIsNone(self.v.at_start())
        self.assertEqual(self.docker.containers[MAGPIE]["status"], "exited", "not beside a loading model")
        self.assertTrue(self.v._state().get("paused"), "the switch starts it when it's done")
        with self.assertRaisesRegex(voice_mod.VoiceError, "A model is loading"):
            self.v.choose("speak", "magpie")
        eng.job.state = "done"
        self.assertIn("Started", self.v.at_start())
        self.assertEqual(self.docker.containers[MAGPIE]["status"], "running")
        self.assertIsNone(self.v.at_start(), "already running")
        self.v.choose("speak", "kokoro")
        self.assertIsNone(self.v.at_start(), "not chosen: left off")
        self.assertEqual(self.docker.containers[MAGPIE]["status"], "exited")

    def test_a_switch_that_begins_as_the_swapper_starts_the_voice_still_pauses_it(self):
        eng = self.make()
        self.pulled()
        self.v.choose("speak", "magpie")
        self.docker.containers[MAGPIE]["status"] = "exited"           # the box rebooted
        go = threading.Event()      # the switch has paused the voice, or waits for the voice lock: at_start holds it
        self.v._lock = WatchedLock(go)
        checked = threading.Event()
        switching = self.v.switching

        def just_before_a_switch():
            busy = switching()
            if threading.current_thread() is boot:
                checked.set()       # at_start found no switch running...
                go.wait(10)         # ...and one begins now
            return busy
        self.v.switching = just_before_a_switch
        boot = threading.Thread(target=self.v.at_start, daemon=True)
        boot.start()
        self.assertTrue(checked.wait(10), "at_start never looked for a switch")
        job = eng.job = Job("tfflash", None, ["memory"])

        def pause():                # the switch's memory step, before its model loads
            try:
                self.v.pause_for_switch(job)
            finally:
                go.set()
        switch = threading.Thread(target=pause, daemon=True)
        switch.start()
        for t in (boot, switch):
            t.join(30)
            self.assertFalse(t.is_alive(), "stuck")
        self.assertEqual(self.docker.containers[MAGPIE]["status"], "exited", "not beside the loading model")
        self.assertTrue(self.v._state().get("paused"))
        job.state = "done"
        self.assertIn("Started", self.v.resume_after_switch(job), "the switch starts it when it's done")
        self.assertEqual(self.running(), {MAGPIE})

    def test_the_swap_pauses_the_voice_before_the_load_and_resumes_it_after(self):
        eng = self.make()
        calls = []

        class Voice:
            def pause_for_switch(self, job):
                calls.append("pause")

            def resume_after_switch(self, job):
                calls.append("resume")

        class Broken(Voice):
            def pause_for_switch(self, job):
                raise RuntimeError("docker is gone")

        target = next(iter(eng.models))
        eng.preflight = lambda key, job: None
        eng.running_containers = lambda: set()
        eng.active_units = lambda: set()
        eng.model_running = lambda key, containers, units: False
        eng.wait_memory = lambda key, job: calls.append("wait")
        eng.start_model = lambda key, job: calls.append("start")
        eng.verify = lambda key, job: None
        eng.openclaw_installed = lambda: False
        for voice, expected in ((Voice(), ["pause", "wait", "start", "resume"]), (Broken(), ["wait", "start", "resume"])):
            calls.clear()
            eng.voice = voice
            job = Job(target, None, ["prepare", "stop", "memory", "start", "verify", "openclaw"])
            eng._swap_lock.acquire()
            eng._run_swap(job)
            self.assertEqual(job.state, "done", job.error)
            self.assertEqual(calls, expected)
        self.assertIn("⚠ Voice: docker is gone", log_of(job), "a voice problem never fails the switch")

    def test_installing_magpie_signs_in_with_a_throwaway_login_and_switches_to_it(self):
        self.make()
        ins = self.installer()
        streamed = []

        def stream(job, argv, env=None, **k):
            streamed.append((argv, Path(env["DOCKER_CONFIG"]).is_dir()))
            self.docker.images.add(argv[-1])
            return 0
        ins._stream = stream
        self.Health.ready = True
        job = wait(self.v.begin_install(ins, "magpie"))
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual([s["state"] for s in job.steps], ["done"] * 4)
        login = self.docker.logins[0]
        self.assertEqual(login["argv"], ["docker", "login", "nvcr.io", "--username", "$oauthtoken", "--password-stdin"])
        self.assertEqual(login["password"], KEY, "the key goes in on stdin, never on the command line")
        self.assertTrue(login["existed"])
        self.assertFalse(login["config"].exists(), "the login is thrown away")
        self.assertEqual(streamed, [(["docker", "pull", self.magpie["image"]], True)])
        self.assertEqual(self.v.chosen()["speak"], "magpie")
        self.fresh()
        self.assertTrue(self.v.for_vision()["speak"]["ready"])

    def test_install_needs_a_key_that_nvidia_accepts(self):
        self.make(key=None)
        ins = self.installer()
        ins._stream = lambda *a, **k: 0
        with self.assertRaisesRegex(voice_mod.VoiceError, "NGC API key"):
            self.v.begin_install(ins, "magpie")
        self.eng.save_state(ngc_api_key="nvapi-" + "w" * 64)     # not one nvcr.io takes
        job = wait(self.v.begin_install(ins, "magpie"))
        self.assertEqual(job.state, "failed")
        self.assertIn("didn't accept the NGC API key", job.error)
        self.assertFalse(any(c[:2] == ["docker", "run"] for c in self.docker.calls))
        self.assertEqual(list((self.tmp / "state").glob("ngc-login-*")), [], "no login left behind")
        with self.assertRaisesRegex(ValueError, "built into Vision Server"):
            self.v.begin_install(ins, "kokoro")

    def test_a_container_that_keeps_failing_fails_the_install_and_is_stopped(self):
        self.make()
        ins = self.installer()
        self.docker.images.add(self.magpie["image"])
        self.docker.crash = True
        job = wait(self.v.begin_install(ins, "magpie"))
        self.assertEqual(job.state, "failed")
        self.assertIn("keeps failing (docker restarted it 5 times)", job.error)
        self.assertIn("line two", job.error, "its own last lines say why")
        self.assertIn(["docker", "stop", "-t", "30", MAGPIE], self.docker.calls)
        self.assertEqual(self.v.chosen()["speak"], "kokoro")

    def test_parakeet_v3_is_downloaded_for_vision_and_removed_again(self):
        eng = self.make()
        ins = self.installer()
        e = eng.cfg["voices"]["parakeet-v3"]

        def snapshot(job, m, step):
            self.assertEqual((step["repo"], step["revision"], step["include"]), (e["repo_id"], e["revision"], e["include"]))
            snap = self.v.transducer_folder(e)
            snap.mkdir(parents=True)
            for f in voice_mod.TRANSDUCER_FILES:
                (snap / f).write_bytes(b"x")
        ins._step_hf_snapshot = snapshot
        job = wait(self.v.begin_install(ins, "parakeet-v3"))
        self.assertEqual(job.state, "done", job.error)
        fv = self.v.for_vision()["hear"]
        self.assertEqual((fv["key"], fv["kind"], fv["ready"]), ("parakeet-v3", "sherpa-transducer", True))
        self.assertEqual(Path(fv["folder"]), eng.hf_hub() / f"models--{e['repo_id'].replace('/', '--')}"
                         / "snapshots" / e["revision"])
        repos, images = self.v.claimed()
        self.assertIn(e["repo_id"], repos)
        self.assertIn(self.magpie["image"], images)
        job = wait(self.v.begin_remove(ins, "parakeet-v3"))
        self.assertEqual(job.state, "done", job.error)
        self.assertFalse(fetch.hf_repo_dir(eng.hf_hub(), e["repo_id"]).exists())
        self.assertEqual(self.v.chosen()["hear"], "parakeet-v2")
        self.assertEqual(self.v.for_vision()["hear"]["kind"], "builtin")

    def test_removing_magpie_goes_back_to_kokoro_and_deletes_what_it_left(self):
        self.make()
        self.pulled()
        self.v.choose("speak", "magpie")
        cache = Path(self.magpie["cache"])
        (cache / "model.bin").write_bytes(b"m")
        job = wait(self.v.begin_remove(self.installer(), "magpie"))
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual(self.v.chosen()["speak"], "kokoro")
        self.assertNotIn(MAGPIE, self.docker.containers)
        self.assertNotIn(self.magpie["image"], self.docker.images)
        self.assertFalse(cache.exists())
        self.assertFalse(self.v.installed(self.magpie))
        with self.assertRaisesRegex(ValueError, "built into Vision Server"):
            self.v.begin_remove(self.installer(), "parakeet-v2")

    def test_one_speech_nim_runs_at_a_time_and_the_next_starts_once_the_last_has_stopped(self):
        self.make()
        z = self.both_installed()
        self.v.choose("speak", "magpie")
        self.mem["available"] = 4.0           # Magpie holds its ~18 GiB beside the model
        # while Magpie still loads, what it would give back is unknown: it counts for nothing
        with self.assertRaisesRegex(voice_mod.VoiceError, "needs about 18 GiB free; 4 GiB are free\\. Switch"):
            self.v.choose("speak", "magpie-zeroshot")
        self.assertEqual(self.docker.containers[MAGPIE]["status"], "running", "nothing stopped")
        self.Health.ready = True              # once it's ready, its share counts as Zeroshot's
        self.fresh()
        n = len(self.docker.calls)
        self.v.choose("speak", "magpie-zeroshot")
        calls = self.docker.calls[n:]
        stopped = calls.index(["docker", "stop", "-t", "30", MAGPIE])
        started = next(i for i, c in enumerate(calls) if c[:2] == ["docker", "run"])
        self.assertLess(stopped, started, "never two loading into the memory at once")
        self.assertEqual((self.docker.containers[MAGPIE]["status"], self.docker.containers[ZEROSHOT]["status"]),
                         ("exited", "running"))
        argv = self.docker.containers[ZEROSHOT]["argv"]
        self.assertIn("NIM_TAGS_SELECTOR=name=magpie-tts-zeroshot,batch_size=8", argv)
        self.assertIn(f"127.0.0.1:{z['port']}:9000", argv)
        self.assertIn(f"{z['cache']}:/opt/nim/.cache", argv)
        self.assertEqual(argv[-1], self.magpie["image"])
        self.assertIn("stopped NVIDIA Magpie TTS Multilingual (its memory goes to NVIDIA Magpie TTS Zeroshot)",
                      "\n".join(self.eng.activity_tail()))
        self.ZHealth.ready = True
        self.fresh()
        fv = self.v.for_vision()["speak"]
        self.assertEqual((fv["key"], fv["ready"], fv["url"], fv["default_voice"]),
                         ("magpie-zeroshot", True, f"http://127.0.0.1:{z['port']}", z["default_voice"]))
        # not even with what Zeroshot gives back: nothing is stopped
        self.mem["available"] = 1.0
        with self.assertRaisesRegex(voice_mod.VoiceError, "19 GiB are free, counting the ~18 GiB NVIDIA Magpie TTS "
                                                          "Zeroshot would give back"):
            self.v.choose("speak", "magpie")
        self.assertEqual(self.docker.containers[ZEROSHOT]["status"], "running")
        # a start that fails leaves the voice as it was
        self.mem["available"] = 4.0
        self.docker.broken.add(MAGPIE)
        with self.assertRaisesRegex(voice_mod.VoiceError, "Couldn't start NVIDIA Magpie TTS Multilingual"):
            self.v.choose("speak", "magpie")
        self.assertEqual(self.docker.containers[ZEROSHOT]["status"], "running")
        self.assertEqual(self.v.chosen()["speak"], "magpie-zeroshot")

    def test_a_switch_pauses_and_resumes_whichever_speech_nim_is_chosen(self):
        self.make()
        self.both_installed()
        self.v.choose("speak", "magpie-zeroshot")
        job = Job("x", None, ["memory"])
        self.assertTrue(self.v.pause_for_switch(job))
        self.assertIn("Paused NVIDIA Magpie TTS Zeroshot while the model loads", log_of(job))
        self.assertEqual(self.docker.containers[ZEROSHOT]["status"], "exited")
        self.assertIn("Started NVIDIA Magpie TTS Zeroshot again", self.v.resume_after_switch(job))
        self.assertEqual(self.docker.containers[ZEROSHOT]["status"], "running")
        self.assertNotIn(MAGPIE, self.docker.containers, "the one not chosen stays off")
        self.docker.containers[ZEROSHOT]["status"] = "exited"        # the box rebooted
        self.assertIn("Started NVIDIA Magpie TTS Zeroshot again", self.v.at_start())
        self.assertEqual(self.docker.containers[ZEROSHOT]["status"], "running")
        self.assertNotIn(MAGPIE, self.docker.containers)

    def test_choosing_zeroshot_while_a_switch_starts_magpie_again_leaves_only_zeroshot_running(self):
        # "Choose it once the switch is done", the page said; the click lands as the switch starts Magpie again
        self.make(available=30.0)            # room for one speech NIM beside the model, not two
        self.both_installed()
        self.resume_racing(lambda: self.v.choose("speak", "magpie-zeroshot"))
        self.assertEqual(self.running(), {ZEROSHOT}, "the choice stops Magpie, or Magpie isn't started after it")
        self.assertEqual(self.v.chosen()["speak"], "magpie-zeroshot")
        self.assertFalse(self.v._state().get("paused"))

    def test_choosing_kokoro_while_a_switch_starts_magpie_again_leaves_no_speech_nim_running(self):
        self.make(available=30.0)
        self.both_installed()
        self.resume_racing(lambda: self.v.choose("speak", "kokoro"))
        self.assertEqual(self.running(), set(), "Magpie gives its memory back to the model")
        self.assertEqual(self.v.chosen()["speak"], "kokoro")
        self.assertFalse(self.v._state().get("paused"))

    def test_an_install_counts_the_speech_nim_a_switch_is_starting_again(self):
        self.make(available=30.0)
        self.zeroshot()
        self.pulled()
        self.ZHealth.ready = True             # Zeroshot, once started, would be ready at once
        ins = self.installer()
        job = self.resume_racing(lambda: wait(self.v.begin_install(ins, "magpie-zeroshot")))
        # its start waits for the resume, then counts what Magpie takes as it loads (the free memory doesn't show it)
        self.assertEqual(job.state, "failed")
        self.assertIn("NVIDIA Magpie TTS Zeroshot needs about 18 GiB free to start and 12 GiB are free, counting the "
                      "~18 GiB NVIDIA Magpie TTS Multilingual takes as it loads. Switch to a smaller model", job.error)
        self.assertEqual(self.running(), {MAGPIE})
        self.assertNotIn(ZEROSHOT, self.docker.containers, "never two loading into the memory at once")
        self.assertEqual(self.v.chosen()["speak"], "magpie")

    def test_a_switch_leaves_the_chosen_nim_paused_while_an_install_of_the_other_loads(self):
        # a failed switch's rollback, or the boot's model load: an install's start step went ahead meanwhile
        self.make(available=30.0)
        z = self.zeroshot()
        self.pulled()
        self.v.choose("speak", "magpie")
        job = Job("x", None, ["memory"])
        self.assertTrue(self.v.pause_for_switch(job))
        self.v.start_nim(z)                   # the install's start: Zeroshot loads
        self.assertIn("NVIDIA Magpie TTS Multilingual stays paused: 12 GiB are free, counting the ~18 GiB NVIDIA "
                      "Magpie TTS Zeroshot takes as it loads, and it needs about 18.", self.v.resume_after_switch(job))
        self.assertEqual(self.running(), {ZEROSHOT})
        self.assertTrue(self.v._state().get("paused"))

    def test_the_second_nim_installs_from_the_image_already_here(self):
        self.make()
        z = self.zeroshot()
        self.pulled()
        self.v.choose("speak", "magpie")
        ins = self.installer()
        ins._stream = lambda *a, **k: self.fail("the image is already here: nothing to pull")
        self.mem["available"] = 10.0          # too little beside the model and Magpie: says how to make room
        job = wait(self.v.begin_install(ins, "magpie-zeroshot"))
        self.assertEqual(job.state, "failed")
        self.assertIn("or choose Kokoro v1.0 first (that stops NVIDIA Magpie TTS Multilingual), then install again",
                      job.error)
        self.mem["available"] = 40.0
        self.ZHealth.ready = True
        job = wait(self.v.begin_install(ins, "magpie-zeroshot"))
        self.assertEqual(job.state, "done", job.error)
        self.assertIn(f"{z['image']} is already here.", log_of(job))
        self.assertEqual(self.docker.logins, [], "no sign-in to nvcr.io either")
        self.assertEqual(self.v.chosen()["speak"], "magpie-zeroshot")
        self.assertEqual((self.docker.containers[MAGPIE]["status"], self.docker.containers[ZEROSHOT]["status"]),
                         ("exited", "running"))

    def test_removing_one_of_two_nims_that_share_an_image_leaves_it_to_the_other(self):
        self.make()
        z = self.both_installed()
        self.v.choose("speak", "magpie")
        caches = {k: Path(e["cache"]) for k, e in (("magpie", self.magpie), ("magpie-zeroshot", z))}
        for c in caches.values():
            c.mkdir(parents=True, exist_ok=True)
            (c / "model.bin").write_bytes(b"m")
        job = wait(self.v.begin_remove(self.installer(), "magpie"))
        self.assertEqual(job.state, "done", job.error)
        self.assertFalse(any(c[:2] == ["docker", "rmi"] for c in self.docker.calls))
        self.assertIn(z["image"], self.docker.images)
        self.assertIn(f"kept image {z['image']}: NVIDIA Magpie TTS Zeroshot still uses it", log_of(job))
        self.assertNotIn(MAGPIE, self.docker.containers)
        self.assertEqual((caches["magpie"].exists(), caches["magpie-zeroshot"].exists()), (False, True))
        self.assertEqual((self.v.installed(self.magpie), self.v.installed(z)), (False, True))
        # one that runs counts too, even without its install mark
        self.pulled()
        self.docker.containers[ZEROSHOT] = {"status": "running", "restarts": 0, "label": "", "image": z["image"]}
        job = wait(self.v.begin_remove(self.installer(), "magpie"))
        self.assertEqual(job.state, "done", job.error)
        self.assertIn(z["image"], self.docker.images)
        # the last one to go takes the image with it
        self.v._update(installed={"magpie-zeroshot": time.time()})
        job = wait(self.v.begin_remove(self.installer(), "magpie-zeroshot"))
        self.assertEqual(job.state, "done", job.error)
        self.assertIn(["docker", "rmi", z["image"]], self.docker.calls)
        self.assertNotIn(z["image"], self.docker.images)
        self.assertFalse(caches["magpie-zeroshot"].exists())

    def test_removing_magpie_takes_the_image_even_after_a_failed_install_of_zeroshot(self):
        self.make()
        job = self.failed_install_then_remove("magpie", "magpie-zeroshot")
        self.assertEqual(job.state, "done", job.error)
        self.assertNotIn(self.magpie["image"], self.docker.images)
        self.assertEqual(self.docker.containers, {}, "docker refuses the image while Zeroshot's container is left")
        self.assertIn(f"removed container {ZEROSHOT}, left by an install of NVIDIA Magpie TTS Zeroshot that didn't "
                      "finish", log_of(job))
        self.assertIn(f"removed image {self.magpie['image']}", log_of(job))
        self.assertNotIn("⚠", log_of(job))

    def test_removing_zeroshot_takes_the_image_even_after_a_failed_install_of_magpie(self):
        self.make()
        job = self.failed_install_then_remove("magpie-zeroshot", "magpie")
        self.assertEqual(job.state, "done", job.error)
        self.assertNotIn(self.magpie["image"], self.docker.images)
        self.assertEqual(self.docker.containers, {})
        self.assertIn(f"removed container {MAGPIE}, left by an install of NVIDIA Magpie TTS Multilingual that didn't "
                      "finish", log_of(job))
        self.assertNotIn("⚠", log_of(job))

    def test_the_ngc_key_comes_from_settings_then_the_config_then_the_environment(self):
        eng = self.make(key=None)
        old = os.environ.pop("NGC_API_KEY", None)
        self.addCleanup(lambda: os.environ.__setitem__("NGC_API_KEY", old) if old else os.environ.pop("NGC_API_KEY", None))
        self.assertEqual(eng.ngc_key_source(), (None, None))
        os.environ["NGC_API_KEY"] = "from-env"
        self.assertEqual(eng.ngc_key_source(), ("from-env", "environment"))
        eng.cfg["ngc_api_key"] = "from-config"
        self.assertEqual(eng.ngc_key_source(), ("from-config", "config"))
        eng.save_state(ngc_api_key=KEY)
        self.assertEqual(eng.ngc_key_source(), (KEY, "settings"))


class VoiceStorageTests(VoiceBase):
    def test_voice_downloads_are_not_leftovers(self):
        eng = self.make()
        e = eng.cfg["voices"]["parakeet-v3"]
        snap = self.v.transducer_folder(e)
        snap.mkdir(parents=True)
        (snap / "tokens.txt").write_text("x")
        eng.install_state = lambda key, fresh=False: {"installed": False, "detail": ""}
        eng.container_exists = lambda name: False
        st = storage.Storage(eng)
        image = {"ref": self.magpie["image"], "repository": self.magpie["image"].rsplit(":", 1)[0],
                 "tag": self.magpie["image"].rsplit(":", 1)[1], "id": "sha256:eee5", "size": 30_000, "unique": 30_000,
                 "containers": 0}
        st.docker_images = lambda: [dict(image)]
        st.container_images = lambda: {}
        st.docker_usage = lambda: {}
        old = storage.sh
        storage.sh = lambda cmd, **k: (0, "")
        self.addCleanup(setattr, storage, "sh", old)
        names = {x["name"] for x in st._scan()["other"]}
        self.assertNotIn(e["repo_id"], names)
        self.assertNotIn(self.magpie["image"], names)
        job = Job("x", None, ["scan", "remove", "refresh"])
        with self.assertRaisesRegex(storage.StorageError, "Voice tab"):
            st.delete_other("hf", e["repo_id"], job)
        with self.assertRaisesRegex(storage.StorageError, "Voice tab"):
            st.delete_other("image", self.magpie["image"], job)
        self.assertTrue(snap.is_dir())


class VoiceWindowsTests(TempDir):
    """The Windows edition: no speech NIMs (containers), and a recognizer as plain files in the Swapper's own download
    folder. The Hugging Face cache links its files, which Windows refuses without Developer Mode; Vision Server runs on
    the same PC as the same user, so the plain folder is all it needs."""

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, winplat, "IS_WINDOWS", winplat.IS_WINDOWS)
        winplat.IS_WINDOWS = True
        os.environ["SWAPPER_PLATFORM"] = "amd-strix-halo"
        self.addCleanup(os.environ.pop, "SWAPPER_PLATFORM", None)
        cfg = self.tmp / "models.json"
        cfg.write_text(json.dumps(site(public_host="127.0.0.1", runtime_dir=str(self.tmp / "runtime"),
                                       openclaw={"enabled": False, "user": "pat", "home": str(self.tmp / "home"),
                                                 "bin": "", "unit": ""})))
        self.eng = Engine(cfg, self.tmp / "state", catalog_path=CATALOG_PATH, conf_dir=self.tmp)
        self.eng.status = lambda fresh=False: {"active": None, "loading": None}
        self.v = self.eng.voice
        # Hugging Face, faked: the repo lists one file more than the four
        self.sizes = {"encoder.int8.onnx": 9, "decoder.int8.onnx": 5, "joiner.int8.onnx": 3, "tokens.txt": 2,
                      "README.md": 4}
        self.fetched: list[str] = []

        def download(url, dest, size=None, **k):
            self.fetched.append(url)
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(b"x" * size)
        listing = {p: {"size": n, "sha256": None} for p, n in self.sizes.items()}
        for name, fake in (("hf_listing", lambda repo, revision=None, token=None: listing), ("download", download)):
            self.addCleanup(setattr, fetch, name, getattr(fetch, name))
            setattr(fetch, name, fake)

    def test_a_recognizer_is_plain_files_in_a_folder_vision_server_can_read(self):
        eng, v = self.eng, self.v
        self.assertEqual({x["kind"] for x in eng.cfg["voices"].values()}, {"builtin", "hf-transducer"})
        e = eng.cfg["voices"]["parakeet-v3"]
        ins = Installer(eng)
        job = wait(v.begin_install(ins, "parakeet-v3"))
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual(sorted(u.rsplit("/", 1)[1] for u in self.fetched), sorted(voice_mod.TRANSDUCER_FILES))
        self.assertTrue(all(f"/{e['repo_id']}/resolve/{e['revision']}/" in u for u in self.fetched), self.fetched)
        hear = v.for_vision()["hear"]
        self.assertEqual((hear["key"], hear["kind"], hear["ready"]), ("parakeet-v3", "sherpa-transducer", True))
        folder = Path(hear["folder"])
        self.assertTrue(folder.is_absolute(), "Vision Server refuses a relative folder")
        self.assertEqual(folder, eng.runtime_dir / "models" / e["repo_id"])
        for f in voice_mod.TRANSDUCER_FILES:
            self.assertTrue((folder / f).is_file() and not (folder / f).is_symlink(), f)
            self.assertEqual((folder / f).stat().st_size, self.sizes[f], f)
        self.assertEqual(sorted(p.name for p in folder.iterdir() if p.suffix != ".ok"),
                         sorted(voice_mod.TRANSDUCER_FILES), "the four files, each beside its .ok marker")
        self.assertFalse(eng.hf_hub().exists(), "nothing in the Hugging Face cache")
        # a damaged file: Vision Server keeps its own recognizer until that one file is fetched again
        (folder / "encoder.int8.onnx").write_bytes(b"x")
        v._cache = None
        self.assertEqual((v.for_vision()["hear"]["state"], v.for_vision()["hear"]["ready"]), ("not_installed", False))
        self.fetched.clear()
        job = wait(v.begin_install(ins, "parakeet-v3"))
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual([u.rsplit("/", 1)[1] for u in self.fetched], ["encoder.int8.onnx"])
        self.assertTrue(v.for_vision()["hear"]["ready"])
        # removed: the folder, and its owner's once empty; the download folder itself stays
        job = wait(v.begin_remove(ins, "parakeet-v3"))
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual((folder.exists(), folder.parent.exists(), eng.models_dir.is_dir()), (False, False, True))
        self.assertEqual(v.chosen()["hear"], "parakeet-v2")
        self.assertEqual(v.for_vision()["hear"]["kind"], "builtin")


# ─────────────────────────────── the API (demo mode) ───────────────────────────────

class VoiceApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="swapper-voice-api-"))
        cls.port = free_port()
        env = {**os.environ, "SWAPPER_DEMO": "1", "SWAPPER_DEMO_HTTP": "1", "SWAPPER_BIND": "127.0.0.1",
               "SWAPPER_PORT": str(cls.port), "SWAPPER_CONF": str(cls.tmp / "conf"),
               "SWAPPER_STATE": str(cls.tmp / "state")}
        env.pop("NGC_API_KEY", None)
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "swapper" / "app.py")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = f"http://127.0.0.1:{cls.port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + "/api/session", timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def call(self, path, body=None, headers=None, cookie=None):
        h = {"X-Swapper": "1", "Content-Type": "application/json", **(headers or {})}
        if cookie:
            h["Cookie"] = cookie
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None,
                                     headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}"), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}"), e.headers

    def login(self) -> str:
        code, body, headers = self.call("/api/login", {"username": "admin", "password": "admin"})
        self.assertEqual(code, 200)
        return headers["Set-Cookie"].split(";", 1)[0]

    def finished_job(self, cookie) -> dict:
        for _ in range(200):
            job = self.call("/api/provisioning/job", cookie=cookie)[1]["job"]
            if job and job["state"] != "running":
                return job
            time.sleep(0.1)
        self.fail("the voice job didn't finish")

    def test_voice_end_to_end(self):
        cookie = self.login()
        code, v, _ = self.call("/api/voice", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertEqual([x["key"] for x in v["engines"]], ["kokoro", "magpie", "magpie-zeroshot", "parakeet-v2",
                                                            "parakeet-v3", "parakeet-ultra"])
        self.assertEqual(v["chosen"], {"speak": "kokoro", "hear": "parakeet-v2"})
        self.assertFalse(v["ngc_key"])
        self.assertEqual(self.call("/api/status", cookie=cookie)[1]["voice"]["speak"]["kind"], "builtin")

        # Magpie comes from NVIDIA's registry: a key first
        code, body, _ = self.call("/api/voice/install", {"key": "magpie"}, cookie=cookie)
        self.assertEqual(code, 409)
        self.assertIn("NGC API key", body["error"])
        self.assertEqual(self.call("/api/ngc/token", {"key": "not a key"}, cookie=cookie)[0], 400)
        code, body, _ = self.call("/api/ngc/token", {"key": KEY}, cookie=cookie)
        self.assertEqual((code, body["set"], body["source"]), (200, True, "settings"))
        self.assertEqual(self.call("/api/ngc/token", cookie=cookie)[1], {"set": True, "source": "settings"})

        # as on a Spark, the demo's chat model and picture model leave too little for Magpie: it starts once the
        # picture model stops
        code, body, _ = self.call("/api/voice/install", {"key": "magpie"}, cookie=cookie)
        self.assertEqual(code, 202, body)
        job = self.finished_job(cookie)
        self.assertEqual(job["state"], "failed")
        self.assertIn("GiB free to start", job["error"])
        self.assertEqual(self.call("/api/media/stop", {"section": "images"}, cookie=cookie)[0], 200)
        code, body, _ = self.call("/api/voice/install", {"key": "magpie"}, cookie=cookie)
        self.assertEqual(code, 202, body)
        job = self.finished_job(cookie)
        self.assertEqual((job["target"], job["state"]), ("voice-install:magpie", "done"))
        speak = self.call("/api/status", cookie=cookie)[1]["voice"]["speak"]
        self.assertEqual((speak["key"], speak["kind"], speak["ready"]), ("magpie", "riva-tts", True))
        self.assertTrue(speak["url"].startswith("http://127.0.0.1:"))

        # Vision Server's app connection reads the choice, but can't remove it or see the key
        code, made, _ = self.call("/api/tokens/create", {"label": "Vision Server"}, cookie=cookie)
        bearer = {"Authorization": f"Bearer {made['token']}"}
        self.assertEqual(self.call("/api/status", headers=bearer)[1]["voice"]["speak"]["key"], "magpie")
        self.assertEqual(self.call("/api/ngc/token", headers=bearer)[0], 403)
        self.assertEqual(self.call("/api/ngc/token", {"key": ""}, headers=bearer)[0], 403)
        self.assertEqual(self.call("/api/voice/remove", {"key": "magpie"}, headers=bearer)[0], 403)

        self.assertEqual(self.call("/api/voice", {"role": "hear", "key": "magpie"}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/voice", {"role": "speak", "key": "nope"}, cookie=cookie)[0], 400)
        code, v, _ = self.call("/api/voice", {"role": "speak", "key": "kokoro"}, cookie=cookie)
        self.assertEqual((code, v["chosen"]["speak"]), (200, "kokoro"))
        self.assertEqual(self.call("/api/voice/remove", {"key": "kokoro"}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/voice/remove", {"key": "magpie"}, cookie=cookie)[0], 202)
        self.assertEqual(self.finished_job(cookie)["state"], "done")
        code, v, _ = self.call("/api/voice", cookie=cookie)
        self.assertFalse(next(x for x in v["engines"] if x["key"] == "magpie")["installed"])

        code, body, _ = self.call("/api/ngc/token", {"key": ""}, cookie=cookie)
        self.assertEqual((code, body["set"]), (200, False))


if __name__ == "__main__":
    unittest.main()
