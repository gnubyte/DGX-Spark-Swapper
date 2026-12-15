"""Tests for the Images and Video tabs (2026.12.8): the picture and video models Spark Swapper installs and runs as
servers of their own, beside the chat model or instead of it (media.py), the stable-diffusion.cpp action that runs them
on a Strix Halo, and the /api/media routes.

They're hermetic: docker, systemd and the servers' HTTP APIs are stand-ins, and the only real process is the suite's
sleeper.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import contextlib
import http.client
import http.server
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import config  # noqa: E402
import engine as engine_mod  # noqa: E402
import fetch  # noqa: E402
import hardware  # noqa: E402
import installer as installer_mod  # noqa: E402
import media as media_mod  # noqa: E402
import procs  # noqa: E402
import storage  # noqa: E402
import tokens as tokens_mod  # noqa: E402
import winplat  # noqa: E402
from engine import Engine, Job  # noqa: E402
from installer import Installer  # noqa: E402
from test_swapper import TempDir, free_port, site  # noqa: E402

CATALOG = json.loads((ROOT / "swapper" / "catalog.json").read_text(encoding="utf-8"))
KEY = "vllm-local"                      # site()'s API key: the media servers take it too
OMNI = "vllm/vllm-omni:v0.34.0"
SPARK, HALO = [hardware.NVIDIA_GB10], [hardware.AMD_STRIX_HALO]
REV = "0123456789abcdef0123456789abcdef01234567"
SLEEPER = [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(120)"]
PNG = base64.b64decode(media_mod.demo_png("a red fox", 7, "64x64").split(",", 1)[1])
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))

OPEN = {"name": "Apache-2.0", "url": "https://www.apache.org/licenses/LICENSE-2.0", "commercial": True,
        "gated": False, "ack": False, "notice": None}
ACK = {"name": "MiniMax Community License", "url": "https://example.invalid/minimax", "commercial": False,
       "gated": False, "ack": True,
       "notice": "Not licensed in the EU, the UK, the Republic of Korea or the USA without a separate MiniMax license."}
GATED = {**OPEN, "name": "FLUX.3 Klein License", "gated": True}


def omni_run(repo: str) -> list[str]:
    return ["--gpus", "all", "--ipc", "host", "--restart", "no", "-p", "127.0.0.1:{{PORT}}:8000",
            "-v", "{{HOME}}/.cache/huggingface:/root/.cache/huggingface", "-e", "HF_HUB_OFFLINE=1",
            OMNI, "vllm", "serve", repo, "--omni", "--host", "0.0.0.0", "--port", "8000",
            "--served-model-name", "{{SERVED_ID}}", "--api-key", "{{API_KEY}}"]


def omni_install(repo: str) -> dict:
    return {"requires": ["docker"], "size_gb": 33, "time": "10–20 minutes",
            "steps": [{"do": "docker_pull", "image": OMNI}, {"do": "hf_snapshot", "repo": repo, "revision": REV}]}


def sd_install() -> dict:
    return {"requires": ["sdcpp"], "size_gb": 12, "time": "5–15 minutes", "steps": [{"do": "hf_files"}]}


# Entries shaped like the catalog's (SPEC §6.1): two DGX Spark containers, a Strix Halo sd-server model, and one listed
# for both platforms (the Windows edition must drop it: no Docker there).
FIX_IMAGES = {
    "_comment": "Test entries.",
    "zimage": {"order": 1, "platforms": SPARK, "family": "z-image", "title": "Z-Image Turbo", "version_label": "BF16",
               "engine": "vLLM-Omni v0.34.0", "tagline": "The fast one.", "kind": "docker",
               "tasks": ["text-to-image"], "served_id": "z-image-turbo", "mode": "beside", "need_gib": 30,
               "peak_gib": 27, "start_timeout_s": 5, "license": OPEN, "perf": {"seconds": 6.1},
               "defaults": {"size": "1024x1024", "steps": 8, "cfg_scale": 1.0}, "sizes": ["1024x1024", "1328x1328"],
               "experimental": False, "tested": False, "notes": [], "repo": "https://huggingface.co/Tongyi-MAI/Z-Image-Turbo",
               "image": OMNI, "docker_run": omni_run("Tongyi-MAI/Z-Image-Turbo"), "health": "/health",
               "install": omni_install("Tongyi-MAI/Z-Image-Turbo")},
    "h3-image": {"order": 2, "platforms": SPARK, "family": "minimax-h3", "title": "MiniMax H3 Image", "kind": "docker",
                 "tasks": ["text-to-image"], "served_id": "minimax-h3-image", "mode": "instead", "need_gib": 100,
                 "start_timeout_s": 5, "license": ACK, "defaults": {"size": "1024x1024", "steps": 30},
                 "image": OMNI, "docker_run": omni_run("MiniMaxAI/MiniMax-H3-Image"), "health": "/health",
                 "install": omni_install("MiniMaxAI/MiniMax-H3-Image")},
    "both": {"order": 3, "platforms": SPARK + HALO, "family": "flux", "title": "FLUX.3 Klein", "kind": "docker",
             "tasks": ["text-to-image"], "served_id": "flux3-klein", "mode": "beside", "need_gib": 20,
             "start_timeout_s": 5, "license": GATED, "defaults": {"size": "1024x1024", "steps": 4},
             "repo": "https://huggingface.co/black-forest-labs/FLUX.3-klein",
             "image": OMNI, "docker_run": omni_run("black-forest-labs/FLUX.3-klein"), "health": "/health",
             "install": omni_install("black-forest-labs/FLUX.3-klein")},
    "halo-zimage": {"order": 1, "platforms": HALO, "family": "z-image", "title": "Z-Image Turbo (Q8_0)",
                    "kind": "sdcpp", "tasks": ["text-to-image"], "served_id": "z-image-turbo", "mode": "beside",
                    "need_gib": 16, "peak_gib": 14, "gpu_gib": 14, "start_timeout_s": 5, "license": OPEN,
                    "defaults": {"size": "1024x1024", "steps": 8, "cfg_scale": 1.0}, "sizes": ["1024x1024"],
                    "files": [{"repo": "leejet/Z-Image-Turbo-GGUF", "revision": REV, "path": "z_image_turbo-Q8_0.gguf"},
                              {"repo": "unsloth/Qwen3-4B-GGUF", "revision": REV, "path": "Qwen3-4B-Q8_0.gguf"},
                              {"repo": "Comfy-Org/z_image_turbo", "revision": REV,
                               "path": "split_files/vae/ae.safetensors"}],
                    "args": ["--diffusion-model", "{{FILE:0}}", "--llm", "{{FILE:1}}", "--vae", "{{FILE:2}}",
                             "--cfg-scale", "1.0", "--diffusion-fa"],
                    "install": sd_install()},
}
FIX_VIDEOS = {
    "_comment": "Test entries.",
    "wan": {"order": 1, "platforms": SPARK, "family": "wan-2.2", "title": "Wan 2.2 TI2V-5B", "kind": "docker",
            "tasks": ["text-to-video", "image-to-video"], "served_id": "wan22-ti2v", "mode": "either", "need_gib": 40,
            "start_timeout_s": 5, "license": OPEN,
            "defaults": {"size": "832x480", "seconds": 5, "fps": 16, "steps": 30, "cfg_scale": 5.0},
            "sizes": ["832x480", "480x832"], "image": OMNI, "docker_run": omni_run("Wan-AI/Wan2.2-TI2V-5B-Diffusers"),
            "health": "/health", "install": omni_install("Wan-AI/Wan2.2-TI2V-5B-Diffusers")},
    "halo-ltx": {"order": 2, "platforms": HALO, "family": "ltx-2.5", "title": "LTX-2.5 (dev)", "kind": "sdcpp",
                 "tasks": ["text-to-video"], "served_id": "ltx25", "mode": "beside", "need_gib": 30, "gpu_gib": 28,
                 "start_timeout_s": 5, "license": OPEN,
                 "defaults": {"size": "768x512", "seconds": 4, "fps": 24, "steps": 30, "cfg_scale": 3.0},
                 "files": [{"repo": "vantagewithai/LTX-2.5-GGUF", "revision": REV, "path": "ltx-2.5-dev-Q8_0.gguf"},
                           {"repo": "Comfy-Org/ltx-2", "revision": REV, "path": "split_files/vae/ltx_vae.safetensors"}],
                 "args": ["--diffusion-model", "{{FILE:0}}", "--vae", "{{FILE:1}}", "--diffusion-fa"],
                 "install": sd_install()},
    "halo-h3": {"order": 3, "platforms": HALO, "family": "minimax-h3", "title": "MiniMax H3 (Q4_K_M)", "kind": "sdcpp",
                "tasks": ["text-to-video", "image-to-video"], "served_id": "minimax-h3", "mode": "instead",
                "need_gib": 90, "gpu_gib": 80, "start_timeout_s": 5, "license": ACK,
                "defaults": {"size": "832x480", "seconds": 5, "fps": 24, "steps": 30},
                "files": [{"repo": "unsloth/MiniMax-H3-GGUF", "revision": REV, "path": "minimax-h3-Q4_K_M.gguf"}],
                "args": ["--diffusion-model", "{{FILE:0}}"], "install": sd_install()},
}


def wait_job(job, lock=None, timeout: float = 30.0):
    """Wait for a job to end. Its `finished` is set last (a failed start is marked failed before the chat model is
    brought back), and the lock it holds is let go just after that."""
    end_at = time.time() + timeout
    while job.finished is None and time.time() < end_at:
        time.sleep(0.02)
    while lock is not None and lock.locked() and time.time() < end_at:
        time.sleep(0.02)
    return job


def wait_video(media, jid: str, timeout: float = 20.0) -> dict:
    end_at = time.time() + timeout
    while time.time() < end_at:
        job = media.video_job(jid)
        if job and job["state"] in ("done", "failed"):
            return job
        time.sleep(0.02)
    return media.video_job(jid)


def wait_for(cond, timeout: float = 15.0) -> bool:
    end_at = time.time() + timeout
    while time.time() < end_at:
        if cond():
            return True
        time.sleep(0.05)
    return False


def end(pid: int | None):
    """Clean up a test's sleeper, if it's still that sleeper (never a pid reused by something else)."""
    if pid and winplat.same_exe(winplat.process_image(pid), sys.executable):
        winplat.terminate(pid)


def log_of(job) -> str:
    return "\n".join(m for _, m in job.log)


def form_fields(body: bytes) -> dict[str, str]:
    return {k.decode(): v.decode() for k, v in re.findall(rb'name="([^"]+)"\r\n\r\n(.*?)\r\n--', body, re.S)}


# ─────────────────────────────── stand-ins ───────────────────────────────

class FakeBox:
    """docker and systemd, as media.py uses them: inspect, run, start, stop, rm, image inspect, rmi and logs; systemctl,
    systemd-run and journalctl. Every call is kept."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.containers: dict[str, dict] = {}    # name → {"status", "label", "key", "argv"}
        self.images: set[str] = set()
        self.units: dict[str, list[str]] = {}    # active systemd units → their systemd-run command
        self.crash = False                       # a container that exits as soon as it starts

    def __call__(self, cmd, timeout=60, env=None, input_text=None, cwd=None):
        cmd = [str(a) for a in cmd]
        self.calls.append(cmd)
        if cmd[:2] == ["docker", "inspect"]:
            c = self.containers.get(cmd[-1])
            return (0, f"{c['status']}|{c['label']}|{c['key']}") if c else (1, "Error: No such object")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return (0, "[]") if cmd[3] in self.images else (1, "Error: No such image")
        if cmd[:2] == ["docker", "run"]:
            name = cmd[cmd.index("--name") + 1]
            labels = dict(cmd[i + 1].split("=", 1) for i, a in enumerate(cmd) if a == "--label")
            self.containers[name] = {"status": "exited" if self.crash else "running",
                                     "label": labels.get("swapper.args", ""), "key": labels.get("swapper.media", ""),
                                     "argv": cmd}
            return 0, "4f2c9e"
        if cmd[:2] == ["docker", "start"]:
            self.containers[cmd[2]]["status"] = "exited" if self.crash else "running"
            return 0, cmd[2]
        if cmd[:2] == ["docker", "stop"]:
            if cmd[-1] in self.containers:
                self.containers[cmd[-1]]["status"] = "exited"
            return 0, cmd[-1]
        if cmd[:3] == ["docker", "rm", "-f"]:
            self.containers.pop(cmd[3], None)
            return 0, cmd[3]
        if cmd[:2] == ["docker", "rmi"]:
            self.images.discard(cmd[2])
            return 0, f"Untagged: {cmd[2]}"
        if cmd[:2] == ["docker", "logs"]:
            return 0, "omni line one\nomni line two"
        if cmd[:2] == ["docker", "ps"]:
            return 0, "\n".join(n for n, c in self.containers.items() if c["status"] == "running")
        if cmd[:2] == ["systemctl", "is-active"]:
            return (0, "active") if cmd[2] in self.units else (3, "inactive")
        if cmd[:2] == ["systemctl", "stop"]:
            self.units.pop(cmd[2], None)
            return 0, ""
        if cmd[:2] == ["systemctl", "reset-failed"]:
            return 0, ""
        if cmd[0] == "systemd-run":
            self.units[next(a.split("=", 1)[1] for a in cmd if a.startswith("--unit="))] = cmd
            return 0, ""
        if cmd[0] == "journalctl":
            return 0, "sd line one\nsd line two"
        return 127, f"unexpected command: {cmd}"


class Upstream:
    """vLLM-Omni's and sd-server's HTTP APIs, as much of them as the Swapper uses, on a free port of 127.0.0.1."""

    def __init__(self):
        self.health = 200
        self.models: list[str] = []                     # what /v1/models lists
        self.image_error: tuple[int, dict] | None = None
        self.states: list[dict] = []                    # what a video job's polls answer, in turn (the last stays)
        self.content = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 64
        self.requests: list[tuple[str, str, dict, bytes]] = []    # (method, path, headers, body)
        up = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj=None, raw=None, ctype="application/json"):
                body = raw if raw is not None else json.dumps(obj if obj is not None else {}).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _note(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                up.requests.append((method, self.path, dict(self.headers), body))
                if self.path == "/health" or self.headers.get("Authorization") == f"Bearer {KEY}":
                    return True
                self._send(401, {"error": {"message": "Unauthorized", "code": 401}})
                return False

            def do_GET(self):
                if not self._note("GET"):
                    return
                if self.path == "/health":
                    return self._send(up.health, {})
                if self.path == "/v1/models":
                    return self._send(200, {"object": "list", "data": [{"id": m, "object": "model"} for m in up.models]})
                if re.fullmatch(r"/v1/videos/[\w-]+/content", self.path):
                    return self._send(200, raw=up.content, ctype="video/mp4")
                if re.fullmatch(r"/(v1/videos|sdcpp/v1/jobs)/[\w-]+", self.path):
                    state = up.states.pop(0) if len(up.states) > 1 else (up.states or [{"status": "queued"}])[0]
                    return self._send(200, state)
                self._send(404, {"detail": "Not Found"})

            def do_POST(self):
                if not self._note("POST"):
                    return
                if self.path == "/v1/images/generations":
                    if up.image_error:
                        return self._send(*up.image_error)
                    return self._send(200, {"created": 1, "data": [{"b64_json": base64.b64encode(PNG).decode()}]})
                if self.path == "/v1/videos":
                    return self._send(200, {"id": "video_7f3a", "object": "video", "status": "queued"})
                if self.path == "/sdcpp/v1/vid_gen":
                    return self._send(202, {"id": "job_01HTX", "kind": "vid_gen", "status": "queued",
                                            "poll_url": "/sdcpp/v1/jobs/job_01HTX"})
                self._send(404, {"detail": "Not Found"})

            def do_DELETE(self):
                if self._note("DELETE"):
                    self._send(200, {"id": self.path.rsplit("/", 1)[-1], "deleted": True})

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    def posted(self, path: str) -> list[tuple[dict, bytes]]:
        return [(h, b) for m, p, h, b in self.requests if m == "POST" and p == path]


class StubVoice:
    """The Voice tab as the media code and a switch see it. It records what it's asked; with `loading`, it's a speech
    NIM that was just started and doesn't hold its 18 GiB yet."""

    def __init__(self, calls: list):
        self.calls = calls
        self.loading = False
        self.entries = {"magpie": {"key": "magpie", "kind": "nim", "need_gib": 18}}

    def pause_for_switch(self, job):
        self.calls.append("voice-pause")

    def resume_after_switch(self, job):
        self.calls.append("voice-resume")

    def at_start(self):
        self.calls.append("voice-at-start")

    def for_vision(self):
        return {"speak": None, "hear": None}

    def claimed(self):
        return {"csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"}, ["nvcr.io/nim/nvidia/magpie-tts-multilingual:1.11.0"]

    def _state(self):
        return {"installed": {"magpie": "2026-12-08T09:00:00+0000"}} if self.loading else {}

    def chosen(self):
        return {"speak": "magpie" if self.loading else "kokoro", "hear": "parakeet-v2"}

    def container(self, e):
        return ("running", 0) if self.loading else ("absent", 0)

    def nim_ready(self, e):
        return False


class Recorder:
    """A tab that records the switch's calls (or fails them, `broken`)."""

    def __init__(self, calls: list, name: str, broken: bool = False):
        self.calls, self.name, self.broken = calls, name, broken
        self.tab = media_mod.TAB[name]

    def pause_for_switch(self, job):
        if self.broken:
            raise RuntimeError("docker is gone")
        self.calls.append(f"{self.name}-pause")

    def resume_after_switch(self, job):
        self.calls.append(f"{self.name}-resume")

    def at_start(self):
        if self.broken:
            raise RuntimeError("docker is gone")
        self.calls.append(f"{self.name}-at-start")


class NoSleep:
    """engine's `time`, without its waits (the boot reconcile waits two minutes first)."""

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(_seconds):
        pass


class MediaBase(TempDir):
    """A real Engine for a platform and edition, with docker and systemd faked, the memory readings set by the test,
    the voice tab stubbed and both media servers pointed at an Upstream stand-in."""

    def patch(self, obj, name, value):
        old = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(setattr, obj, name, old)

    def make(self, platform: str = hardware.NVIDIA_GB10, windows: bool = False, available: float = 100.0,
             sections: bool = True, videos: dict | None = None, **extra) -> Engine:
        self.patch(winplat, "IS_WINDOWS", windows)
        old = os.environ.get("SWAPPER_PLATFORM")
        os.environ["SWAPPER_PLATFORM"] = platform
        self.addCleanup(lambda: os.environ.__setitem__("SWAPPER_PLATFORM", old) if old is not None
                        else os.environ.pop("SWAPPER_PLATFORM", None))
        self.box = FakeBox()
        self.mem = {"total": 121.0, "available": available, "free": 10.0}
        self.gpu: dict | None = None
        self.patch(media_mod, "sh", self.box)
        self.patch(engine_mod, "sh", self.box)
        self.patch(media_mod, "meminfo", lambda engine=None: dict(self.mem))
        self.patch(media_mod, "gpu_memory", lambda: dict(self.gpu) if self.gpu else None)
        self.patch(media_mod, "POLL_S", 0.02)
        self.home = self.tmp / "home"
        self.home.mkdir(exist_ok=True)
        catalog = {k: v for k, v in CATALOG.items() if k not in ("images", "videos")}
        if sections:
            catalog.update(images=FIX_IMAGES, videos=FIX_VIDEOS if videos is None else videos)
        (self.tmp / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
        cfg = self.tmp / "models.json"
        cfg.write_text(json.dumps(site(openclaw={"user": "pat", "home": str(self.home)}, **extra)))
        eng = Engine(cfg, self.tmp / "state", catalog_path=self.tmp / "catalog.json", conf_dir=self.tmp)
        self.serving = {"active": None, "loading": None}
        eng.status = lambda fresh=False: dict(self.serving)
        self.calls: list = []
        eng.voice = StubVoice(self.calls)
        self.up = Upstream()
        self.addCleanup(self.up.close)
        eng.images.port = eng.videos.port = self.up.port
        self.eng, self.img, self.vid = eng, eng.images, eng.videos
        return eng

    def fresh(self):
        for m in (self.img, self.vid):
            m._probe = m._health = None

    @staticmethod
    def mark(media, *keys):
        """As if `keys` were installed: a container's model counts once its install finished."""
        media._update(installed={**media._marks(), **{k: "2026-12-08T10:00:00+0000" for k in keys}})

    def place(self, e: dict):
        """An sd-server model's files, downloaded and verified."""
        for f in e["files"]:
            p = self.eng.local_file(f["repo"], f["path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"GGUF")
            p.with_name(p.name + ".ok").write_text(json.dumps({"size": 4}))

    def sd_build(self) -> Path:
        """stable-diffusion.cpp, as its Provisioning action leaves it."""
        exe = (self.eng.runtime_dir / "sd.cpp" / installer_mod.SDCPP_TAG
               / ("sd-server.exe" if winplat.IS_WINDOWS else "sd-server"))
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"\x7fELF")
        self.eng.save_state(sdcpp={"tag": installer_mod.SDCPP_TAG, "bin": str(exe), "backend": "vulkan"})
        return exe

    def chat(self, key: str | None = None) -> str:
        """A chat model serving, and the switch's helpers as stubs that record what they're asked."""
        eng = self.eng
        key = key or next(iter(eng.models))
        self.running = {key}
        self.serving.update(active=key)

        def stop_model(k, job):
            self.calls.append(("stop", k))
            self.running.discard(k)
            self.serving.update(active=None)

        def start_model(k, job):
            self.calls.append(("start", k))
            self.running.add(k)
            self.serving.update(active=k)
        eng.running_containers = lambda: set()
        eng.active_units = lambda: set()
        eng.model_running = lambda k, containers, units: k in self.running
        eng.stop_model = stop_model
        eng.start_model = start_model
        eng.wait_memory = lambda k, job: self.calls.append(("wait_memory", k))
        eng.wait_free = lambda need, job: self.calls.append(("wait_free", need))
        eng.preflight = lambda k, job: None
        eng.verify = lambda k, job: None
        eng.openclaw_installed = lambda: False
        return key

    def switch(self, target: str) -> Job:
        job = Job(target, None, ["prepare", "stop", "memory", "start", "verify", "openclaw"])
        self.eng._swap_lock.acquire()
        self.eng._run_swap(job)
        return job

    def card(self, media, key: str) -> dict:
        return next(c for c in media.status()["entries"] if c["key"] == key)


# ─────────────────────────────── the catalog ───────────────────────────────

class MediaCatalogTests(unittest.TestCase):
    TASKS = {"text-to-image", "image-edit", "text-to-video", "image-to-video", "text-to-music", "text-to-3d",
             "image-to-3d"}

    def test_the_catalogs_picture_and_video_entries_are_well_formed(self):
        # whatever the catalog has (nothing until the entries are added): SPEC §6 and §6.1
        for section in media_mod.SECTIONS:
            for key, e in ((k, v) for k, v in (CATALOG.get(section) or {}).items() if isinstance(v, dict)):
                where = f"{section}: {key}"
                for f in ("title", "platforms", "kind", "tasks", "mode", "need_gib", "served_id", "license",
                          "install", "defaults"):
                    self.assertIn(f, e, f"{where} lacks {f}")
                self.assertIn(e["kind"], media_mod.KINDS, where)
                self.assertIn(e["mode"], media_mod.MODES, where)
                self.assertTrue(e["tasks"] and set(e["tasks"]) <= self.TASKS, where)
                self.assertGreater(e["need_gib"], 0, where)
                for f in ("name", "url", "commercial", "gated", "ack", "notice"):
                    self.assertIn(f, e["license"], f"{where}: its license lacks {f}")
                for f in ("commercial", "gated", "ack"):
                    self.assertIsInstance(e["license"][f], bool, f"{where}: license {f}")
                if e.get("family") == "minimax-h3":
                    self.assertTrue(e["license"]["ack"], f"{where}: MiniMax H3's license is accepted before installing")
                for size in list(e.get("sizes") or []) + ([e["defaults"]["size"]] if e["defaults"].get("size") else []):
                    media_mod._size(size)
                steps = e["install"].get("steps") or []
                if e["kind"] == "docker":
                    self.assertEqual(e["platforms"], SPARK, f"{where}: vLLM-Omni runs on a DGX Spark")
                    run = e["docker_run"]
                    published = [v for f, v in zip(run, run[1:]) if f in ("-p", "--publish")]
                    self.assertTrue(published and all(p.startswith("127.0.0.1:{{PORT}}:") for p in published),
                                    f"{where} publishes on 127.0.0.1:{{{{PORT}}}} only")
                    self.assertTrue("{{SERVED_ID}}" in " ".join(run) or e["served_id"] in " ".join(run), where)
                    self.assertIn("docker", e["install"]["requires"], where)
                    builds = {(CATALOG["builds"].get(s.get("build")) or {}).get("image") for s in steps
                              if s.get("do") == "docker_build"}
                    self.assertIn(e["image"], [s.get("image") for s in steps if s.get("do") == "docker_pull"]
                                  + sorted(b for b in builds if b), where)
                    self.assertLessEqual({s.get("do") for s in steps}, {"docker_pull", "docker_build", "hf_snapshot"}, where)
                    if section == "music":
                        self.assertIn(e.get("api"), media_mod.MUSIC_APIS, where)
                        self.assertIsInstance(e.get("vocals"), bool, where)
                        self.assertGreater(e.get("max_seconds") or 0, 0, where)
                    for s in steps:
                        if s.get("do") == "hf_snapshot":
                            fetch.check_repo_id(s["repo"])
                    media_mod.Media(types.SimpleNamespace(cfg={section: {key: e}}), section).docker_args(e)
                else:
                    self.assertTrue(key.startswith("halo-"), f"{where}: Strix Halo entries are called halo-…")
                    self.assertEqual(e["platforms"], HALO, where)
                    self.assertIn("sdcpp", e["install"]["requires"], where)
                    self.assertEqual([s.get("do") for s in steps], ["hf_files"], where)
                    self.assertTrue(e["files"], where)
                    for f in e["files"]:
                        fetch.check_repo_id(f["repo"])
                        self.assertTrue(f["path"], where)
                    used = {int(n) for a in e.get("args") or [] for n in re.findall(r"\{\{FILE:(\d+)\}\}", str(a))}
                    self.assertTrue(used and max(used) < len(e["files"]), f"{where}: its args name files it lists")

    def test_each_platform_gets_its_own_entries(self):
        cat = {**CATALOG, "images": FIX_IMAGES, "videos": FIX_VIDEOS}
        gb10 = config.merge(site(), cat, hardware.NVIDIA_GB10)
        halo = config.merge(site(), cat, hardware.AMD_STRIX_HALO)
        self.assertEqual(set(gb10["images"]), {"zimage", "h3-image", "both"})
        self.assertEqual(set(halo["images"]), {"halo-zimage", "both"})
        self.assertEqual(set(gb10["videos"]), {"wan"})
        self.assertEqual(set(halo["videos"]), {"halo-ltx", "halo-h3"})
        z = gb10["images"]["zimage"]
        self.assertEqual(z["key"], "zimage")
        run = " ".join(z["docker_run"])
        self.assertIn("-p 127.0.0.1:{{PORT}}:8000", run, "the port and the served id are filled when it starts")
        self.assertIn("--served-model-name {{SERVED_ID}}", run)
        self.assertIn(f"--api-key {KEY}", run, "the site's own values are filled in now")
        self.assertIn("-v /home/pat/.cache/huggingface:/root/.cache/huggingface", run)
        self.assertEqual(halo["images"]["halo-zimage"]["args"][:2], ["--diffusion-model", "{{FILE:0}}"])
        empty = config.merge(site(), {"models": {}}, hardware.NVIDIA_GB10)
        self.assertEqual((empty["images"], empty["videos"]), ({}, {}))

    def test_frames_round_up_the_way_each_family_makes_them(self):
        frames = media_mod._frames
        self.assertEqual([frames(n / 16, 16, "wan-2.2") for n in (32, 33, 34)], [33, 33, 37], "Wan: 4n+1")
        self.assertEqual(frames(5, 16, "wan-2.2"), 81)
        self.assertEqual(frames(5, 24, "ltx-2.5"), 121, "LTX: 8n+1")
        self.assertEqual(frames(5, 24, "minimax-h3"), 124, "MiniMax H3: 17n+5")
        self.assertEqual(frames(0.1, 24, "minimax-h3"), 5, "at least 5")
        self.assertEqual(frames(0.01, 16, "hunyuanvideo-1.5"), 1)

    def test_a_cards_request_fields_go_as_form_text(self):
        # objects, lists and true/false as JSON (str() would send {'task': 't2va'} and True); nothing for a None
        fields = media_mod._request_fields
        guides = [{"frame_index": 0, "image": {"upload_index": 0}}]
        request = {"aspect_ratio": "16:9", "flow_shift": 12, "generate_sound": False, "timeline_guides": guides,
                   "lora": None, "extra_params": {"task": "t2va", "duration": 8.0, "audio_flow_shift": 3.0}}
        out = fields(request, 107, 24, False)
        self.assertEqual(out, {"aspect_ratio": "16:9", "flow_shift": 12, "generate_sound": "false",
                               "timeline_guides": json.dumps(guides),
                               "extra_params": json.dumps({"task": "t2va", "duration": 4.458, "audio_flow_shift": 3.0})})
        self.assertEqual(request["extra_params"], {"task": "t2va", "duration": 8.0, "audio_flow_shift": 3.0})
        self.assertEqual(json.loads(fields(request, 192, 24, True)["extra_params"]),
                         {"duration": 8.0, "audio_flow_shift": 3.0}, "from a picture: not text-to-video")
        self.assertEqual(fields({"extra_params": {"task": "t2va"}}, 192, 24, True), {}, "nothing left to say")
        self.assertEqual(fields({"extra_params": {"task": "ref2va"}}, 192, 24, True),
                         {"extra_params": json.dumps({"task": "ref2va"})}, "only text-to-video is taken out")
        for nothing in (None, {}, "16:9", ["aspect_ratio"]):
            self.assertEqual(fields(nothing, 192, 24, False), {})

    def test_the_demo_picture_is_a_real_png_in_the_asked_shape(self):
        url = media_mod.demo_png("a lighthouse", 3, "1664x928")
        self.assertTrue(url.startswith("data:image/png;base64,"))
        png = base64.b64decode(url.split(",", 1)[1])
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", png[16:24]), (128, 71), "at most 128 pixels a side, the same shape")
        self.assertEqual(url, media_mod.demo_png("a lighthouse", 3, "1664x928"))
        self.assertNotEqual(url, media_mod.demo_png("a lighthouse", 4, "1664x928"))
        with self.assertRaises(ValueError):
            media_mod.demo_png("x", 1, "1024")

    def test_each_tab_has_its_own_port_and_server_name(self):
        self.assertEqual(media_mod.PORTS, {"images": 8898, "videos": 8899, "music": 8897, "threed": 8896})
        eng = types.SimpleNamespace(cfg={})
        self.assertEqual([(m.port, m.unit, m.api_url()) for m in (media_mod.Media(eng, s) for s in media_mod.SECTIONS)],
                         [(8898, "swapper-media-images", "http://127.0.0.1:8898/v1"),
                          (8899, "swapper-media-videos", "http://127.0.0.1:8899/v1"),
                          (8897, "swapper-media-music", "http://127.0.0.1:8897/v1"),
                          (8896, "swapper-media-threed", "http://127.0.0.1:8896/v1")])
        with self.assertRaises(ValueError):
            media_mod.Media(eng, "audio")


# ─────────────────────────────── servers beside the chat model (DGX Spark) ───────────────────────────────

class MediaServerTests(MediaBase):
    def test_nothing_asks_docker_while_nothing_was_started(self):
        eng = self.make()
        job = Job("x", None, ["memory"])
        for media in (self.img, self.vid):
            st = media.status()
            self.assertIsNone(st["running"])
            self.assertEqual({c["state"] for c in st["entries"]}, {"not_installed"})
            self.assertIsNone(media.for_vision())
            self.assertFalse(media.pause_for_switch(job))
            self.assertIsNone(media.resume_after_switch(job))
            self.assertIsNone(media.at_start())
            self.assertEqual(media.memory_parts(), [])
            self.assertFalse(media.instead_alive())
        eng._media("pause_for_switch", job)
        eng._media("resume_after_switch", job)
        eng._reconcile_media()
        media_mod.overview(eng)
        self.mark(self.img, "zimage")             # installed, never started: still nothing to ask
        self.assertEqual(self.card(self.img, "zimage")["state"], "stopped")
        self.assertFalse(self.img.pause_for_switch(job))
        self.assertEqual(self.box.calls, [])
        self.assertEqual(self.up.requests, [])
        self.assertEqual(log_of(job), "")

    def test_without_catalog_entries_the_tabs_are_empty(self):
        eng = self.make(sections=False)
        ov = media_mod.overview(eng)
        self.assertEqual((ov["images"]["entries"], ov["videos"]["entries"]), ([], []))
        self.assertEqual(ov["memory"], {"available_gib": 100.0, "total_gib": 121.0})
        with self.assertRaises(ValueError):
            self.img.start("zimage")
        self.assertEqual(self.box.calls, [])

    def test_the_container_answers_on_loopback_only(self):
        self.make()
        e = self.img.entry("zimage")
        args = self.img.docker_args(e)
        privacy = [a for k, v in engine_mod.PRIVACY_ENV.items() for a in ("-e", f"{k}={v}")]
        self.assertEqual(args[:len(privacy)], privacy, "the engines' phone-home is off")
        joined = " ".join(args)
        self.assertIn(f"-p 127.0.0.1:{self.img.port}:8000", joined)
        self.assertIn("--served-model-name z-image-turbo", joined)
        self.assertIn(f"--api-key {KEY}", joined)
        self.assertNotIn("{{", joined)
        self.assertEqual(args[args.index("--restart") + 1], "no", "docker never revives it: the Swapper starts it")
        bare = {**e, "docker_run": ["-p", "127.0.0.1:{{PORT}}:8000", OMNI]}
        self.assertEqual(self.img.docker_args(bare)[len(privacy):len(privacy) + 2], ["--restart", "no"])
        for run in (["-p", "8000:8000"], ["-p", "0.0.0.0:{{PORT}}:8000"], ["--publish={{PORT}}:8000"],
                    ["--publish", "[::]:{{PORT}}:8000"], ["-P"], ["--publish-all"], ["--network", "host"],
                    ["--net=host"]):
            with self.assertRaises(media_mod.MediaError, msg=run):
                self.img.docker_args({**e, "docker_run": [*run, OMNI]})
        self.assertNotEqual(self.img.args_hash(e), self.img.args_hash({**e, "docker_run": [*e["docker_run"], "--x"]}))
        self.assertNotEqual(self.img.args_hash(e), self.img.args_hash({**e, "key": "other"}))

    def test_a_container_is_made_once_and_otherwise_only_started(self):
        eng = self.make()
        self.mark(self.img, "zimage", "both")
        st = self.img.start("zimage", by="pat on the page")
        self.assertEqual(st["running"], "zimage")
        c = self.box.containers["swapper-media-images"]
        self.assertEqual((c["status"], c["key"], c["label"]),
                         ("running", "zimage", self.img.args_hash(self.img.entry("zimage"))))
        self.assertEqual(c["argv"][:5], ["docker", "run", "-d", "--name", "swapper-media-images"])
        self.assertEqual(self.img._state()["on"], "zimage")
        self.img.stop(by="pat on the page")
        self.assertEqual(c["status"], "exited", "stopped, and kept: starting it again is quick")
        self.assertIsNone(self.img._state()["on"])
        n = len(self.box.calls)
        self.img.start("zimage")
        self.assertIn(["docker", "start", "swapper-media-images"], self.box.calls[n:])
        self.assertFalse(any(x[:2] == ["docker", "run"] for x in self.box.calls[n:]))
        # another model of the same tab: the one running stops first, and the container is made anew for it
        self.img.start("both")
        self.assertEqual(self.box.containers["swapper-media-images"]["key"], "both")
        said = [" ".join(x[:3]) for x in self.box.calls[n:]]
        self.assertLess(said.index("docker stop -t"), said.index("docker rm -f"))
        self.assertEqual([(h["what"], h["key"]) for h in self.img._state()["history"]],
                         [("start", "zimage"), ("stop", "zimage"), ("start", "zimage"), ("start", "both")])
        self.assertIn("Images: started Z-Image Turbo (pat on the page)", "\n".join(eng.activity_tail()))

    def test_it_is_ready_once_it_answers_with_its_model(self):
        self.make()
        self.mark(self.img, "zimage")
        self.up.health = 503
        self.img.start("zimage")
        fv = self.img.for_vision()
        self.assertEqual((fv["key"], fv["state"], fv["ready"]), ("zimage", "starting", False))
        card = self.card(self.img, "zimage")
        self.assertEqual((card["state"], card["log"]), ("starting", ["omni line one", "omni line two"]))
        self.up.health = 200                    # up, but its model isn't loaded yet
        self.fresh()
        self.assertFalse(self.img.ready())
        self.up.models = ["z-image-turbo"]
        self.fresh()
        fv = self.img.for_vision()
        self.assertEqual((fv["state"], fv["ready"], fv["kind"], fv["model"], fv["api_key"]),
                         ("running", True, "openai-images", "z-image-turbo", True))
        self.assertEqual(fv["url"], f"http://127.0.0.1:{self.up.port}/v1")
        self.assertEqual(fv["defaults"], {"size": "1024x1024", "steps": 8, "cfg_scale": 1.0})
        card = self.card(self.img, "zimage")
        self.assertEqual((card["state"], card["running"], card["room"]), ("running", True, True))
        self.assertNotIn("log", card, "the log is only for one that isn't ready")
        self.assertEqual({h.get("Authorization") for m, p, h, b in self.up.requests if p == "/v1/models"},
                         {f"Bearer {KEY}"}, "it takes the Swapper's API key")
        self.box.containers["swapper-media-images"]["status"] = "exited"      # it stopped by itself
        self.fresh()
        card = self.card(self.img, "zimage")
        self.assertEqual((card["state"], card["log"]), ("failed", ["omni line one", "omni line two"]))
        self.assertEqual(self.img.for_vision()["ready"], False)

    def test_it_starts_only_with_room_and_while_nothing_loads(self):
        eng = self.make(available=20.0)
        model = self.chat()
        self.mark(self.img, "zimage", "h3-image")
        self.mark(self.vid, "wan")
        with self.assertRaises(media_mod.MediaError) as cm:
            self.img.start("zimage")
        self.assertEqual((cm.exception.reason, cm.exception.instead), ("no_room", False))
        self.assertIn("Z-Image Turbo needs about 30 GiB free to start (and 4 to spare); 20 GiB are free next to "
                      f"{eng.models[model]['title']}.", str(cm.exception))
        self.assertIn("Switch to a smaller model on the Models tab first.", str(cm.exception))
        with self.assertRaises(media_mod.MediaError) as cm:
            self.vid.start("wan")
        self.assertEqual((cm.exception.reason, cm.exception.instead), ("no_room", True), "it may run instead")
        self.assertIn("Or run it instead of the chat model.", str(cm.exception))
        with self.assertRaises(media_mod.MediaError) as cm:
            self.img.start("h3-image")
        self.assertEqual((cm.exception.reason, cm.exception.instead), ("no_room", True))
        self.assertIn("runs instead of it, not beside it", str(cm.exception))
        self.assertEqual(self.box.containers, {}, "nothing was started")
        self.assertFalse(self.card(self.img, "zimage")["room"])
        self.mem["available"] = 60.0
        eng.job = Job("tfflash", None, ["memory"])        # a model is loading: the memory it leaves decides
        with self.assertRaisesRegex(media_mod.MediaError, "A model is loading") as cm:
            self.img.start("zimage")
        self.assertEqual(cm.exception.reason, "busy")
        eng.job.state = "done"
        self.assertTrue(self.card(self.img, "zimage")["room"])
        self.assertEqual(self.img.start("zimage")["running"], "zimage")
        with self.assertRaises(media_mod.MediaError) as cm:
            self.img.start("both")
        self.assertEqual(cm.exception.reason, "not_installed")
        with self.assertRaises(ValueError):
            self.img.start("nope")
        with self.assertRaises(ValueError):
            self.vid.start("zimage")

    def test_a_server_still_loading_counts_as_taken(self):
        self.make(available=80.0)
        self.mark(self.img, "zimage")
        self.mark(self.vid, "wan")
        self.eng.voice.loading = True               # a speech NIM was just started: 18 GiB it doesn't hold yet
        self.assertEqual(self.img.budget()["reserve"], 18.0)
        self.img.start("zimage")                    # 80 - 18 = 62 free: room for 30 + 4
        self.assertEqual(self.vid.budget()["reserve"], 48.0, "the picture model loads too")
        with self.assertRaises(media_mod.MediaError) as cm:
            self.vid.start("wan")                   # 80 - 48 = 32: not for 40 + 4
        self.assertIn("32 GiB are free", str(cm.exception))
        self.assertEqual(self.vid.status()["reserve_gib"], 48.0)
        self.up.models = ["z-image-turbo"]          # loaded: the memory reading shows what it takes now
        self.fresh()
        self.assertEqual(self.vid.budget()["reserve"], 18.0)
        self.eng.voice.loading = False
        self.assertEqual(self.vid.start("wan")["running"], "wan")

    def test_replacing_a_ready_server_gives_its_memory_back(self):
        self.make()
        self.mark(self.img, "zimage", "both")
        self.img.start("zimage")
        self.mem["available"] = 10.0                # it holds its 30 GiB
        with self.assertRaisesRegex(media_mod.MediaError, "needs about 20 GiB free"):
            self.img.start("both")                  # still loading: it doesn't hold all of it yet
        self.up.models = ["z-image-turbo"]
        self.fresh()
        self.img.start("both")                      # 10 free, and 30 back once it stops
        self.assertEqual(self.box.containers["swapper-media-images"]["key"], "both")

    def test_what_runs_shows_in_the_memory_view(self):
        eng = self.make()
        self.mark(self.img, "zimage", "both")
        self.img.start("zimage")
        # what it holds while it works (peak_gib 27), not the 30 GiB it needs free to start, which keeps some to spare
        self.assertEqual(self.img.memory_parts(), [{"kind": "image", "key": "zimage", "label": "Z-Image Turbo",
                                                    "gib": 27.0, "estimate": True}])
        self.assertEqual(self.vid.memory_parts(), [])
        ov = media_mod.overview(eng)
        self.assertEqual(set(ov), {"images", "videos", "music", "threed", "memory"})
        self.assertEqual((ov["images"]["running"], ov["images"]["section"], ov["videos"]["running"]),
                         ("zimage", "images", None))
        self.assertNotIn("gpu_total_gib", ov["memory"], "a DGX Spark has one memory")
        self.img.start("both")                      # no peak_gib in its entry: what it needs to start stands in
        self.assertEqual([(p["key"], p["gib"]) for p in self.img.memory_parts()], [("both", 20.0)])
        self.img.stop()
        self.fresh()
        self.assertEqual(self.img.memory_parts(), [])


# ─────────────────────────────── around a model switch, and at boot ───────────────────────────────

class MediaSwitchTests(MediaBase):
    def test_a_switch_pauses_media_before_voice_and_starts_them_again_after(self):
        eng = self.make()
        source = self.chat()
        target = list(eng.models)[1]
        eng.images, eng.videos = Recorder(self.calls, "images"), Recorder(self.calls, "videos")
        job = self.switch(target)
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual(self.calls, [("stop", source), "images-pause", "videos-pause", "voice-pause",
                                      ("wait_memory", target), ("start", target),
                                      "voice-resume", "images-resume", "videos-resume"])

    def test_a_broken_media_hook_never_fails_a_switch(self):
        eng = self.make()
        self.chat()
        eng.images = Recorder(self.calls, "images", broken=True)
        eng.videos = Recorder(self.calls, "videos")
        job = self.switch(list(eng.models)[1])
        self.assertEqual(job.state, "done", job.error)
        self.assertIn("⚠ Images: docker is gone", log_of(job))
        self.assertIn("videos-pause", self.calls, "the other tab is paused all the same")

    def test_with_nothing_installed_a_switch_is_what_it_was(self):
        eng = self.make()
        self.chat()
        job = self.switch(list(eng.models)[1])
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual([c for c in self.calls if isinstance(c, str)], ["voice-pause", "voice-resume"])
        self.assertEqual(self.box.calls, [], "nothing asks docker or systemd about a picture or video model")

    def test_a_paused_server_starts_again_once_there_is_room(self):
        self.make()
        self.mark(self.img, "zimage")
        self.img.start("zimage")
        job = Job("x", None, ["memory"])
        self.assertTrue(self.img.pause_for_switch(job))
        self.assertEqual(self.box.containers["swapper-media-images"]["status"], "exited")
        self.assertIn("Paused Z-Image Turbo while the model loads", log_of(job))
        st = self.img._state()
        self.assertEqual((st["on"], st["paused"], st.get("started")), ("zimage", True, None))
        fv = self.img.for_vision()
        self.assertEqual((fv["key"], fv["state"], fv["ready"]), ("zimage", "paused", False))
        self.mem["available"] = 20.0                # the new model left too little
        self.assertIn("Z-Image Turbo stays paused", self.img.resume_after_switch(job))
        self.assertEqual(self.box.containers["swapper-media-images"]["status"], "exited")
        self.assertEqual(self.card(self.img, "zimage")["state"], "paused")
        self.mem["available"] = 70.0
        self.assertIn("Started Z-Image Turbo again", self.img.resume_after_switch(job))
        self.assertEqual(self.box.containers["swapper-media-images"]["status"], "running")
        self.assertFalse(self.img._state()["paused"])
        self.assertIsNone(self.img.resume_after_switch(job), "nothing more to do once it runs again")

    def test_after_a_switch_only_what_fits_starts_again(self):
        eng = self.make()
        self.mark(self.img, "zimage")
        self.mark(self.vid, "wan")
        self.img.start("zimage")
        self.vid.start("wan")
        job = Job("x", None, ["memory"])
        eng._media("pause_for_switch", job)
        self.assertEqual({c["status"] for c in self.box.containers.values()}, {"exited"})
        self.mem["available"] = 80.0                # the new model took its share …
        eng.voice.loading = True                    # … and the voice NIM, started again first, still loads
        eng._media("resume_after_switch", job)
        self.assertEqual(self.box.containers["swapper-media-images"]["status"], "running")
        self.assertEqual(self.box.containers["swapper-media-videos"]["status"], "exited",
                         "the memory reading lags: what was just started counts as taken")
        self.assertIn("Wan 2.2 TI2V-5B stays paused", log_of(job))
        self.assertTrue(self.vid._state()["paused"], "the next switch tries again")

    def test_a_switch_waits_for_a_start_that_is_launching_and_pauses_it(self):
        # start() holds the lock from its "is a model loading?" look until its server is launched. A switch that
        # pauses in between must wait for it (not find "nothing was started here"), then pause what it launched.
        self.make()
        self.mark(self.img, "zimage")
        job = Job("x", None, ["memory"])
        seen: dict = {}
        room = self.img.room

        def room_then_a_switch(e, budget=None, replacing=None):
            if "switch" not in seen:              # one switch
                seen["switch"] = t = threading.Thread(
                    target=lambda: seen.update(paused=self.img.pause_for_switch(job)), daemon=True)
                t.start()
                t.join(0.5)
                seen["waited"] = t.is_alive()
            return room(e, budget, replacing)
        self.img.room = room_then_a_switch
        # start() returns the tab's view, read from state.json while the switch writes it: on Windows that write can
        # fail while the file is open, so the view is left out here (it isn't what this test is about)
        self.img.status = lambda: {}
        self.img.start("zimage")
        seen["switch"].join(10)
        self.assertTrue(seen["waited"], "the switch waited for the start")
        self.assertIs(seen["paused"], True)
        self.assertEqual(self.box.containers["swapper-media-images"]["status"], "exited")
        st = self.img._state()
        self.assertEqual((st["on"], st["paused"], st.get("started")), ("zimage", True, None),
                         "it starts again after the switch, if there's room")
        self.assertIn("Paused Z-Image Turbo while the model loads", log_of(job))


class MediaBootTests(MediaBase):
    def test_after_a_reboot_the_one_beside_the_model_starts_after_it(self):
        eng = self.make()
        self.mark(self.img, "zimage")
        self.img.start("zimage")
        self.box.containers["swapper-media-images"]["status"] = "exited"     # rebooted: docker doesn't revive it
        eng.job = Job("tfflash", None, ["memory"])                          # and the model is still loading
        self.assertIsNone(self.img.at_start())
        self.assertEqual(self.box.containers["swapper-media-images"]["status"], "exited", "not beside a loading model")
        self.assertTrue(self.img._state()["paused"], "the switch starts it when it's done")
        eng.job.state = "done"
        self.assertIn("Started Z-Image Turbo again", self.img.at_start())
        self.assertEqual(self.box.containers["swapper-media-images"]["status"], "running")
        self.assertIsNone(self.img.at_start(), "already running")
        self.img.stop()
        self.assertIsNone(self.img.at_start(), "switched off: left off")
        self.assertEqual(self.box.containers["swapper-media-images"]["status"], "exited")

    def test_at_boot_a_switch_that_began_meanwhile_starts_it_afterwards(self):
        # at_start looked for a switch, found none, and then one began: the boot's resume (job None) leaves it paused
        # for that switch, which may already have paused nothing here; it's started after the model, not beside it
        # while it loads
        eng = self.make()
        self.mark(self.img, "zimage")
        self.img.start("zimage")
        self.assertTrue(self.img.pause_for_switch(Job("x", None, ["memory"])))
        eng.job = Job("tfflash", None, ["memory"])
        n = len(self.box.calls)
        self.assertIsNone(self.img.resume_after_switch(None))
        self.assertEqual(self.box.calls[n:], [], "nothing is started beside a loading model")
        self.assertTrue(self.img._state()["paused"])
        eng.job.state = "done"                      # the switch's own resume
        self.assertIn("Started Z-Image Turbo again", self.img.resume_after_switch(eng.job))
        self.assertEqual(self.box.containers["swapper-media-images"]["status"], "running")

    def test_one_that_ran_instead_of_the_chat_model_is_never_started_at_boot(self):
        self.make()
        self.mark(self.img, "h3-image")
        self.img._update(instead={"key": "h3-image", "since": time.time(), "by": "pat"},
                         started={"key": "h3-image", "kind": "docker", "runner": "docker", "at": time.time()})
        self.box.containers["swapper-media-images"] = {"status": "exited", "label": "x", "key": "h3-image", "argv": []}
        n = len(self.box.calls)
        self.assertEqual(self.img.at_start(),
                         "MiniMax H3 Image ran instead of the chat model; it isn't started again.")
        st = self.img._state()
        self.assertEqual((st.get("instead"), st.get("started")), (None, None))
        self.assertFalse(any(c[:2] in (["docker", "run"], ["docker", "start"]) for c in self.box.calls[n:]))

    def test_the_chat_model_is_left_off_while_one_runs_instead_of_it(self):
        eng = self.make()
        model = next(iter(eng.models))
        eng.save_state(desired=model)
        swaps = []
        eng.begin_swap = lambda target: swaps.append(target)
        self.patch(engine_mod, "time", NoSleep())
        self.patch(engine_mod, "port_open", lambda port: False)
        self.mark(self.img, "h3-image")
        self.img._update(instead={"key": "h3-image", "since": time.time(), "by": "pat"},
                         started={"key": "h3-image", "kind": "docker", "runner": "docker", "at": time.time()})
        self.box.containers["swapper-media-images"] = {"status": "running", "label": "x", "key": "h3-image",
                                                       "argv": []}
        eng._reconcile_model()
        self.assertEqual(swaps, [], "the picture model has the memory")
        self.box.containers["swapper-media-images"]["status"] = "exited"
        eng._reconcile_model()
        self.assertEqual(swaps, [model], "once it's gone, the chat model comes back")
        self.box.containers["swapper-media-images"]["status"] = "running"
        self.img.instead_alive = lambda: 1 / 0          # a picture or video problem never keeps the chat model away
        eng._reconcile_model()
        self.assertEqual(swaps, [model, model])

    def test_at_boot_media_comes_after_the_model_and_the_voice(self):
        eng = self.make()
        eng.carry_pins = lambda: []
        eng._reconcile_model = lambda: self.calls.append("model")
        eng.images = Recorder(self.calls, "images", broken=True)
        eng.videos = Recorder(self.calls, "videos")
        eng.reconcile_at_boot()
        self.assertEqual(self.calls, ["model", "voice-at-start", "videos-at-start"])
        self.assertIn("Images: couldn't start it at boot: docker is gone", "\n".join(eng.activity_tail()))


# ─────────────────────────────── instead of the chat model ───────────────────────────────

class MediaInsteadTests(MediaBase):
    def test_running_one_instead_of_the_chat_model_and_switching_back(self):
        eng = self.make()
        model = self.chat()
        eng.save_state(desired=model)
        self.mark(self.img, "zimage", "h3-image")
        self.img.start("zimage")                                  # a picture model beside the chat model
        self.up.models = ["minimax-h3-image"]
        job = wait_job(self.img.begin_instead("h3-image", by="pat on the page"), eng._swap_lock)
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual((job.target, job.kind, job.source), ("media:images:h3-image", "media", model))
        self.assertEqual([(s["key"], s["state"]) for s in job.steps],
                         [("prepare", "done"), ("stop", "done"), ("memory", "done"), ("start", "done"),
                          ("ready", "done")])
        self.assertEqual(self.calls, [("stop", model), "voice-pause", ("wait_free", 100.0)])
        c = self.box.containers["swapper-media-images"]
        self.assertEqual((c["status"], c["key"]), ("running", "h3-image"))
        st = self.img._state()
        self.assertEqual((st["instead"]["key"], st["instead"]["by"]), ("h3-image", "pat on the page"))
        self.assertEqual((st["on"], st["paused"]), ("zimage", True), "the one beside it comes back afterwards")
        self.assertEqual(eng.load_state()["desired"], model, "the chat model is still the one chosen")
        self.assertFalse(eng._swap_lock.locked(), "the switch lock is let go")
        fv = self.img.for_vision()
        self.assertEqual((fv["key"], fv["state"], fv["instead"]), ("h3-image", "running", True))
        self.assertEqual(self.card(self.img, "zimage")["detail"],
                         "Paused while MiniMax H3 Image runs instead of the chat model")
        self.assertTrue(self.img.instead_alive())
        with self.assertRaisesRegex(media_mod.MediaError, "runs instead of the chat model") as cm:
            self.img.start("zimage")
        self.assertEqual(cm.exception.reason, "busy")
        # back to the chat model: a normal switch, whose pause stops it
        self.calls.clear()
        back = self.switch(model)
        self.assertEqual(back.state, "done", back.error)
        self.assertIn("Stopped MiniMax H3 Image, which ran instead of the chat model.", log_of(back))
        self.assertIn(("start", model), self.calls)
        self.assertIsNone(self.img._state().get("instead"))
        c = self.box.containers["swapper-media-images"]
        self.assertEqual((c["status"], c["key"]), ("running", "zimage"), "and the picture model is beside it again")

    def test_a_cancelled_start_brings_the_chat_model_back(self):
        eng = self.make()
        model = self.chat()
        self.mark(self.img, "h3-image")
        eng.wait_free = lambda need, job: eng.cancel_job("pat")
        job = wait_job(self.img.begin_instead("h3-image"), eng._swap_lock)
        self.assertEqual((job.state, job.error), ("failed", "Cancelled by pat."))
        self.assertEqual(self.calls, [("stop", model), "voice-pause", ("wait_memory", model), ("start", model),
                                      "voice-resume"])
        self.assertEqual(job.note, f"{eng.models[model]['title']} was restored and is serving again.")
        self.assertEqual(next(s for s in job.steps if s["key"] == "rollback")["state"], "done")
        self.assertNotIn("swapper-media-images", self.box.containers, "it never started")
        self.assertIsNone(self.img._state().get("instead"))
        self.assertFalse(eng._swap_lock.locked())

    def test_one_that_stops_while_it_loads_fails_and_the_chat_model_comes_back(self):
        eng = self.make()
        model = self.chat()
        self.mark(self.img, "h3-image")
        self.box.crash = True
        job = wait_job(self.img.begin_instead("h3-image"), eng._swap_lock)
        self.assertEqual(job.state, "failed")
        self.assertIn("MiniMax H3 Image stopped while it loaded", job.error)
        self.assertIn("omni line two", job.error, "its own last lines say why")
        self.assertEqual(next(s for s in job.steps if s["key"] == "ready")["state"], "failed")
        self.assertIn(["docker", "stop", "-t", "30", "swapper-media-images"], self.box.calls)
        self.assertEqual(self.calls[-2:], [("start", model), "voice-resume"])
        self.assertIsNone(self.img._state().get("started"))
        self.assertFalse(eng._swap_lock.locked())

    def test_what_cannot_run_instead(self):
        eng = self.make()
        self.chat()
        with self.assertRaisesRegex(ValueError, "press Start"):
            self.img.begin_instead("zimage")
        with self.assertRaises(media_mod.MediaError) as cm:
            self.img.begin_instead("h3-image")
        self.assertEqual(cm.exception.reason, "not_installed")
        self.mark(self.img, "h3-image")
        eng._swap_lock.acquire()
        try:
            with self.assertRaisesRegex(RuntimeError, "A model switch is in progress"):
                self.img.begin_instead("h3-image")
        finally:
            eng._swap_lock.release()
        self.assertIsNone(eng.job)

    def test_a_switch_that_fails_early_leaves_the_one_beside_paused_while_another_runs_instead(self):
        eng = self.make()
        model = self.chat()
        eng.save_state(desired=model)
        self.mark(self.img, "zimage", "h3-image")
        self.img.start("zimage")
        self.up.models = ["minimax-h3-image"]
        job = wait_job(self.img.begin_instead("h3-image"), eng._swap_lock)
        self.assertEqual(job.state, "done", job.error)

        def missing(k, job):
            raise engine_mod.SwapFailed(f"{eng.models[k]['title']}'s files are missing.")
        eng.preflight = missing                       # a switch back that fails before it stops anything
        back = self.switch(model)
        self.assertEqual(back.state, "failed")
        st = self.img._state()
        self.assertEqual((st["on"], st["paused"]), ("zimage", True), "MiniMax H3 Image still runs instead")
        self.assertEqual(self.card(self.img, "zimage")["detail"],
                         "Paused while MiniMax H3 Image runs instead of the chat model")
        c = self.box.containers["swapper-media-images"]
        self.assertEqual((c["status"], c["key"]), ("running", "h3-image"), "and nothing was started over it")
        eng.preflight = lambda k, job: None
        back = self.switch(model)
        self.assertEqual(back.state, "done", back.error)
        c = self.box.containers["swapper-media-images"]
        self.assertEqual((c["status"], c["key"]), ("running", "zimage"), "the picture model is beside it again")
        self.assertFalse(self.img._state()["paused"])

    def test_a_failed_run_instead_leaves_the_same_model_running_beside_alone(self):
        # Wan runs beside the chat model; running it instead fails before the job stopped it, so it stays as it was
        eng = self.make()
        model = self.chat()
        self.mark(self.vid, "wan")
        self.up.models = ["wan22-ti2v"]
        self.vid.start("wan")

        def beside():
            st = self.vid._state()
            return (self.box.containers["swapper-media-videos"]["status"], st["on"], st["paused"],
                    (st.get("started") or {}).get("key"))

        def stuck(k, job):
            raise engine_mod.SwapFailed(f"{eng.models[k]['title']} would not stop.")
        eng.stop_model = stuck
        job = wait_job(self.vid.begin_instead("wan"), eng._swap_lock)
        self.assertEqual(job.state, "failed")
        self.assertIn("would not stop", job.error)
        self.assertIn(f"{eng.models[model]['title']} is still running; nothing to bring back.", log_of(job))
        self.assertNotIn("Stopped Wan 2.2 TI2V-5B", log_of(job))
        self.assertEqual(beside(), ("running", "wan", False, "wan"), "still running beside the chat model")

        def no_gpu(e):
            raise media_mod.MediaError("Wan 2.2 TI2V-5B needs more GPU memory.")
        self.vid._preflight = no_gpu                  # and one that fails before the stop step
        job = wait_job(self.vid.begin_instead("wan"), eng._swap_lock)
        self.assertEqual((job.state, job.error), ("failed", "Wan 2.2 TI2V-5B needs more GPU memory."))
        self.assertEqual(beside(), ("running", "wan", False, "wan"))
        self.assertEqual(self.serving["active"], model)

    def test_a_rollback_pauses_what_still_runs_beside_and_starts_it_again_after(self):
        # the chat model was stopped, then the stop step failed before Wan (beside it) was paused: the rollback pauses
        # Wan as a switch would, so the chat model loads alone, and Wan starts again once it's back
        eng = self.make()
        model = self.chat()
        self.mark(self.vid, "wan")
        self.up.models = ["wan22-ti2v"]
        self.vid.start("wan")

        def gone(job):
            raise RuntimeError("docker is gone")
        self.img.pause_for_switch = gone
        eng.wait_memory = lambda k, job: self.calls.append(
            ("wait_memory", k, self.box.containers["swapper-media-videos"]["status"]))
        job = wait_job(self.vid.begin_instead("wan"), eng._swap_lock)
        self.assertEqual((job.state, job.error), ("failed", "RuntimeError: docker is gone"))
        self.assertEqual(self.calls, [("stop", model), ("wait_memory", model, "exited"), ("start", model),
                                      "voice-resume"])
        self.assertEqual(next(s for s in job.steps if s["key"] == "rollback")["state"], "done")
        self.assertIn("Paused Wan 2.2 TI2V-5B while the model loads", log_of(job))
        self.assertIn("Started Wan 2.2 TI2V-5B again", log_of(job))
        c = self.box.containers["swapper-media-videos"]
        self.assertEqual((c["status"], c["key"]), ("running", "wan"))
        self.assertEqual((self.vid._state()["on"], self.vid._state()["paused"]), ("wan", False))


# ─────────────────────────────── Strix Halo: sd-server ───────────────────────────────

class MediaStrixTests(MediaBase):
    def make_halo(self, **kw) -> Engine:
        eng = self.make(platform=hardware.AMD_STRIX_HALO, **kw)
        eng.llama_sandbox = lambda: ["-p", "DynamicUser=yes", "-p", "ProtectHome=yes"]
        return eng

    def test_sd_server_runs_as_a_sandboxed_unit_with_its_files(self):
        eng = self.make_halo()
        self.assertEqual(set(eng.cfg["images"]), {"halo-zimage", "both"})
        e = self.img.entry("halo-zimage")
        with self.assertRaises(media_mod.MediaError) as cm:
            self.img.start("halo-zimage")
        self.assertEqual(cm.exception.reason, "not_installed", "its files first")
        self.place(e)
        self.assertTrue(self.img.installed(e))
        self.assertEqual(self.card(self.img, "halo-zimage")["detail"],
                         "stable-diffusion.cpp isn't installed: install it on the Provisioning tab")
        with self.assertRaisesRegex(media_mod.MediaError, "stable-diffusion.cpp isn't installed") as cm:
            self.img.start("halo-zimage")
        self.assertEqual(cm.exception.reason, "not_installed")
        exe = self.sd_build()
        self.up.models = ["sd-cpp-local"]
        st = self.img.start("halo-zimage")
        self.assertEqual((st["running"], st["ready"]), ("halo-zimage", True))
        self.assertLess(self.box.calls.index(["systemctl", "stop", "swapper-media-images"]),
                        next(i for i, c in enumerate(self.box.calls) if c[0] == "systemd-run"))
        cmd = self.box.units["swapper-media-images"]
        opts, argv = cmd[:cmd.index("--")], cmd[cmd.index("--") + 1:]
        self.assertIn("--unit=swapper-media-images", opts)
        self.assertIn(f"--setenv=LD_LIBRARY_PATH={exe.parent}", opts)
        pairs = [opts[i:i + 2] for i in range(len(opts) - 1)]
        for pair in (["-p", "Restart=no"], ["-p", "DynamicUser=yes"], ["-p", "ProtectHome=yes"],
                     ["-p", "CacheDirectory=spark-swapper-media-images"],
                     ["-p", "WorkingDirectory=-/var/cache/spark-swapper-media-images"]):
            self.assertIn(pair, pairs)
        files = [str(eng.local_file(f["repo"], f["path"])) for f in e["files"]]
        self.assertEqual(argv, [str(exe), "--listen-ip", "127.0.0.1", "--listen-port", str(self.up.port),
                                "--api-key", KEY, "--output-dir", "/var/cache/spark-swapper-media-images",
                                "--diffusion-model", files[0], "--llm", files[1], "--vae", files[2],
                                "--cfg-scale", "1.0", "--diffusion-fa"])
        self.assertEqual({h.get("Authorization") for m, p, h, b in self.up.requests}, {f"Bearer {KEY}"})
        self.assertFalse(any(p == "/health" for m, p, h, b in self.up.requests), "sd-server has no /health")
        fv = self.img.for_vision()
        self.assertEqual((fv["kind"], fv["ready"]), ("openai-images", True))
        self.img.stop()
        self.assertNotIn("swapper-media-images", self.box.units)
        self.assertEqual(self.img.status()["running"], None)

    def test_the_gpus_budget_counts_too(self):
        eng = self.make_halo()
        model = self.chat()
        eng.models[model]["gpu_gib"] = 20
        self.place(self.img.entry("halo-zimage"))
        self.sd_build()
        self.gpu = {"vram_gib": 0.5, "gtt_gib": 29.5, "total_gib": 30.0}
        b = self.img.budget()
        self.assertEqual((b["gpu_total"], b["gpu_used"]), (30.0, 20.0))
        with self.assertRaises(media_mod.MediaError) as cm:
            self.img.start("halo-zimage")
        self.assertIn("needs about 14 GiB of GPU memory; 10 GiB of the GPU's 30 GiB are left next to "
                      f"{eng.models[model]['title']}", str(cm.exception))
        self.gpu = {"vram_gib": 0.5, "gtt_gib": 107.5, "total_gib": 108.0}
        self.up.models = ["sd-cpp-local"]
        self.img.start("halo-zimage")
        self.assertEqual(self.vid.budget()["gpu_used"], 34.0, "the chat model's 20 and the picture model's 14")
        self.assertEqual(media_mod.overview(eng)["memory"]["gpu_total_gib"], 108.0)

    def test_an_instead_model_the_gpu_cant_hold_fails_before_anything_stops(self):
        self.make_halo()
        self.chat()
        e = self.vid.entry("halo-h3")
        self.place(e)
        self.sd_build()
        self.gpu = {"total_gib": 64.0}
        job = wait_job(self.vid.begin_instead("halo-h3"), self.eng._swap_lock)
        self.assertEqual(job.state, "failed")
        self.assertIn("needs about 80 GiB of GPU memory, but the GPU may only use 64 GiB: raise the limit on the "
                      "Provisioning tab", job.error)
        self.assertEqual(next(s for s in job.steps if s["key"] == "prepare")["state"], "failed")
        self.assertEqual(self.calls, ["voice-resume"], "the chat model was never stopped")
        self.assertEqual(self.box.units, {})


# ─────────────────────────────── the Windows edition ───────────────────────────────

class MediaWindowsTests(MediaBase):
    def test_the_windows_edition_offers_sd_server_entries_only(self):
        eng = self.make(platform=hardware.AMD_STRIX_HALO, windows=True)
        self.assertEqual(set(eng.cfg["images"]), {"halo-zimage"}, "no Docker on Windows")
        self.assertEqual(set(eng.cfg["videos"]), {"halo-ltx", "halo-h3"})
        self.assertEqual(eng.llama_runner, "process")

    @unittest.skipIf(not winplat.ON_WINDOWS and not Path("/proc/self/stat").exists(),
                     "process checks read /proc (Linux) or the Windows API; macOS has neither")
    def test_sd_server_runs_as_a_process_of_its_own(self):
        eng = self.make(platform=hardware.AMD_STRIX_HALO, windows=True)
        e = self.img.entry("halo-zimage")
        self.place(e)
        self.sd_build()
        self.img.sd_argv = lambda e, runner: list(SLEEPER)      # stands in for sd-server.exe
        self.up.models = ["sd-cpp-local"]
        st = self.img.start("halo-zimage")
        pid = eng.procs.pid("swapper-media-images")
        try:
            self.assertEqual((st["running"], st["ready"]), ("halo-zimage", True))
            self.assertIn("swapper-media-images", eng.procs.active())
            self.assertTrue((eng.runtime_dir / "media" / "images").is_dir(), "it runs in a folder it may write to")
            self.assertTrue(wait_for(lambda: "ready" in eng.procs.log_lines("swapper-media-images")))
            self.assertEqual(self.img.logs(5), ["ready"])
            self.assertEqual(self.img.memory_parts()[0]["key"], "halo-zimage")
            self.img.stop()
            self.assertEqual(eng.procs.active(), set())
            self.assertTrue(wait_for(lambda: winplat.process_image(pid) is None))
            self.assertEqual(self.box.calls, [], "no systemd or docker here")
        finally:
            end(pid)

    def test_a_model_the_gpu_cant_hold_says_where_to_raise_its_memory(self):
        self.make(platform=hardware.AMD_STRIX_HALO, windows=True)
        self.chat()
        self.place(self.vid.entry("halo-h3"))
        self.sd_build()
        self.gpu = {"total_gib": 64.0}
        job = wait_job(self.vid.begin_instead("halo-h3"), self.eng._swap_lock)
        self.assertEqual(job.state, "failed")
        self.assertIn("Variable Graphics Memory", job.error)
        self.assertEqual(self.calls, ["voice-resume"])

    @unittest.skipIf(not winplat.ON_WINDOWS and not Path("/proc/self/stat").exists(),
                     "process checks read /proc (Linux) or the Windows API; macOS has neither")
    def test_the_uninstaller_stops_a_picture_or_video_server_too(self):
        runner = procs.ProcessRunner(self.tmp / "state")
        pid = runner.start("swapper-media-videos", SLEEPER)
        try:
            env = {**os.environ, "SWAPPER_EDITION": "windows", "SWAPPER_HOME": str(self.tmp)}
            env.pop("SWAPPER_STATE", None)
            p = subprocess.run([sys.executable, str(ROOT / "swapper" / "app.py"), "--stop-models"], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(wait_for(lambda: winplat.process_image(pid) is None))
            self.assertEqual(runner.active(), set())
        finally:
            end(pid)


# ─────────────────────────────── the stable-diffusion.cpp action ───────────────────────────────

class SdcppActionTests(MediaBase):
    def release(self, windows: bool) -> list[dict]:
        """fetch.download, as if from GitHub: the build's zip (sd-server and its library)."""
        got = []

        def download(url, dest, *, size=None, sha256=None, say=print, label=None, headers=None, retries=6):
            got.append({"url": url, "dest": Path(dest), "size": size, "sha256": sha256})
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(dest, "w") as zf:
                zf.writestr("sd-server.exe" if windows else "sd-server", b"MZ" if windows else b"\x7fELF")
                zf.writestr("stable-diffusion.dll" if windows else "libstable-diffusion.so", b"lib")
            return Path(dest)
        self.patch(fetch, "download", download)
        self.patch(fetch, "machine", lambda: "x64")
        return got

    def install(self, windows: bool):
        eng = self.make(platform=hardware.AMD_STRIX_HALO, windows=windows)
        got = self.release(windows)
        tried = []

        def sh(cmd, timeout=60, env=None, **k):
            tried.append((list(cmd), env))
            return 0, "usage: sd-server [options]\n  --listen-port PORT"
        self.patch(installer_mod, "sh", sh)
        ins = Installer(eng)
        job = Job("install:sdcpp", None, ["run"])
        ins._do_sdcpp(job)
        name, size, sha = installer_mod.SDCPP_ASSETS["windows" if windows else "linux"]
        self.assertEqual(got, [{"url": "https://github.com/leejet/stable-diffusion.cpp/releases/download/"
                                       f"master-1204-682da3a/{name}",
                                "dest": eng.state_dir / "downloads" / name, "size": size, "sha256": sha}])
        info = eng.load_state()["sdcpp"]
        exe = Path(info["bin"])
        self.assertEqual((info["tag"], exe.name), ("master-1204-682da3a", "sd-server.exe" if windows else "sd-server"))
        self.assertEqual(exe.parent, eng.runtime_dir / "sd.cpp" / "master-1204-682da3a")
        self.assertEqual(tried[0][0], [str(exe), "--help"], "tried once before it counts")
        self.assertEqual(tried[0][1]["LD_LIBRARY_PATH"], str(exe.parent))
        self.assertFalse((eng.state_dir / "downloads" / name).exists(), "the archive goes once it's unpacked")
        self.assertEqual(ins._state_sdcpp(), {"present": True, "tag": "master-1204-682da3a",
                                              "detail": "master-1204-682da3a (Vulkan)"})
        self.assertEqual(self.img.sd_server(), exe)
        ins._do_sdcpp(job)                              # again: nothing to do
        self.assertEqual(len(got), 1)
        self.assertIn("is already installed", log_of(job))
        return exe

    def test_it_installs_the_pinned_linux_build(self):
        exe = self.install(windows=False)
        if os.name == "posix":
            self.assertTrue(os.access(exe, os.X_OK), "a zip keeps no execute bits")

    def test_it_installs_the_pinned_windows_build(self):
        self.install(windows=True)

    def test_a_build_that_wont_run_says_why(self):
        eng = self.make(platform=hardware.AMD_STRIX_HALO)
        self.release(False)
        self.patch(installer_mod, "sh", lambda cmd, **k: (
            1, "sd-server: /lib/x86_64-linux-gnu/libc.so.6: version `GLIBC_2.42' not found"))
        ins = Installer(eng)
        with self.assertRaisesRegex(installer_mod.InstallFailed, "Ubuntu 26.04"):
            ins._do_sdcpp(Job("install:sdcpp", None, ["run"]))
        self.assertNotIn("sdcpp", eng.load_state())
        self.assertFalse(ins._state_sdcpp()["present"])
        self.patch(fetch, "machine", lambda: "arm64")
        with self.assertRaisesRegex(installer_mod.InstallFailed, "x64 only"):
            ins._do_sdcpp(Job("install:sdcpp", None, ["run"]))

    def test_it_is_a_provisioning_action_on_a_strix_halo(self):
        eng = self.make(platform=hardware.AMD_STRIX_HALO)
        ins = Installer(eng)
        self.assertEqual(ins.infra_actions, ["git", "vulkan", "llamacpp", "sdcpp", "gpumem", "openclaw", "ssl"])
        self.assertIn("sdcpp", ins.ACTIONS)
        self.assertEqual(ins.check("sdcpp"), {"present": False, "detail": "not installed"})
        self.patch(installer_mod, "DEMO", True)
        report = ins.report()                          # the demo knows it too
        self.assertEqual((report["sdcpp"]["tag"], report["sdcpp"]["label"]),
                         (installer_mod.SDCPP_TAG, "stable-diffusion.cpp (Vulkan)"))

    def test_a_dgx_spark_has_no_such_action(self):
        self.assertNotIn("sdcpp", Installer(self.make()).infra_actions)


# ─────────────────────────────── installing and removing ───────────────────────────────

class MediaInstallTests(MediaBase):
    def installer(self) -> Installer:
        ins = Installer(self.eng)
        ins.check = lambda req: {"present": True, "detail": "26.1.0"}
        self.pulled, self.snapshots = [], []

        def pull(job, e, step):
            self.pulled.append(step["image"])
            self.box.images.add(step["image"])

        def snapshot(job, e, step):
            self.snapshots.append((step["repo"], step.get("revision")))
            (fetch.hf_repo_dir(self.eng.hf_hub(), step["repo"]) / "snapshots" / step["revision"]).mkdir(
                parents=True, exist_ok=True)
        ins._step_docker_pull = pull
        ins._step_hf_snapshot = snapshot
        self.eng.hf_status = lambda repo, revision=None, home=None, include=None: (
            {"present": True, "complete": True, "detail": ""} if (repo, revision) in self.snapshots else
            {"present": False, "complete": False, "detail": f"{repo} isn't downloaded"})
        return ins

    def test_a_container_model_is_pulled_downloaded_and_checked(self):
        eng = self.make()
        ins = self.installer()
        job = wait_job(self.img.begin_install(ins, "zimage", by="admin"), ins._lock)
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual(job.target, "media-install:images:zimage")
        self.assertEqual([(s["key"], s["state"]) for s in job.steps],
                         [("requires", "done"), ("pull", "done"), ("fetch", "done"), ("check", "done")])
        self.assertEqual(self.pulled, [OMNI])
        self.assertEqual(self.snapshots, [("Tongyi-MAI/Z-Image-Turbo", REV)])
        self.assertRegex(self.img._marks()["zimage"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
        card = self.card(self.img, "zimage")
        self.assertEqual((card["installed"], card["state"], card["removable"]), (True, "stopped", True))
        self.assertIn("Press Start on the Images tab", log_of(job))
        self.assertIn("Images: installed Z-Image Turbo", "\n".join(eng.activity_tail()))

    def test_one_install_or_removal_at_a_time(self):
        self.make()
        ins = self.installer()
        gate = threading.Event()

        def slow_pull(job, e, step):
            gate.wait(10)
            self.box.images.add(step["image"])
        ins._step_docker_pull = slow_pull
        job = self.img.begin_install(ins, "zimage")
        try:
            with self.assertRaisesRegex(RuntimeError, "already in progress"):
                self.vid.begin_install(ins, "wan")
            with self.assertRaisesRegex(RuntimeError, "already in progress"):
                self.img.begin_remove(ins, "zimage")
            self.assertTrue(wait_for(lambda: self.card(self.img, "zimage")["state"] == "installing"))
        finally:
            gate.set()
        self.assertEqual(wait_job(job, ins._lock).state, "done", job.error)

    def test_a_license_that_asks_is_accepted_first_and_remembered(self):
        eng = self.make()
        ins = self.installer()
        with self.assertRaises(media_mod.MediaError) as cm:
            self.img.begin_install(ins, "h3-image", by="admin")
        err = cm.exception
        self.assertEqual(err.reason, "license")
        self.assertEqual((err.license["name"], err.license["ack"], err.license["accepted"]), (ACK["name"], True, False))
        self.assertIn("MiniMax H3 Image comes under its own license (MiniMax Community License), which you need to "
                      f"accept before it's installed: {ACK['notice']}", str(err))
        self.assertIsNone(ins.job, "nothing started")
        job = wait_job(self.img.begin_install(ins, "h3-image", accept_license=True, by="admin"), ins._lock)
        self.assertEqual(job.state, "done", job.error)
        rec = self.img._state()["license"]["h3-image"]
        self.assertEqual(rec["by"], "admin")
        self.assertRegex(rec["at"], r"^\d{4}-\d{2}-\d{2}T")
        lic = self.card(self.img, "h3-image")["license"]
        self.assertEqual((lic["accepted"], lic["accepted_by"], lic["commercial"]), (True, "admin", False))
        self.assertIn("Images: admin accepted the license of MiniMax H3 Image (MiniMax Community License)",
                      "\n".join(eng.activity_tail()))
        self.assertIn("Run it instead of the chat model on the Images tab", log_of(job))

    def test_gated_files_need_a_hugging_face_token(self):
        eng = self.make()
        ins = self.installer()
        eng.hf_token = lambda: None
        with self.assertRaises(media_mod.MediaError) as cm:
            self.img.begin_install(ins, "both")
        self.assertEqual(cm.exception.reason, "hf_token")
        self.assertIn("save a token on the Settings tab", str(cm.exception))
        self.assertIn("needs a Hugging Face token", self.card(self.img, "both")["detail"])
        eng.hf_token = lambda: "hf_test"
        self.assertEqual(wait_job(self.img.begin_install(ins, "both"), ins._lock).state, "done")

    def test_what_it_needs_is_installed_only_for_an_admin_on_the_page(self):
        eng = self.make(platform=hardware.AMD_STRIX_HALO)
        ins = Installer(eng)
        ins.check = lambda req: {"present": False, "detail": "not installed"}
        did = []
        ins._do_sdcpp = lambda job: (did.append("sdcpp"), self.sd_build())
        ins._step_hf_files = lambda job, m, step: self.place(m)
        job = wait_job(self.img.begin_install(ins, "halo-zimage", allow_infra=False), ins._lock)
        self.assertEqual(job.state, "failed")
        self.assertIn("needs stable-diffusion.cpp (Vulkan), which isn't installed", job.error)
        self.assertEqual(did, [])
        job = wait_job(self.img.begin_install(ins, "halo-zimage"), ins._lock)
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual(did, ["sdcpp"])
        self.assertEqual([s["label"] for s in job.steps][1], "Downloading the model files from Hugging Face")
        self.assertTrue(self.img.installed(self.img.entry("halo-zimage")))

    def test_removing_a_container_model_keeps_what_another_one_uses(self):
        eng = self.make()
        ins = self.installer()
        for media, key in ((self.img, "zimage"), (self.vid, "wan")):
            self.assertEqual(wait_job(media.begin_install(ins, key), ins._lock).state, "done")
        self.img.start("zimage")
        weights = fetch.hf_repo_dir(eng.hf_hub(), "Tongyi-MAI/Z-Image-Turbo")
        self.assertTrue(weights.is_dir())
        job = wait_job(self.img.begin_remove(ins, "zimage"), ins._lock)
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual(job.target, "media-remove:images:zimage")
        self.assertNotIn("swapper-media-images", self.box.containers, "its container goes")
        self.assertIn(OMNI, self.box.images, "the video model uses the same image")
        self.assertIn(f"keeping {OMNI}: another model uses it", log_of(job))
        self.assertFalse(weights.exists(), "its weights go")
        st = self.img._state()
        self.assertNotIn("zimage", st["installed"])
        self.assertIsNone(st.get("on"))
        self.assertEqual(self.card(self.img, "zimage")["state"], "not_installed")
        self.assertEqual(wait_job(self.vid.begin_remove(ins, "wan"), ins._lock).state, "done")
        self.assertNotIn(OMNI, self.box.images, "the last one takes the image with it")

    def test_removing_an_sd_server_model_deletes_its_files(self):
        eng = self.make(platform=hardware.AMD_STRIX_HALO)
        ins = Installer(eng)
        e = self.img.entry("halo-zimage")
        self.place(e)
        self.sd_build()
        files = [eng.local_file(f["repo"], f["path"]) for f in e["files"]]
        job = wait_job(self.img.begin_remove(ins, "halo-zimage"), ins._lock)
        self.assertEqual(job.state, "done", job.error)
        self.assertFalse(any(f.exists() or f.with_name(f.name + ".ok").exists() for f in files))
        self.assertFalse(self.img.installed(e))
        self.assertTrue(self.img.sd_server(), "sd-server itself stays: it's the Provisioning tab's")

    def test_picture_and_video_downloads_are_not_leftovers(self):
        eng = self.make()
        hub = eng.hf_hub()
        for repo in ("Tongyi-MAI/Z-Image-Turbo", "Wan-AI/Wan2.2-TI2V-5B-Diffusers", "someone/leftover"):
            (fetch.hf_repo_dir(hub, repo) / "snapshots" / REV).mkdir(parents=True)
        eng.install_state = lambda key, fresh=False: {"installed": False, "detail": ""}
        eng.container_exists = lambda name: False
        st = storage.Storage(eng)
        st.docker_images = lambda: [{"ref": OMNI, "repository": "vllm/vllm-omni", "tag": "v0.34.0",
                                     "id": "sha256:0e1f2a", "size": 30_000, "unique": 30_000, "containers": 0}]
        st.container_images = lambda: {}
        st.docker_usage = lambda: {}
        self.patch(storage, "sh", lambda cmd, **k: (0, ""))
        names = {x["name"] for x in st._scan()["other"]}
        self.assertIn("someone/leftover", names)
        self.assertFalse(names & {"Tongyi-MAI/Z-Image-Turbo", "Wan-AI/Wan2.2-TI2V-5B-Diffusers", OMNI}, names)
        job = Job("x", None, ["scan", "remove", "refresh"])
        with self.assertRaisesRegex(storage.StorageError, "a picture model; remove it on the Images tab"):
            st.delete_other("hf", "Tongyi-MAI/Z-Image-Turbo", job)
        with self.assertRaisesRegex(storage.StorageError, "a video model; remove it on the Video tab"):
            st.delete_other("hf", "Wan-AI/Wan2.2-TI2V-5B-Diffusers", job)
        with self.assertRaisesRegex(storage.StorageError, "Images tab"):
            st.delete_other("image", OMNI, job)
        self.assertTrue(fetch.hf_repo_dir(hub, "Tongyi-MAI/Z-Image-Turbo").is_dir())


# ─────────────────────────────── making pictures and videos ───────────────────────────────

class MediaGenerateTests(MediaBase):
    def test_a_picture_from_vllm_omni(self):
        self.make()
        with self.assertRaises(media_mod.MediaError) as cm:
            self.img.generate_image({"prompt": "a red fox"})
        self.assertEqual(cm.exception.reason, "not_running")
        self.mark(self.img, "zimage")
        self.img.start("zimage")
        with self.assertRaises(media_mod.MediaError) as cm:
            self.img.generate_image({"prompt": "a red fox"})
        self.assertEqual(cm.exception.reason, "starting")
        self.up.models = ["z-image-turbo"]
        out = self.img.generate_image({"prompt": "a red fox", "seed": 7, "negative_prompt": "blurry"})
        self.assertEqual(out["image"], "data:image/png;base64," + base64.b64encode(PNG).decode())
        self.assertEqual((out["seed"], out["size"], out["key"]), (7, "1024x1024", "zimage"))
        headers, body = self.up.posted("/v1/images/generations")[-1]
        self.assertEqual(json.loads(body), {"model": "z-image-turbo", "prompt": "a red fox", "n": 1, "size": "1024x1024",
                                            "response_format": "b64_json", "seed": 7, "num_inference_steps": 8,
                                            "negative_prompt": "blurry", "guidance_scale": 1.0})
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        out = self.img.generate_image({"prompt": "a red fox", "size": "1328x1328", "steps": 4})
        self.assertEqual(json.loads(self.up.posted("/v1/images/generations")[-1][1])["num_inference_steps"], 4)
        self.assertIsInstance(out["seed"], int)
        for bad in ({"prompt": ""}, {"prompt": "x" * 4001}, {"prompt": "x", "size": "huge"},
                    {"prompt": "x", "size": "32x32"}, {"prompt": "x", "steps": 0}, {"prompt": "x", "steps": True},
                    {"prompt": "x", "seed": -1}, {"prompt": "x", "seed": "seven"}):
            with self.assertRaises(ValueError, msg=bad):
                self.img.generate_image(bad)
        self.up.image_error = (500, {"error": {"message": "CUDA out of memory", "code": 500}})
        with self.assertRaises(media_mod.MediaError) as cm:
            self.img.generate_image({"prompt": "x"})
        self.assertEqual(cm.exception.reason, "upstream")
        self.assertIn("couldn't make the picture: CUDA out of memory (HTTP 500)", str(cm.exception))
        with self.assertRaisesRegex(ValueError, "Images tab"):
            self.vid.generate_image({"prompt": "x"})
        with self.assertRaisesRegex(ValueError, "Video tab"):
            self.img.begin_video({"prompt": "x"})

    def test_a_card_without_steps_keeps_the_models_own_schedule(self):
        # Qwen-Image 2.1's Turbo carries its own 8-step schedule: vLLM-Omni is sent no step count unless one is typed
        self.make()
        del self.img.entry("zimage")["defaults"]["steps"]
        self.mark(self.img, "zimage")
        self.img.start("zimage")
        self.up.models = ["z-image-turbo"]
        self.img.generate_image({"prompt": "a red fox", "seed": 7})
        self.assertNotIn("num_inference_steps", json.loads(self.up.posted("/v1/images/generations")[-1][1]))
        for typed in ("", None):
            self.img.generate_image({"prompt": "a red fox", "steps": typed})
            self.assertNotIn("num_inference_steps", json.loads(self.up.posted("/v1/images/generations")[-1][1]))
        self.img.generate_image({"prompt": "a red fox", "steps": 12})
        self.assertEqual(json.loads(self.up.posted("/v1/images/generations")[-1][1])["num_inference_steps"], 12)
        with self.assertRaises(ValueError):
            self.img.generate_image({"prompt": "a red fox", "steps": 0})

    def test_a_picture_from_sd_server(self):
        self.make(platform=hardware.AMD_STRIX_HALO)
        self.eng.llama_sandbox = lambda: []
        self.place(self.img.entry("halo-zimage"))
        self.sd_build()
        self.up.models = ["sd-cpp-local"]
        self.img.start("halo-zimage")
        out = self.img.generate_image({"prompt": "a lighthouse", "seed": 3, "negative_prompt": "text", "steps": 6})
        self.assertEqual(out["image"], "data:image/png;base64," + base64.b64encode(PNG).decode())
        body = json.loads(self.up.posted("/v1/images/generations")[-1][1])
        self.assertEqual(set(body), {"prompt", "n", "size", "output_format"}, "sd-server's own settings ride in the prompt")
        prompt, extra = re.fullmatch(r"(.*) <sd_cpp_extra_args>(.*)</sd_cpp_extra_args>", body["prompt"]).groups()
        self.assertEqual(prompt, "a lighthouse")
        self.assertEqual(json.loads(extra), {"seed": 3, "sample_params": {"sample_steps": 6, "guidance": {"txt_cfg": 1.0}},
                                             "negative_prompt": "text"})
        self.assertEqual((body["output_format"], body["size"], body["n"]), ("png", "1024x1024", 1))

    def test_a_video_from_vllm_omni_is_kept_here(self):
        self.make()
        self.mark(self.vid, "wan")
        self.up.models = ["wan22-ti2v"]
        self.vid.start("wan")
        self.up.states = [{"id": "video_7f3a", "status": "queued", "progress": 0},
                          {"id": "video_7f3a", "status": "in_progress", "progress": 40},
                          {"id": "video_7f3a", "status": "completed", "progress": 100}]
        got = self.vid.begin_video({"prompt": "waves at dusk", "seconds": 2, "seed": 11}, by="pat")
        job = wait_video(self.vid, got["id"])
        self.assertEqual(job["state"], "done", job["error"])
        self.assertEqual((job["frames"], job["fps"], job["seconds"], job["size"], job["mime"], job["progress"]),
                         (33, 16, 2.06, "832x480", "video/mp4", 100))
        self.assertEqual(job["content"], f"/api/media/jobs/{got['id']}/content")
        path, mime = self.vid.job_content(got["id"])
        self.assertEqual((path.read_bytes(), mime), (self.up.content, "video/mp4"))
        self.assertEqual(path.parent, self.eng.state_dir / "media" / "jobs")
        self.assertIn(("DELETE", "/v1/videos/video_7f3a"), [(m, p) for m, p, h, b in self.up.requests],
                      "vLLM-Omni can forget it: it's kept here")
        headers, body = self.up.posted("/v1/videos")[-1]
        self.assertTrue(headers["Content-Type"].startswith("multipart/form-data; boundary="))
        self.assertEqual(form_fields(body), {"prompt": "waves at dusk", "model": "wan22-ti2v", "width": "832",
                                             "height": "480", "num_frames": "33", "fps": "16",
                                             "num_inference_steps": "30", "seed": "11", "guidance_scale": "5.0"})
        self.assertIsNone(self.vid.video_job("0123456789ab"))

    def test_a_video_from_sd_server(self):
        self.make(platform=hardware.AMD_STRIX_HALO)
        self.eng.llama_sandbox = lambda: []
        self.place(self.vid.entry("halo-ltx"))
        self.sd_build()
        self.up.models = ["sd-cpp-local"]
        self.vid.start("halo-ltx")
        webm = b"\x1aE\xdf\xa3" + b"w" * 3000
        self.up.states = [{"id": "job_01HTX", "status": "generating",
                           "progress": {"stage": "sampling", "completed": 5, "total": 20}},
                          {"id": "job_01HTX", "status": "completed",
                           "result": {"output_format": "webm", "mime_type": "video/webm", "fps": 24, "frame_count": 97,
                                      "b64_json": base64.b64encode(webm).decode()}}]
        picture = "data:image/png;base64," + base64.b64encode(PNG).decode()
        with self.assertRaisesRegex(ValueError, "from words only"):
            self.vid.begin_video({"prompt": "a paper boat", "image": picture})
        got = self.vid.begin_video({"prompt": "a paper boat", "seed": 5})
        job = wait_video(self.vid, got["id"])
        self.assertEqual(job["state"], "done", job["error"])
        path, mime = self.vid.job_content(got["id"])
        self.assertEqual((path.suffix, mime, path.read_bytes()), (".webm", "video/webm", webm))
        self.assertEqual((job["frames"], job["seconds"]), (97, 4.04), "LTX makes 8n+1 frames")
        body = json.loads(self.up.posted("/sdcpp/v1/vid_gen")[-1][1])
        self.assertEqual(body, {"prompt": "a paper boat", "negative_prompt": "", "width": 768, "height": 512, "seed": 5,
                                "video_frames": 97, "fps": 24,
                                "sample_params": {"sample_steps": 30, "guidance": {"txt_cfg": 3.0}},
                                "output_format": "webm"})

    def test_a_video_the_server_fails_says_why(self):
        self.make()
        self.mark(self.vid, "wan")
        self.up.models = ["wan22-ti2v"]
        self.vid.start("wan")
        self.up.states = [{"id": "video_7f3a", "status": "failed", "error": {"code": "oom", "message": "CUDA out of memory"}}]
        job = wait_video(self.vid, self.vid.begin_video({"prompt": "x"})["id"])
        self.assertEqual((job["state"], job["error"]), ("failed", "CUDA out of memory"))
        self.assertIsNone(self.vid.job_content(job["id"]))

    def test_a_video_from_a_picture_takes_a_picture_data_url(self):
        self.make()
        self.mark(self.vid, "wan")
        self.up.models = ["wan22-ti2v"]
        self.vid.start("wan")
        self.up.states = [{"status": "failed", "error": {"message": "stopped by the test"}}]
        for bad in ("https://example.com/cat.png", "data:image/gif;base64,R0lGOD", "data:image/png;base64,", 42,
                    "data:text/html;base64,PGI+", "data:image/png;base64," + "A" * media_mod.MAX_IMAGE_URL):
            with self.assertRaisesRegex(ValueError, "PNG, JPEG or WebP data URL", msg=str(bad)[:40]):
                self.vid.begin_video({"prompt": "x", "image": bad})
        picture = "data:image/png;base64," + base64.b64encode(PNG).decode()
        self.vid.begin_video({"prompt": "the fox runs", "image": picture})
        fields = form_fields(self.up.posted("/v1/videos")[-1][1])
        self.assertEqual(json.loads(fields["image_reference"]), {"image_url": picture})

    def test_minimax_h3_on_the_spark_sends_what_its_recipe_asks_for(self):
        # The catalog's own card. vLLM-Omni refuses H3 text-to-video without an aspect_ratio, and the GB10 recipe
        # samples with flow_shift 12 and extra_params {task, duration, audio_flow_shift}: defaults.request.
        h3 = CATALOG["videos"]["minimax-h3"]
        self.make(videos={**FIX_VIDEOS, "minimax-h3": h3})
        self.up.models = ["minimax-h3"]
        self.vid._launch(self.vid.entry("minimax-h3"))        # as running it instead of the chat model leaves it
        self.up.states = [{"status": "failed", "error": {"message": "stopped by the test"}}]
        self.vid.begin_video({"prompt": "Three cats march into a bedroom", "seed": 1101})
        fields = form_fields(self.up.posted("/v1/videos")[-1][1])
        self.assertEqual(json.loads(fields.pop("extra_params")),
                         {"task": "t2va", "duration": 8.0, "audio_flow_shift": 3.0})
        self.assertEqual(fields, {"prompt": "Three cats march into a bedroom", "model": "minimax-h3", "width": "960",
                                  "height": "576", "num_frames": "192", "fps": "24", "num_inference_steps": "50",
                                  "seed": "1101", "aspect_ratio": "16:9", "flow_shift": "12"})
        self.vid.begin_video({"prompt": "Three cats", "seconds": 4})
        fields = form_fields(self.up.posted("/v1/videos")[-1][1])
        self.assertEqual((fields["num_frames"], fields["aspect_ratio"], fields["flow_shift"]), ("107", "16:9", "12"))
        self.assertEqual(json.loads(fields["extra_params"]),
                         {"task": "t2va", "duration": round(107 / 24, 3), "audio_flow_shift": 3.0},
                         "a 4 s clip is 107 frames (17k+5), and its duration says so, not the card's 8 s")
        self.assertEqual(self.vid.entry("minimax-h3")["defaults"]["request"]["extra_params"]["duration"], 8.0)
        # vLLM-Omni's docs show no first-frame (FL2VA) request for H3, so the card makes videos from words only
        picture = "data:image/png;base64," + base64.b64encode(PNG).decode()
        with self.assertRaisesRegex(ValueError, "from words only"):
            self.vid.begin_video({"prompt": "The cats march on", "image": picture})
        self.assertEqual(len(self.up.posted("/v1/videos")), 2)

    def test_a_cards_request_fields_fill_in_and_never_replace_the_swappers(self):
        wan = FIX_VIDEOS["wan"]
        request = {"aspect_ratio": "16:9", "flow_shift": 12, "generate_sound": True, "num_inference_steps": 4,
                   "seed": None, "extra_params": {"task": "t2va", "duration": 8.0, "audio_flow_shift": 3.0}}
        self.make(videos={**FIX_VIDEOS, "wan": {**wan, "defaults": {**wan["defaults"], "request": request}}})
        self.mark(self.vid, "wan")
        self.up.models = ["wan22-ti2v"]
        self.vid.start("wan")
        self.up.states = [{"status": "failed", "error": {"message": "stopped by the test"}}]
        self.vid.begin_video({"prompt": "waves at dusk", "seconds": 2, "seed": 11})
        fields = form_fields(self.up.posted("/v1/videos")[-1][1])
        self.assertEqual(json.loads(fields.pop("extra_params")),
                         {"task": "t2va", "duration": round(33 / 16, 3), "audio_flow_shift": 3.0})
        self.assertEqual(fields, {"prompt": "waves at dusk", "model": "wan22-ti2v", "width": "832", "height": "480",
                                  "num_frames": "33", "fps": "16", "num_inference_steps": "30", "seed": "11",
                                  "guidance_scale": "5.0", "aspect_ratio": "16:9", "flow_shift": "12",
                                  "generate_sound": "true"})
        # a video from a picture never asks for text-to-video: the server works the task out from what it's given
        picture = "data:image/png;base64," + base64.b64encode(PNG).decode()
        self.vid.begin_video({"prompt": "the fox runs", "image": picture})
        fields = form_fields(self.up.posted("/v1/videos")[-1][1])
        self.assertEqual(json.loads(fields["extra_params"]), {"duration": round(81 / 16, 3), "audio_flow_shift": 3.0})
        self.assertEqual((json.loads(fields["image_reference"]), fields["aspect_ratio"]),
                         ({"image_url": picture}, "16:9"))
        self.assertEqual(self.vid.entry("wan")["defaults"]["request"]["extra_params"],
                         {"task": "t2va", "duration": 8.0, "audio_flow_shift": 3.0}, "the card's own stays as it is")

    def test_only_the_last_twenty_videos_are_kept(self):
        self.make()
        jobs_dir = self.vid.jobs_dir
        jobs_dir.mkdir(parents=True)
        (jobs_dir / "left-from-before.mp4").write_bytes(b"x")
        for i in range(media_mod.MAX_JOBS):
            f = jobs_dir / f"{i:012x}.mp4"
            self.vid._keep_job({"id": f"{i:012x}", "state": "done", "created": float(i), "file": str(f)})
            f.write_bytes(b"v")
        self.assertFalse((jobs_dir / "left-from-before.mp4").exists(), "files from before a restart are cleared")
        self.vid._keep_job({"id": "f" * 12, "state": "running", "created": 99.0, "file": None})
        self.assertNotIn(f"{0:012x}", self.vid._jobs, "the oldest finished one goes")
        self.assertFalse((jobs_dir / f"{0:012x}.mp4").exists())
        self.assertEqual(len(self.vid._jobs), media_mod.MAX_JOBS)
        for j in self.vid._jobs.values():
            j["state"] = "running"
        with self.assertRaises(media_mod.MediaError) as cm:
            self.vid._keep_job({"id": "e" * 12, "state": "queued", "created": 100.0, "file": None})
        self.assertEqual(cm.exception.reason, "busy")

    def test_the_demo_shows_a_picture_model_running_and_makes_pictures(self):
        self.make()
        self.patch(engine_mod, "DEMO", True)
        st = self.img.status()
        self.assertEqual((st["running"], st["ready"], st["on"]), ("zimage", True, "zimage"))
        self.assertEqual({c["key"]: c["installed"] for c in st["entries"]},
                         {"zimage": True, "h3-image": True, "both": False})
        self.assertEqual(self.img.for_vision()["state"], "running")
        out = self.img.generate_image({"prompt": "a red fox", "seed": 1, "size": "1664x928"})
        png = base64.b64decode(out["image"].split(",", 1)[1])
        self.assertEqual((png[:8], struct.unpack(">II", png[16:24])), (b"\x89PNG\r\n\x1a\n", (128, 71)))
        with self.assertRaises(media_mod.MediaError) as cm:
            self.vid.begin_video({"prompt": "x"})
        self.assertEqual(cm.exception.reason, "demo")
        self.assertIsNone(self.vid.status()["running"])
        self.img.stop()
        self.assertIsNone(self.img.status()["running"])
        self.assertEqual(self.img.start("zimage")["running"], "zimage")
        self.assertEqual(self.box.calls, [], "the demo asks nothing")
        self.assertEqual(self.up.requests, [])


# ─────────────────────────────── the page server's routes, in this process ───────────────────────────────

class MediaHttpTests(MediaBase):
    """/api/media over HTTP, with app.py's handler in this process: a real engine, docker and the servers stood in for."""

    @classmethod
    def setUpClass(cls):
        cls.dir = None                                  # what's removed afterwards
        app = sys.modules.get("app")
        if app is None:
            cls.dir = Path(tempfile.mkdtemp(prefix="swapper-media-app-"))
            saved = {k: os.environ.get(k) for k in ("SWAPPER_CONF", "SWAPPER_STATE", "SWAPPER_DEMO")}
            os.environ.update(SWAPPER_CONF=str(cls.dir / "conf"), SWAPPER_STATE=str(cls.dir / "state"))
            os.environ.pop("SWAPPER_DEMO", None)
            try:
                import app
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        elif app.DEMO or not Path(app.CONF_DIR).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
            raise unittest.SkipTest("app.py was imported already, for the demo or with a config folder of its own")
        elif not app.CONF_DIR.exists():                 # another test's folder, gone with it: made again, then removed
            cls.dir = app.CONF_DIR
            while not cls.dir.parent.exists():
                cls.dir = cls.dir.parent
        cls.app = app
        app.CONF_DIR.mkdir(parents=True, exist_ok=True)
        cls.saved = (app.TOKENS, app._users)
        app.TOKENS = tokens_mod.TokenStore(app.CONF_DIR / "tokens.json", persist=False)
        users = {}
        for name, role in (("admin", "admin"), ("pat", "user")):
            salt = os.urandom(16)
            users[name] = {"salt": salt.hex(), "hash": app._hash(f"{name}-password", salt), "role": role, "created": 0}
        app._users = users

    @classmethod
    def tearDownClass(cls):
        cls.app.TOKENS, cls.app._users = cls.saved
        if cls.dir:
            shutil.rmtree(cls.dir, ignore_errors=True)

    def serve(self) -> Installer:
        app = self.app
        ins = Installer(self.eng)
        ins.storage.touch = lambda: None
        self.eng.pictures_status = lambda log=False: {"enabled": False}
        upd = types.SimpleNamespace(info=lambda: {"available": False, "latest": None, "auto_install": False})
        handler = type("Handler", (app.Handler,), {"engine": self.eng, "installer": ins, "updater": upd,
                                                   "log_message": lambda self, *a: None})
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_address[1]
        self.admin = "swapper_session=" + app.make_session("admin")
        self.user = "swapper_session=" + app.make_session("pat")
        return ins

    def call(self, path, body=None, cookie=None, headers=None, raw=False):
        h = {"X-Swapper": "1", "Content-Type": "application/json", **(headers or {})}
        if cookie:
            h["Cookie"] = cookie
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=h,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with NO_PROXY.open(req, timeout=20) as r:
                data = r.read()
                return r.status, data if raw else json.loads(data or b"{}"), r.headers
        except urllib.error.HTTPError as e:
            with e:
                data = e.read()
                return e.code, data if raw else json.loads(data or b"{}"), e.headers

    def test_start_make_a_picture_and_the_status_block(self):
        self.make(available=20.0)
        self.serve()
        self.mark(self.img, "zimage")
        self.mark(self.vid, "wan")
        code, body, _ = self.call("/api/media/start", {"section": "images", "key": "zimage"}, cookie=self.user)
        self.assertEqual((code, body["reason"]), (409, "no_room"))
        self.assertNotIn("instead", body)
        code, body, _ = self.call("/api/media/start", {"section": "videos", "key": "wan"}, cookie=self.user)
        self.assertEqual((code, body["reason"], body["instead"]), (409, "no_room", True))
        self.assertEqual(self.call("/api/media/start", {"key": "zimage"}, cookie=self.user)[0], 400)
        self.assertEqual(self.call("/api/media/start", {"section": "images", "key": "nope"}, cookie=self.user)[0], 400)
        self.assertEqual(self.call("/api/media/start", {"section": "images", "key": "zimage"})[0], 401)
        self.mem["available"] = 100.0
        self.up.models = ["z-image-turbo"]
        code, body, _ = self.call("/api/media/start", {"section": "images", "key": "zimage"}, cookie=self.user)
        self.assertEqual((code, body["ok"], body["running"], body["ready"]), (200, True, "zimage", True))
        self.assertEqual(self.img._state()["history"][-1]["by"], "pat on the page")
        code, body, _ = self.call("/api/media/generate", {"section": "images", "prompt": "a red fox", "seed": 2},
                                  cookie=self.user)
        self.assertEqual((code, body["image"][:22], body["seed"]), (200, "data:image/png;base64,", 2))
        self.assertEqual(self.call("/api/media/generate", {"section": "images", "prompt": ""}, cookie=self.user)[0], 400)
        self.up.image_error = (500, {"detail": "boom"})
        code, body, _ = self.call("/api/media/generate", {"section": "images", "prompt": "x"}, cookie=self.user)
        self.assertEqual((code, body["reason"]), (502, "upstream"))
        code, st, _ = self.call("/api/status", cookie=self.user)
        self.assertEqual(code, 200)
        image = st["media"]["image"]
        self.assertEqual((image["key"], image["kind"], image["ready"], image["model"], image["url"]),
                         ("zimage", "openai-images", True, "z-image-turbo", f"http://127.0.0.1:{self.up.port}/v1"))
        self.assertIsNone(st["media"]["video"])
        self.vid.for_vision = lambda: 1 / 0             # a broken tab never breaks the status
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code, st, _ = self.call("/api/status", cookie=self.user)
        self.assertEqual((code, st["media"]["video"], st["media"]["image"]["key"]), (200, None, "zimage"))
        self.assertIn("videos status failed: ZeroDivisionError", err.getvalue())
        code, ov, _ = self.call("/api/media", cookie=self.user)
        self.assertEqual((code, ov["images"]["running"]), (200, "zimage"))
        code, body, _ = self.call("/api/media/stop", {"section": "images"}, cookie=self.user)
        self.assertEqual((code, body["running"]), (200, None))

    def test_a_video_and_its_file_from_this_origin(self):
        self.make()
        self.serve()
        self.mark(self.vid, "wan")
        self.up.models = ["wan22-ti2v"]
        self.vid.start("wan")
        self.up.states = [{"id": "video_7f3a", "status": "completed", "progress": 100}]
        picture = "data:image/png;base64," + "A" * 200_000        # more than the 64 KiB other requests may carry
        code, body, _ = self.call("/api/media/generate", {"section": "videos", "prompt": "waves", "image": picture},
                                  cookie=self.user)
        self.assertEqual(code, 202, body)
        jid = body["id"]
        self.assertTrue(wait_for(lambda: self.call(f"/api/media/jobs/{jid}", cookie=self.user)[1]["state"] == "done"))
        code, data, headers = self.call(f"/api/media/jobs/{jid}/content", cookie=self.user, raw=True)
        self.assertEqual((code, data), (200, self.up.content))
        self.assertEqual(headers["Content-Type"], "video/mp4")
        self.assertEqual(headers["Content-Disposition"], f'inline; filename="video-{jid}.mp4"')
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(self.call(f"/api/media/jobs/{jid}/content", raw=True)[0], 401)
        self.assertEqual(self.call("/api/media/jobs/0123456789ab", cookie=self.user)[0], 404)
        self.assertEqual(self.call("/api/media/jobs/0123456789ab/content", cookie=self.user)[0], 404)
        self.assertEqual(self.call("/api/media/jobs/../../state.json", cookie=self.user)[0], 404)
        # a body over 32 MiB is refused before it's read
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("POST", "/api/media/generate")
            for k, v in (("X-Swapper", "1"), ("Cookie", self.user), ("Content-Type", "application/json"),
                         ("Content-Length", str(self.app.MEDIA_BODY_MAX + 1))):
                conn.putheader(k, v)
            conn.endheaders()
            self.assertEqual(conn.getresponse().status, 413)
        finally:
            conn.close()

    def test_install_and_remove_are_for_admins_on_the_page(self):
        self.make()
        ins = self.serve()
        token, _ = self.app.TOKENS.create("admin", "Vision Server")
        bearer = {"Authorization": f"Bearer {token}"}
        for path in ("/api/media/install", "/api/media/remove"):
            self.assertEqual(self.call(path, {"section": "images", "key": "zimage"}, headers=bearer)[0], 403)
            self.assertEqual(self.call(path, {"section": "images", "key": "zimage"}, cookie=self.user)[0], 403)
        self.assertEqual(self.call("/api/media", headers=bearer)[0], 200, "an app connection reads the tabs")
        code, body, _ = self.call("/api/media/install", {"section": "images", "key": "h3-image"}, cookie=self.admin)
        self.assertEqual((code, body["reason"], body["license"]["ack"]), (400, "license", True))
        code, body, _ = self.call("/api/media/install", {"section": "images", "key": "h3-image", "accept_license": "yes"},
                                  cookie=self.admin)
        self.assertEqual((code, body["reason"]), (400, "license"), "only true accepts it")
        self.assertEqual(self.call("/api/media/install", {"section": "images", "key": "nope"}, cookie=self.admin)[0], 400)
        self.assertEqual(self.call("/api/media/install", {"key": "zimage"}, cookie=self.admin)[0], 400)
        ins.check = lambda req: {"present": True, "detail": "26.1.0"}
        ins._step_docker_pull = lambda job, e, step: self.box.images.add(step["image"])
        ins._step_hf_snapshot = lambda job, e, step: None
        self.eng.hf_status = lambda repo, revision=None, home=None, include=None: {"present": True, "complete": True,
                                                                                  "detail": ""}
        code, body, _ = self.call("/api/media/install", {"section": "images", "key": "h3-image", "accept_license": True},
                                  cookie=self.admin)
        self.assertEqual((code, body["job"]["target"]), (202, "media-install:images:h3-image"))
        self.assertEqual(wait_job(ins.job, ins._lock).state, "done", ins.job.error)
        self.assertEqual(self.img._state()["license"]["h3-image"]["by"], "admin")
        # running it instead of the chat model: anyone signed in, as a switch is
        model = self.chat()
        self.up.models = ["minimax-h3-image"]
        code, body, _ = self.call("/api/media/instead", {"section": "images", "key": "h3-image"}, headers=bearer)
        self.assertEqual((code, body["job"]["target"], body["job"]["kind"]), (202, "media:images:h3-image", "media"))
        self.assertEqual(wait_job(self.eng.job, self.eng._swap_lock).state, "done", self.eng.job.error)
        self.assertIn(("stop", model), self.calls)
        code, body, _ = self.call("/api/media/instead", {"section": "images", "key": "zimage"}, cookie=self.user)
        self.assertEqual(code, 400, "zimage runs beside the chat model")
        code, body, _ = self.call("/api/media/remove", {"section": "images", "key": "h3-image"}, cookie=self.admin)
        self.assertEqual((code, body["job"]["target"]), (202, "media-remove:images:h3-image"))
        self.assertEqual(wait_job(ins.job, ins._lock).state, "done", ins.job.error)


# ─────────────────────────────── the routes in the demo ───────────────────────────────

class MediaApiTests(unittest.TestCase):
    """/api/media as the page and Vision Server call it, in the demo (SWAPPER_DEMO=1): with whatever picture and video
    models the catalog has (none, until they're added)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="swapper-media-api-"))
        cls.port = free_port()
        env = {**os.environ, "SWAPPER_DEMO": "1", "SWAPPER_DEMO_HTTP": "1", "SWAPPER_BIND": "127.0.0.1",
               "SWAPPER_PORT": str(cls.port), "SWAPPER_CONF": str(cls.tmp / "conf"),
               "SWAPPER_STATE": str(cls.tmp / "state")}
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "swapper" / "app.py")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = f"http://127.0.0.1:{cls.port}"
        for _ in range(150):
            try:
                NO_PROXY.open(cls.base + "/api/session", timeout=1).close()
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
            with NO_PROXY.open(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}"), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}"), e.headers

    def test_the_tabs_in_the_demo(self):
        code, _, headers = self.call("/api/login", {"username": "admin", "password": "admin"})
        self.assertEqual(code, 200)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        st = self.call("/api/status", cookie=cookie)[1]
        code, ov, _ = self.call("/api/media", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertEqual(set(ov), {"images", "videos", "music", "threed", "memory"})
        self.assertEqual((ov["images"]["port"], ov["videos"]["port"], ov["music"]["port"], ov["threed"]["port"]),
                         (8898, 8899, 8897, 8896))
        self.assertEqual((ov["images"]["url"], ov["videos"]["url"]),
                         ("http://127.0.0.1:8898/v1", "http://127.0.0.1:8899/v1"))
        # the memory the tabs count is the status's: what the demo runs leaves of its box, so its bar isn't scaled down
        self.assertEqual((ov["memory"]["available_gib"], ov["memory"]["total_gib"]),
                         (st["memory_use"]["available_gib"], st["memory_use"]["total_gib"]))
        self.assertFalse(st["memory_use"]["capped"])
        media = st["media"]
        self.assertEqual(set(media), {"image", "video", "music", "threed"})
        for role, v in media.items():
            if v is not None:
                for f in ("key", "title", "kind", "url", "model", "ready", "state", "detail", "api_key", "defaults"):
                    self.assertIn(f, v, f"{role} lacks {f}")
        running = ov["images"]["running"]
        code, body, _ = self.call("/api/media/generate", {"section": "images", "prompt": "a red fox", "size": "512x512"},
                                  cookie=cookie)
        if running:            # the catalog has picture models: the demo runs one
            self.assertEqual(code, 200, body)
            self.assertTrue(body["image"].startswith("data:image/png;base64,"))
            self.assertEqual((media["image"]["key"], media["image"]["ready"]), (running, True))
        else:
            self.assertEqual((code, body["reason"]), (409, "not_running"))
            self.assertIsNone(media["image"])
        code, body, _ = self.call("/api/media/generate", {"section": "videos", "prompt": "x"}, cookie=cookie)
        self.assertEqual((code, body["reason"]), (409, "demo"))
        self.assertEqual(self.call("/api/media/start", {"section": "images", "key": "nope"}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/media/start", {"key": "x"}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/media/install", {"section": "videos", "key": "nope"}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/media/jobs/0123456789ab", cookie=cookie)[0], 404)
        code, made, _ = self.call("/api/tokens/create", {"label": "Vision Server"}, cookie=cookie)
        self.assertEqual(code, 201, made)
        bearer = {"Authorization": f"Bearer {made['token']}"}
        self.assertEqual(self.call("/api/media", headers=bearer)[0], 200)
        self.assertIn("media", self.call("/api/status", headers=bearer)[1])
        for path in ("/api/media/install", "/api/media/remove"):
            self.assertEqual(self.call(path, {"section": "images", "key": "x"}, headers=bearer)[0], 403)
        self.assertEqual(self.call("/api/media/stop", {"section": "videos"}, headers=bearer)[0], 200)


if __name__ == "__main__":
    unittest.main()
