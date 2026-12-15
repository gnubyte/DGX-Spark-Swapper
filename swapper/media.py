"""The Images, Video and Music tabs: picture, video and music models the Swapper installs, and starts as their own
servers.

They are sidecars, like the voice NIM: never in the model list, never on the chat model's port (8888) and never behind
the HTTPS front. Each section runs one server at a time, on 127.0.0.1 only: pictures on port 8898, videos on 8899 and
music on 8897, so Vision Server's URL never changes. The container or unit is called after the section (swapper-media-images,
swapper-media-videos): starting another model of the same section stops the one before.

Two kinds of server:

- "docker" (DGX Spark): vLLM-Omni in a container, started the way the voice NIM is: published on 127.0.0.1 only,
  `--restart no`, made afresh when its arguments change and otherwise only started again.
- "sdcpp" (Strix Halo, Linux and the Windows edition): stable-diffusion.cpp's sd-server (the "sdcpp" action on the
  Provisioning tab), with model files downloaded like a llama.cpp card's. It runs as a sandboxed systemd unit on
  Linux and as a plain process on Windows, like llama-server does.

And three ways to run one (an entry's "mode"):

- "beside" the chat model, when there's memory for both. A model switch pauses it (before the new model loads) and
  starts it again afterwards if there's still room; a picture or video problem never fails or holds up a switch.
- "instead" of it: an engine job like a switch stops the chat model (and the voice NIM and the other section's
  server), waits for the memory and starts this one. Switching back is a normal switch to the chat model, whose
  pause hook stops it; a failed or cancelled start brings the chat model back.
- "either": beside when it fits, otherwise the page offers to run it instead.

Music (DGX Spark only) is made by vLLM-Omni's audio endpoints (/v1/audio/speech for MiniMax Music 3 and YuE2,
/v1/audio/generate for Stable Audio) or by ACE-Step 1.5's own API server (/release_task, /query_result, /v1/audio), built
on the box: an entry's "api" says which. A song is a job, like a video: followed in the background, its file kept.

The servers' state is kept in state.json under "images", "videos" and "music". Nothing here asks docker, systemd or the
network unless something was started here, so a box with no picture or video model never shells out for them.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import re
import shutil
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from pathlib import Path, PurePath, PurePosixPath

import engine as engine_mod
import fetch
import hardware
import winplat

SECTIONS = ("images", "videos", "music", "threed")
PORTS = {"images": 8898, "videos": 8899, "music": 8897, "threed": 8896}
ROLE = {"images": "image", "videos": "video", "music": "music", "threed": "threed"}   # /api/status "media" names
TAB = {"images": "Images", "videos": "Video", "music": "Music", "threed": "3D"}    # the page's tabs
NOUN = {"images": "picture model", "videos": "video model", "music": "music model", "threed": "3D model"}
# 3D (DGX Spark): Sandflow's Dust models write a Sand3D program (a vision-language model on vLLM), and the Swapper runs
# it in a throwaway executor container — Blender's bpy has no Linux Arm build, so that container is x86-64 under QEMU
DUST_SYSTEM = "You are a Sandflow 3D model."
DUST_TEMPERATURES = (0.0, 0.2, 0.6)  # the card: greedy first; a program that doesn't run is retried warmer
DUST_EXEC_TIMEOUT_S = 900           # one program in the executor (Blender under QEMU is a few times slower)
DUST_DRIVER = (
    "import json, sys\n"
    "sys.path.insert(0, '/opt/comfyui-dust')\n"
    "from execute import execute\n"
    "req = json.load(open('/work/job.json'))\n"
    "r = execute(open('/work/program.py').read(), form=req.get('form', 'auto'), timeout=req.get('timeout', 600),\n"
    "            memory_mb=6144, python=sys.executable)\n"
    "if r.ok and r.glb:\n"
    "    open('/work/mesh.glb', 'wb').write(r.glb)\n"
    "json.dump({'ok': bool(r.ok and r.glb), 'status': r.status, 'error': r.error, 'log': (r.log or '')[-4000:]},\n"
    "          open('/work/result.json', 'w'))\n")
MUSIC_APIS = ("vllm-omni-speech", "vllm-omni-generate", "acestep")
MUSIC_TIMEOUT_S = 3600              # a song: MiniMax Music 3 runs ~5x real time on a Spark, so a 6-minute one ~30 min
MUSIC_MAX_S = 600                   # the longest song any card makes (ACE-Step 1.5: 10 minutes)
_AUDIO_EXT = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/mpeg": "mp3", "audio/flac": "flac",
              "audio/ogg": "ogg", "audio/opus": "opus"}
KINDS = ("docker", "sdcpp")
MODES = ("beside", "instead", "either")
# Kept free beside everything else: the chat model's watchdog stops it below 6 GiB available, and running out of
# memory freezes the box.
MARGIN_GIB = 4
SD_SERVED = "sd-cpp-local"          # the id sd-server lists on /v1/models once its model is configured
IMAGE_TIMEOUT_S = 900               # a picture: 15 minutes at most
VIDEO_TIMEOUT_S = 4 * 3600          # a video: the full MiniMax H3 can take most of an hour on a Strix Halo
POLL_S = 3.0                        # how often a video job is asked how it's doing
MAX_JOBS = 20                       # video jobs kept (with their files); the oldest finished go first
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 127.0.0.1 never goes through a proxy
STEP_LABELS = {"requires": "Checking what it needs", "pull": "Downloading the container",
               "fetch": "Downloading the model from Hugging Face", "check": "Checking it's ready",
               "remove": "Removing it", "prepare": "Getting ready",
               "stop": "Stopping the chat model and what runs beside it", "memory": "Waiting for memory to free up",
               "start": "Starting it", "ready": "Loading the model"}
_SIZE = re.compile(r"^(\d{2,4})x(\d{2,4})$")
_FILE_SLOT = re.compile(r"\{\{FILE:(\d+)\}\}")
_IMAGE_URL_HEADS = ("data:image/png;base64", "data:image/jpeg;base64", "data:image/webp;base64")
MAX_IMAGE_URL = 24 * 2 ** 20        # a picture to start a video from, as a data URL
_VIDEO_EXT = {"video/mp4": "mp4", "video/webm": "webm", "image/webp": "webp", "video/x-msvideo": "avi"}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def sh(*args, **kwargs):
    """engine.sh, looked up when called (tests replace this or engine's)."""
    return engine_mod.sh(*args, **kwargs)


def meminfo(engine=None) -> dict:
    """The box's memory. The demo has none to read: it's what `engine`'s tenants leave (engine.demo_meminfo), the
    figure the demo's status shows."""
    if engine_mod.DEMO:
        return engine_mod.demo_meminfo(engine)
    return engine_mod.meminfo()


def gpu_memory() -> dict | None:
    """How much memory the AMD GPU may use (Strix Halo and the Windows edition), or None if unknown."""
    if engine_mod.DEMO:
        return {"vram_gib": 0.5, "gtt_gib": 108.0, "total_gib": 108.5}
    return hardware.amd_gpu_memory()


class MediaError(engine_mod.SwapFailed):
    """A picture or video step that can't go ahead, said in words. `reason` tells the page what way out to offer:
    no_room (with `instead` when the model can run instead of the chat model), busy, not_installed, not_running,
    starting, license (with the `license` to accept), hf_token, upstream (the server failed the request)."""

    def __init__(self, msg: str, reason: str = "failed", instead: bool = False, license: dict | None = None,
                 offload: list | None = None):
        super().__init__(msg)
        self.reason = reason
        self.instead = instead
        self.license = license
        self.offload = offload      # no_room: the other tabs' servers whose unloading would make room


def _size(text: str) -> tuple[int, int]:
    m = _SIZE.match(str(text or "").strip())
    if not m or not all(64 <= int(v) <= 4096 for v in m.groups()):
        raise ValueError("Give the size as WIDTHxHEIGHT, such as 1024x1024.")
    return int(m.group(1)), int(m.group(2))


def _whole(value, default: int, low: int, high: int, what: str) -> int:
    if value in (None, ""):
        return int(default)
    if isinstance(value, bool):
        raise ValueError(f"{what} is a whole number.")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what} is a whole number.") from None
    if not low <= n <= high:
        raise ValueError(f"{what} goes from {low} to {high}.")
    return n


def _json_of(raw: bytes) -> dict:
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def _why(raw: bytes, code) -> str:
    """The error a server sent back, in one line (vLLM-Omni's and sd-server's shapes, or FastAPI's "detail")."""
    d = _json_of(raw)
    err = d.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("code")
    else:
        msg = err or d.get("detail") or d.get("message") or d.get("code")
    if not msg:
        msg = (raw or b"").decode("utf-8", "replace").strip()[:300]
    return f"{msg} (HTTP {code})" if code else str(msg or "no answer")


def _multipart(fields: dict) -> tuple[bytes, str]:
    """A multipart/form-data body of plain fields (what vLLM-Omni's /v1/videos takes)."""
    boundary = "swapper-" + uuid.uuid4().hex
    out = []
    for name, value in fields.items():
        if value is None:
            continue
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
                   + str(value).encode() + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def _request_fields(request, frames: int, fps: int, image: bool) -> dict:
    """A vLLM-Omni video card's defaults.request (what its server needs on every request, such as MiniMax H3's
    aspect_ratio, flow_shift and extra_params) as form fields. Objects, lists and true/false go as JSON: a form field
    is text, and str() would spell them the Python way. extra_params' duration follows the clip asked for, and a
    video that starts from a picture never asks for text-to-video (t2va): the server works the task out itself."""
    if not isinstance(request, dict):
        return {}
    req = json.loads(json.dumps(request))          # a copy: the catalog's own stays as it is
    extra = req.get("extra_params")
    if isinstance(extra, dict):
        if "duration" in extra:
            extra["duration"] = round(frames / fps, 3)
        if image and extra.get("task") == "t2va":
            del extra["task"]
        if not extra:
            del req["extra_params"]
    return {k: json.dumps(v) if isinstance(v, (dict, list, bool)) else v for k, v in req.items() if v is not None}


def _image_type(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def demo_png(prompt: str, seed: int, size: str) -> str:
    """The demo's stand-in picture: a soft gradient whose colours come from the prompt and seed, in the asked-for
    shape (at most 128 pixels a side), as a data URL."""
    w, h = _size(size)
    scale = 128 / max(w, h)
    pw, ph = max(8, round(w * scale)), max(8, round(h * scale))
    digest = hashlib.sha256(f"{prompt}|{seed}".encode()).digest()
    a, b = digest[:3], digest[3:6]
    rows = []
    for y in range(ph):
        row = bytearray(b"\x00")                  # PNG filter type 0 for each row
        for x in range(pw):
            t = (x / max(pw - 1, 1) + y / max(ph - 1, 1)) / 2
            row += bytes(int(a[i] * (1 - t) + b[i] * t) for i in range(3))
        rows.append(bytes(row))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", pw, ph, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode()


def _frames(seconds: float, fps: int, family: str) -> int:
    """Frames for `seconds` at `fps`, rounded up to what the model family generates: MiniMax H3 17n+5, LTX 8n+1, and
    Wan, HunyuanVideo and the rest 4n+1 (sd-server rounds the same way; vLLM-Omni wants it done for it)."""
    n = max(1, int(round(seconds * fps)))
    fam = (family or "").lower()
    step, extra = (17, 5) if "minimax" in fam else (8, 1) if "ltx" in fam else (4, 1)
    if n <= extra:
        return extra
    return extra + -(-(n - extra) // step) * step


class Media:
    """One section (pictures or videos) of the Images and Video tabs: its catalog entries, its one server, and its
    video jobs."""

    def __init__(self, engine, section: str):
        if section not in SECTIONS:
            raise ValueError(f"unknown section {section!r}")
        self.engine = engine
        self.section = section
        self.port = PORTS[section]
        self.unit = f"swapper-media-{section}"     # the container's (or unit's, or process's) name
        self.tab = TAB[section]
        self.noun = NOUN[section]
        self._lock = threading.RLock()
        self._probe: tuple[float, float | None, dict] | None = None     # (when, started at, server())
        self._health: tuple[float, float | None, bool] | None = None    # (when, started at, ready())
        self._installing: str | None = None
        self._jobs: dict[str, dict] = {}
        self._jobs_lock = threading.Lock()
        self._purged = False

    # ── the catalog ──
    @property
    def entries(self) -> dict:
        return self.engine.cfg.get(self.section) or {}

    def entry(self, key: str) -> dict:
        e = self.entries.get(key)
        if not isinstance(e, dict):
            raise ValueError(f"Unknown {self.noun}.")
        return e

    def _ordered(self) -> list[tuple[str, dict]]:
        return sorted(((k, e) for k, e in self.entries.items() if isinstance(e, dict)),
                      key=lambda kv: (kv[1].get("order", 99), kv[0]))

    def _title(self, key: str | None) -> str:
        return (self.entries.get(key) or {}).get("title") or str(key or "")

    @staticmethod
    def served_id(e: dict) -> str:
        return str(e.get("served_id") or e["key"])

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def api_url(self) -> str:
        return self.url() + "/v1"

    def contract(self, e: dict) -> str:
        """What Vision Server is told the server speaks: both engines answer the OpenAI Images API; their video APIs
        differ (vLLM-Omni's /v1/videos, sd-server's /sdcpp/v1/vid_gen jobs)."""
        if self.section == "images":
            return "openai-images"
        if self.section == "music":
            return e.get("api") if e.get("api") in MUSIC_APIS else "vllm-omni-speech"
        if self.section == "threed":
            return "dust-sand3d"
        return "sdcpp-videos" if e.get("kind") == "sdcpp" else "vllm-omni-videos"

    def _others(self) -> list:
        """The other sections' servers (their memory counts against this one's room)."""
        return [m for m in (getattr(self.engine, s, None) for s in SECTIONS if s != self.section) if m is not None]

    # ── state.json ──
    def _state(self) -> dict:
        st = self.engine.load_state().get(self.section)
        if st is None and engine_mod.DEMO:
            return self._demo_state()
        return st if isinstance(st, dict) else {}

    def _update(self, **kv) -> dict:
        def fn(v):
            base = v if isinstance(v, dict) else (self._demo_state() if engine_mod.DEMO else {})
            return {**base, **kv}
        return self.engine.update_state(self.section, fn)

    def _demo_state(self) -> dict:
        """What the demo starts with: the section's first two models installed, and the first picture model that runs
        beside the chat model running, so the page has something to show."""
        keys = [k for k, _ in self._ordered()]
        st: dict = {"installed": {k: _now_iso() for k in keys[:2]}}
        beside = next((k for k in keys[:2] if self.entries[k].get("mode", "beside") != "instead"), None)
        if self.section == "images" and beside:
            st["on"] = beside
            st["started"] = {"key": beside, "kind": self.entries[beside].get("kind"), "runner": "demo",
                             "at": time.time()}
        return st

    def _marks(self) -> dict:
        marks = self._state().get("installed")
        return marks if isinstance(marks, dict) else {}

    def _history(self, what: str, key: str, by: str) -> list:
        return (list(self._state().get("history") or []) + [
            {"at": time.time(), "what": what, "key": key, "by": by}])[-20:]

    # ── vLLM-Omni containers (DGX Spark) ──
    def docker_args(self, e: dict) -> list[str]:
        """`docker run` arguments after the name and labels: the engines' phone-home switched off, then the entry's
        own with {{PORT}} and {{SERVED_ID}} filled in ({{API_KEY}} and {{HOME}} come from the site config). Docker
        doesn't bring it back after a reboot (`--restart no`): the Swapper starts it after the chat model."""
        fill = {"{{PORT}}": str(self.port), "{{SERVED_ID}}": self.served_id(e)}
        run = []
        for a in e.get("docker_run") or []:
            a = str(a)
            for k, v in fill.items():
                a = a.replace(k, v)
            run.append(a)
        if "--restart" not in run and not any(a.startswith("--restart=") for a in run):
            run = ["--restart", "no", *run]
        for flag, value in zip(run, run[1:] + [""]):
            published = value if flag in ("-p", "--publish") else \
                flag.split("=", 1)[1] if flag.startswith("--publish=") else None
            if published is not None and not published.startswith("127.0.0.1:"):
                raise MediaError(f"{e.get('title', e['key'])} would publish its port beyond this box ({published}); "
                                 "the catalog entry must publish on 127.0.0.1 only.")
            if flag in ("-P", "--publish-all"):
                published = "every port it exposes"
                raise MediaError(f"{e.get('title', e['key'])} would publish its port beyond this box ({published}); "
                                 "the catalog entry must publish on 127.0.0.1 only.")
            if flag in ("--network", "--net") and value == "host" or flag in ("--network=host", "--net=host"):
                raise MediaError(f"{e.get('title', e['key'])} would share the box's network; the catalog entry must "
                                 "publish its port on 127.0.0.1 instead.")
        return [a for k, v in engine_mod.PRIVACY_ENV.items() for a in ("-e", f"{k}={v}")] + run

    def args_hash(self, e: dict) -> str:
        return hashlib.sha256(json.dumps([e["key"], self.docker_args(e)]).encode()).hexdigest()[:16]

    def inspect(self) -> dict:
        """docker's view of the section's container: {"status": running, exited, created … or absent, "label": its
        swapper.args label, "key": the entry it was made for}."""
        rc, out = sh(["docker", "inspect", "-f", '{{.State.Status}}|{{index .Config.Labels "swapper.args"}}|'
                      '{{index .Config.Labels "swapper.media"}}', self.unit], timeout=15)
        if rc != 0:
            return {"status": "absent", "label": "", "key": ""}
        status, _, rest = out.strip().partition("|")
        label, _, key = rest.partition("|")
        return {"status": status or "unknown", "label": "" if label == "<no value>" else label,
                "key": "" if key == "<no value>" else key}

    # ── stable-diffusion.cpp's sd-server (Strix Halo, Linux and Windows) ──
    def sd_server(self) -> Path | None:
        if engine_mod.DEMO:
            return Path("sd-server")    # the demo's Provisioning tab shows it installed, and the demo runs nothing
        p = Path((self.engine.load_state().get("sdcpp") or {}).get("bin") or "/nonexistent")
        return p if p.is_file() else None

    def output_dir(self, runner: str) -> PurePath:
        """Where sd-server may write (its DGL scripts and previews; pictures and videos come back over HTTP). The
        sandboxed unit's system is read-only, so there it's a cache directory systemd makes for it."""
        if runner == "process":
            return self.engine.runtime_dir / "media" / self.section
        return PurePosixPath("/var/cache") / f"spark-swapper-media-{self.section}"

    def sd_argv(self, e: dict, runner: str) -> list[str]:
        exe = self.sd_server()
        if not exe:
            raise MediaError("stable-diffusion.cpp isn't installed. Install it on the Provisioning tab, then start "
                             "this again.", reason="not_installed")
        files = e.get("files") or []
        missing = [f["path"] for f in files if not self.engine.file_verified(f["repo"], f["path"])]
        if missing:
            raise MediaError(f"{e['title']} isn't downloaded yet ({len(missing)} file(s) missing). Install it on the "
                             f"{self.tab} tab.", reason="not_installed")

        def file_n(m: re.Match) -> str:
            i = int(m.group(1))
            if i >= len(files):
                raise MediaError(f"{e['title']}'s catalog entry names file {i}, which it doesn't list.")
            return str(self.engine.local_file(files[i]["repo"], files[i]["path"]))

        args = []
        for a in e.get("args") or []:
            a = str(a).replace("{{PORT}}", str(self.port)).replace("{{SERVED_ID}}", self.served_id(e))
            args.append(_FILE_SLOT.sub(file_n, a))
        key = ["--api-key", self.engine.key] if self.engine.key else []
        return [str(exe), "--listen-ip", "127.0.0.1", "--listen-port", str(self.port), *key,
                "--output-dir", str(self.output_dir(runner)), *args]

    # ── the server running here ──
    def _started(self) -> dict | None:
        rec = self._state().get("started")
        return rec if isinstance(rec, dict) and rec.get("key") else None

    def server(self, fresh: bool = False) -> dict | None:
        """The server started here: {"key", "kind", "runner", "at", "alive"}, or None when nothing was. Only then
        docker or systemd is asked whether it still runs (the answer is kept for 3 s)."""
        rec = self._started()
        if not rec:
            return None
        now = time.time()
        hit = self._probe
        if hit and not fresh and now - hit[0] < 3 and hit[1] == rec.get("at"):
            return hit[2]
        out = {**rec, "alive": self._alive(rec)}
        self._probe = (now, rec.get("at"), out)
        return out

    def _alive(self, rec: dict) -> bool:
        runner = rec.get("runner")
        if engine_mod.DEMO or runner == "demo":
            return engine_mod.DEMO
        if runner == "docker":
            return self.inspect()["status"] in ("running", "restarting")
        if runner == "process":
            return self.unit in self.engine.procs.active()
        rc, out = sh(["systemctl", "is-active", self.unit], timeout=10)
        return out.strip() in ("active", "activating", "reloading")

    def ready(self, fresh: bool = False) -> bool:
        """Whether the server here answers with its model (GET /v1/models, with the API key, lists it; vLLM-Omni's
        /health first). Kept for 5 s."""
        srv = self.server(fresh)
        if not srv or not srv["alive"]:
            return False
        if engine_mod.DEMO:
            return True
        now = time.time()
        hit = self._health
        if hit and not fresh and now - hit[0] < 5 and hit[1] == srv.get("at"):
            return hit[2]
        e = self.entries.get(srv["key"]) or {"key": srv["key"]}
        ok = True
        if srv.get("kind") == "docker":
            ok = self._request("GET", e.get("health") or "/health", timeout=3)[0] == 200
        if ok and e.get("ready_models") is not False:   # ACE-Step's /v1/models isn't OpenAI's: its /health is enough
            code, raw = self._request("GET", "/v1/models", timeout=3)
            ids = [m.get("id") for m in _json_of(raw).get("data") or [] if isinstance(m, dict)]
            ok = code == 200 and (SD_SERVED if srv.get("kind") == "sdcpp" else self.served_id(e)) in ids
        self._health = (now, srv.get("at"), ok)
        return ok

    def _request(self, method: str, path: str, data: bytes | None = None, headers: dict | None = None,
                 timeout: float = 5.0) -> tuple[int | None, bytes]:
        """(HTTP status or None when nothing answered, body) of a call to the server here, with the API key."""
        req = urllib.request.Request(self.url() + path, data=data, method=method,
                                     headers={"Authorization": f"Bearer {self.engine.key}", **(headers or {})})
        try:
            with NO_PROXY.open(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as err:
            with err:
                try:
                    return err.code, err.read()
                except OSError:
                    return err.code, b""
        except (OSError, ValueError):
            return None, b""

    def switching(self) -> bool:
        """A model switch, restart or run-instead job is running."""
        job = self.engine.job
        return bool(job and job.state == "running")

    def logs(self, lines: int = 40) -> list[str]:
        rec = self._started()
        if not rec or engine_mod.DEMO:
            return []
        runner = rec.get("runner")
        if runner == "process":
            return [engine_mod.ANSI.sub("", ln) for ln in self.engine.procs.log_lines(self.unit)][-lines:]
        if runner == "docker":
            rc, out = sh(["docker", "logs", "--tail", str(lines), self.unit], timeout=20)
        else:
            rc, out = sh(["journalctl", "-u", self.unit, "-n", str(lines), "-o", "cat", "--no-pager"], timeout=15)
        return [engine_mod.ANSI.sub("", ln) for ln in out.splitlines()][-lines:] if rc == 0 else []

    # ── memory ──
    def _voice_loading(self) -> float:
        """The voice NIM's memory while it loads: it was just started and doesn't hold all of it yet."""
        voice = getattr(self.engine, "voice", None)
        if voice is None:
            return 0.0
        try:
            st = voice._state()
            key = voice.chosen().get("speak")
            e = voice.entries.get(key) if key else None
            if st.get("paused") or not e or e.get("kind") != "nim" or not (st.get("installed") or {}).get(key):
                return 0.0
            if voice.container(e)[0] not in ("running", "restarting") or voice.nim_ready(e):
                return 0.0
            return float(e.get("need_gib", 18))
        except Exception:  # noqa: BLE001 — a guess at memory never stops a start
            return 0.0

    def gpu_held(self) -> float:
        """GPU memory the server here takes (its catalog figure), while one runs."""
        srv = self.server()
        if not srv or not srv["alive"]:
            return 0.0
        e = self.entries.get(srv["key"]) or {}
        return float(e.get("gpu_gib") or e.get("need_gib") or 0)

    def _serving(self) -> dict | None:
        """The chat model serving (or loading) now."""
        try:
            st = self.engine.status()
        except Exception:  # noqa: BLE001
            return None
        key = st.get("active") or st.get("loading")
        return self.engine.models.get(key) if key else None

    def budget(self) -> dict:
        """What there is to start a server with now. "reserve" is memory that something just started will still take
        (the reported memory lags while a server loads): the other section's server or the voice NIM. On a Strix
        Halo (and the Windows edition) the GPU's own budget counts too: what the chat model and the other section's
        server take of it."""
        mem = meminfo(self.engine)
        out = {"available": float(mem.get("available") or 0), "total": float(mem.get("total") or 0),
               "reserve": self._voice_loading(), "gpu_total": None, "gpu_used": 0.0}
        others = self._others()
        for other in others:
            try:
                srv = other.server()
                if srv and srv["alive"] and not other.ready():
                    out["reserve"] += float((other.entries.get(srv["key"]) or {}).get("need_gib") or 0)
            except Exception:  # noqa: BLE001
                pass
        if self.engine.platform == hardware.AMD_STRIX_HALO:
            try:
                gpu = gpu_memory()
            except Exception:  # noqa: BLE001
                gpu = None
            if gpu and gpu.get("total_gib"):
                serving = self._serving()
                out["gpu_total"] = float(gpu["total_gib"])
                out["gpu_used"] = float((serving or {}).get("gpu_gib") or 0) + sum(o.gpu_held() for o in others)
        return out

    def room(self, e: dict, budget: dict | None = None, replacing: dict | None = None) -> tuple[bool, str]:
        """(whether `e` can start beside what runs now, and why not). `replacing` is the server running here, which
        is stopped first: what it holds comes back once it was ready (a loading one holds part of it)."""
        b = budget or self.budget()
        need = float(e.get("need_gib") or 0)
        freed = 0.0
        if replacing and replacing.get("alive") and replacing.get("key") != e["key"] and self.ready():
            freed = float((self.entries.get(replacing["key"]) or {}).get("need_gib") or 0)
        free = b["available"] - b["reserve"] + freed
        title = e.get("title", e["key"])
        if free < need + MARGIN_GIB:
            return False, (f"{title} needs about {need:g} GiB free to start (and {MARGIN_GIB} to spare); "
                           f"{max(free, 0):.0f} GiB are free{self._beside()}.")
        if b["gpu_total"] is not None:
            gneed = float(e.get("gpu_gib") or need)
            left = b["gpu_total"] - b["gpu_used"]
            if left < gneed:
                return False, (f"{title} needs about {gneed:g} GiB of GPU memory; {max(left, 0):.0f} GiB of the GPU's "
                               f"{b['gpu_total']:.0f} GiB are left{self._beside()}.")
        return True, ""

    def _beside(self) -> str:
        m = self._serving()
        return f" next to {m['title']}" if m else ""

    def memory_parts(self) -> list[dict]:
        """What the server here holds, for the memory view: [{"kind": "image"|"video"|"music", "key", "label", "gib"}]. That's
        its catalog peak_gib, what it holds while it works (need_gib where there's none): need_gib is what it needs
        free to start, which keeps some to spare."""
        srv = self.server()
        if not srv or not srv["alive"]:
            return []
        e = self.entries.get(srv["key"]) or {}
        return [{"kind": ROLE[self.section], "key": srv["key"], "label": e.get("title", srv["key"]),
                 "gib": float(e.get("peak_gib") or e.get("need_gib") or 0), "estimate": True}]

    # ── each entry ──
    def installed(self, e: dict) -> bool:
        """A container's model counts once its install finished (the image and the weights are checked then, not
        on every poll); sd-server's once every file is downloaded and verified."""
        if engine_mod.DEMO or e.get("kind") != "sdcpp":
            return bool(self._marks().get(e["key"]))
        files = e.get("files") or []
        return bool(files) and all(self.engine.file_verified(f["repo"], f["path"]) for f in files)

    def license_view(self, e: dict, st: dict | None = None) -> dict:
        lic = e.get("license") if isinstance(e.get("license"), dict) else {}
        rec = ((st if st is not None else self._state()).get("license") or {}).get(e["key"])
        rec = rec if isinstance(rec, dict) else None
        return {"name": lic.get("name"), "url": lic.get("url"), "commercial": bool(lic.get("commercial")),
                "gated": bool(lic.get("gated")), "ack": bool(lic.get("ack")), "notice": lic.get("notice"),
                "accepted": bool(rec), "accepted_by": rec.get("by") if rec else None,
                "accepted_at": rec.get("at") if rec else None}

    def _context(self, room: bool) -> dict:
        srv = self.server()
        return {"state": self._state(), "server": srv, "ready": self.ready() if srv and srv["alive"] else False,
                "budget": self.budget() if room else None}

    def describe(self, key: str, e: dict, ctx: dict | None = None) -> dict:
        """The tab's card for one entry: what it is, and its state now."""
        ctx = ctx or self._context(room=True)
        st, srv = ctx["state"], ctx["server"]
        here = bool(srv and srv["key"] == key)
        instead = (st.get("instead") or {}).get("key") == key
        installed = self.installed(e)
        mode = e.get("mode") if e.get("mode") in MODES else "beside"
        state, detail = "stopped", "Off: it holds no memory"
        if self._installing == key:
            state, detail = "installing", "Installing…"
        elif here and srv["alive"] and ctx["ready"]:
            state = "running"
            detail = f"Running on {self.url()}" + (" instead of the chat model" if instead else "")
        elif here and srv["alive"]:
            state, detail = "starting", "Starting: loading the model (a minute or more)"
            limit = int(e.get("start_timeout_s", 900))
            if time.time() - float(srv.get("at") or 0) > limit:
                detail = f"Not ready after {limit // 60} minutes; its log is under Details"
        elif here:
            state, detail = "failed", "It stopped by itself; its log is under Details. Start it again, or Stop."
        elif not installed:
            state, detail = "not_installed", "Not installed"
            if self.license_view(e, st)["gated"] and not self.engine.hf_token():
                detail = "Not installed: its files are gated, so it needs a Hugging Face token (Settings tab)"
        elif st.get("on") == key and st.get("paused"):
            state, detail = "paused", "Paused while a model loads; it starts again once there's room"
            if st.get("instead") and srv and srv["alive"]:
                detail = f"Paused while {self._title(srv['key'])} runs instead of the chat model"
        elif e.get("kind") == "sdcpp" and not self.sd_server():
            detail = "stable-diffusion.cpp isn't installed: install it on the Provisioning tab"
        room = None
        if ctx["budget"] is not None:
            room = True if here and srv["alive"] else self.room(e, ctx["budget"], srv)[0]
        inst = e.get("install") or {}
        return {
            "key": key, "section": self.section, "family": e.get("family"), "title": e.get("title", key),
            "version_label": e.get("version_label"), "engine": e.get("engine", ""), "tagline": e.get("tagline", ""),
            "kind": e.get("kind"), "tasks": list(e.get("tasks") or []), "license": self.license_view(e, st),
            "installed": installed, "state": state, "detail": detail, "mode": mode,
            "need_gib": e.get("need_gib"), "peak_gib": e.get("peak_gib"), "gpu_gib": e.get("gpu_gib"), "room": room,
            "perf": e.get("perf") or {}, "defaults": e.get("defaults") or {}, "sizes": list(e.get("sizes") or []),
            "size_gb": inst.get("size_gb"), "url": self.api_url(), "served_id": self.served_id(e),
            "experimental": bool(e.get("experimental")), "tested": bool(e.get("tested")),
            "notes": list(e.get("notes") or []), "repo": e.get("repo"), "order": e.get("order", 99),
            "install": {"size_gb": inst.get("size_gb"), "time": inst.get("time"),
                        "requires": list(inst.get("requires") or [])},
            "running": state == "running", "instead": instead,
            "removable": installed or bool(self._marks().get(key)),
            **({"vocals": bool(e.get("vocals")), "max_seconds": e.get("max_seconds") or MUSIC_MAX_S,
                "api": self.contract(e)} if self.section == "music" else {}),
            **({"max_images": int(e.get("max_images") or 4)} if self.section == "threed" else {}),
        }

    def status(self) -> dict:
        """The tab: every entry's card, the server running here and what changed lately."""
        ctx = self._context(room=True)
        st, srv = ctx["state"], ctx["server"]
        cards = [self.describe(k, e, ctx) for k, e in self._ordered()]
        for card in cards:     # the page also gets the server's last lines while it isn't ready
            if srv and card["key"] == srv["key"] and card["state"] in ("starting", "failed"):
                card["log"] = self.logs(30)
        b = ctx["budget"] or {}
        return {"section": self.section, "port": self.port, "url": self.api_url(),
                "running": srv["key"] if srv and srv["alive"] else None, "ready": ctx["ready"],
                "on": st.get("on"), "paused": bool(st.get("paused")), "instead": st.get("instead") or None,
                "entries": cards, "reserve_gib": round(b.get("reserve") or 0, 1),
                "history": list(st.get("history") or [])[-8:]}

    def for_vision(self) -> dict | None:
        """What Vision Server reads from /api/status ("media"): the server of this section, if one runs or was
        chosen, and whether it's ready. None when there's none."""
        st = self._state()
        srv = self.server()
        key = (srv or {}).get("key") or st.get("on")
        e = self.entries.get(key) if key else None
        if not e:
            return None
        card = self.describe(key, e, {"state": st, "server": srv, "budget": None,
                                      "ready": self.ready() if srv and srv["alive"] else False})
        return {"key": key, "title": card["title"], "kind": self.contract(e), "url": self.api_url(),
                "model": self.served_id(e), "ready": card["state"] == "running", "state": card["state"],
                "detail": card["detail"], "api_key": True, "defaults": dict(e.get("defaults") or {}),
                "sizes": list(e.get("sizes") or []), "tasks": list(e.get("tasks") or []),
                "instead": card["instead"]}

    # ── starting and stopping ──
    def loaded(self) -> dict | None:
        """The server this tab runs now, as the Memory tab's "Loaded now" lists it, or None."""
        srv = self.server()
        if not srv or not srv["alive"]:
            return None
        e = self.entries.get(srv["key"]) or {}
        return {"section": self.section, "tab": self.tab, "key": srv["key"], "title": e.get("title", srv["key"]),
                "gib": float(e.get("peak_gib") or e.get("need_gib") or 0),
                "gpu_gib": float(e.get("gpu_gib") or e.get("need_gib") or 0),
                "instead": (self._state().get("instead") or {}).get("key") == srv["key"],
                # a server still loading is in the others' "reserve" (budget) by its need_gib: unloading frees that
                "reserved_gib": 0.0 if self.ready() else float(e.get("need_gib") or 0)}

    def _make_room_plan(self, e: dict, budget: dict, srv: dict | None) -> list[dict] | None:
        """The other tabs' servers to unload so `e` fits beside the chat model, largest first, as few as will do —
        or None when even unloading them all wouldn't make room. One running instead of the chat model is never
        unloaded here (switching back is a model switch)."""
        cands = []
        for other in self._others():
            try:
                got = other.loaded()
            except Exception:  # noqa: BLE001
                got = None
            if got and not got["instead"]:
                cands.append((other, got))
        cands.sort(key=lambda c: -c[1]["gib"])
        b = dict(budget)
        plan = []
        for other, got in cands:
            plan.append({**got, "media": other})
            if got["reserved_gib"]:
                b["reserve"] = max(0.0, b["reserve"] - got["reserved_gib"])
            else:
                b["available"] = b["available"] + got["gib"]
            if b.get("gpu_total") is not None:
                b["gpu_used"] = max(0.0, b["gpu_used"] - got["gpu_gib"])
            if self.room(e, b, srv)[0]:
                return plan
        return None

    def start(self, key: str, by: str = "the page", make_room: bool = False) -> dict:
        """Run `key` beside the chat model (the one running here is stopped first). Returns at once: it's ready once
        it answers, which takes a minute or more. Without room, the refusal names the other tabs' servers whose
        unloading would make it; with `make_room` those are stopped first and this one starts.

        The other tabs' servers are stopped with this tab's lock released (each stop takes its own tab's lock: holding
        ours meanwhile would deadlock against a make-room start on that tab), and the start then trusts the plan's
        arithmetic rather than a memory reading that still lags behind the stop."""
        plan = self._start(key, by, make_room, planned=False)
        if isinstance(plan, list):
            title = self.entry(key).get("title", key)
            for c in plan:
                c["media"].stop(by=f"{by}, to make room for {title}")
                self.engine.activity(f"{self.tab}: unloaded {c['title']} ({c['tab']} tab) to make room for {title}")
            self._start(key, by, False, planned=True)
        return self.status()

    def _start(self, key: str, by: str, make_room: bool, planned: bool):
        """start()'s work under this tab's lock: None once started (or already running), or the plan — the other
        tabs' servers to unload — when `make_room` asks for one and it would make room."""
        e = self.entry(key)
        title = e.get("title", key)
        with self._lock:
            if not self.installed(e):
                raise MediaError(f"{title} isn't installed. Install it first.", reason="not_installed")
            st = self._state()
            if st.get("instead"):
                if self.instead_alive():
                    raise MediaError(f"{self._title(st['instead'].get('key'))} runs instead of the chat model. Switch "
                                     "back to the chat model on the Models tab first (or stop it here).",
                                     reason="busy")
                self._update(instead=None)        # it stopped by itself meanwhile
            if self.switching():
                raise MediaError(f"A model is loading. Start {title} once that's done: the memory it leaves decides "
                                 "whether there's room.", reason="busy")
            mode = e.get("mode") if e.get("mode") in MODES else "beside"
            if mode == "instead":
                raise MediaError(f"{title} needs the chat model's memory, so it runs instead of it, not beside it.",
                                 reason="no_room", instead=True)
            srv = self.server(fresh=True)
            if srv and srv["alive"] and srv["key"] == key:
                self._update(on=key, paused=False)
                return None
            if e.get("kind") == "sdcpp" and not self.sd_server():
                raise MediaError("stable-diffusion.cpp isn't installed. Install it on the Provisioning tab, then "
                                 "start this again.", reason="not_installed")
            budget = self.budget()
            here = srv if srv and srv["alive"] else None
            ok, why = (True, "") if planned else self.room(e, budget, here)
            if not ok:
                plan = self._make_room_plan(e, budget, here)
                if plan and make_room:
                    return plan                   # unloaded by start(), with this tab's lock released
                if plan:
                    names = " and ".join(f"{c['title']} ({c['tab']} tab)" for c in plan)
                    raise MediaError(f"{why} Unloading {names} would make room.", reason="no_room",
                                     instead=mode == "either",
                                     offload=[{k: c[k] for k in ("section", "key", "title", "tab", "gib")} for c in plan])
                else:
                    hint = " Or run it instead of the chat model." if mode == "either" else \
                        " Switch to a smaller model on the Models tab first."
                    raise MediaError(why + hint, reason="no_room", instead=mode == "either")
            if srv:
                self._halt()
            self._launch(e)
            self._update(on=key, paused=False, history=self._history("start", key, by))
        self.engine.activity(f"{self.tab}: started {title} ({by})")
        return None

    def stop(self, by: str = "the page") -> dict:
        """Stop the server here (its memory goes back to the chat model) and keep it off."""
        with self._lock:
            st = self._state()
            srv = self.server(fresh=True)
            key = (srv or {}).get("key") or st.get("on")
            self._halt()
            self._update(on=None, paused=False, instead=None,
                         **({"history": self._history("stop", key, by)} if key else {}))
        if key:
            self.engine.activity(f"{self.tab}: stopped {self._title(key)} ({by})")
        return self.status()

    def _launch(self, e: dict, say=None):
        """Start the server for `e`. The record of it is written first: should the Swapper stop half-way, the next
        look finds the server (and can stop it)."""
        say = say or (lambda _m: None)
        kind = e.get("kind")
        if kind not in KINDS:
            raise MediaError(f"{e.get('title', e['key'])} has a kind this Swapper doesn't run ({kind}).")
        runner = "docker" if kind == "docker" else self.engine.llama_runner
        self._probe = self._health = None
        self._update(started={"key": e["key"], "kind": kind, "runner": "demo" if engine_mod.DEMO else runner,
                              "at": time.time()})
        if engine_mod.DEMO:
            return
        try:
            if kind == "docker":
                self._run_container(e, say)
            else:
                self._run_sd_server(e, runner, say)
        except Exception:
            self._update(started=None)
            raise

    def _run_container(self, e: dict, say):
        args = self.docker_args(e)
        want = self.args_hash(e)
        box = self.inspect()
        if box["status"] != "absent" and (box["label"] != want or box["key"] != e["key"]):
            say(f"{self.unit} was made for {self._title(box['key']) or 'other settings'}: making it again.")
            sh(["docker", "rm", "-f", self.unit], timeout=90)
            box["status"] = "absent"
        if box["status"] in ("running", "restarting"):
            return
        if box["status"] == "absent":
            rc, out = sh(["docker", "run", "-d", "--name", self.unit, "--label", f"swapper.args={want}",
                          "--label", f"swapper.media={e['key']}", *args], timeout=300)
        else:
            rc, out = sh(["docker", "start", self.unit], timeout=90)
        if rc != 0:
            raise MediaError(f"Couldn't start {e['title']}: {out[-400:]}")
        say(f"Started {self.unit}.")

    def _run_sd_server(self, e: dict, runner: str, say):
        argv = self.sd_argv(e, runner)
        exe = Path(argv[0])
        say(f"{exe.name} " + " ".join("•••" if a == self.engine.key else a for a in argv[1:]))
        out_dir = self.output_dir(runner)
        if runner == "process":
            out_dir = Path(out_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            env = None if winplat.ON_WINDOWS else {**os.environ, "LD_LIBRARY_PATH": str(exe.parent)}
            try:
                pid = self.engine.procs.start(self.unit, argv, cwd=str(out_dir), env=env)
            except OSError as ex:
                raise MediaError(f"sd-server wouldn't start: {ex}") from ex
            say(f"Started as process {pid}; its log is {self.engine.procs.log_path(self.unit)}.")
            return
        sh(["systemctl", "stop", self.unit], timeout=30)
        sh(["systemctl", "reset-failed", self.unit], timeout=10)
        # the llama.cpp sandbox, plus a cache directory of its own to write to (and run in: sd-server's DGL folder is
        # relative to where it runs)
        cmd = ["systemd-run", f"--unit={self.unit}", "--collect", "--quiet",
               "--description", f"Spark Swapper: {e['title']}", "-p", "Restart=no",
               f"--setenv=LD_LIBRARY_PATH={exe.parent}", *self.engine.llama_sandbox(),
               "-p", f"CacheDirectory={out_dir.name}", "-p", f"WorkingDirectory=-{out_dir}", "--", *argv]
        rc, out = sh(cmd, timeout=30)
        if rc != 0:
            raise MediaError(f"systemd-run failed: {out[-400:]}")
        say(f"Started {self.unit}.")

    def _halt(self, say=None) -> bool:
        """Stop the server started here (a container is kept, so starting it again is quick). True if there was one."""
        rec = self._started()
        if not rec:
            return False
        self._probe = self._health = None
        runner = rec.get("runner")
        if not engine_mod.DEMO and runner != "demo":
            if runner == "docker":
                sh(["docker", "stop", "-t", "30", self.unit], timeout=90)
            elif runner == "process":
                self.engine.procs.stop(self.unit, timeout=30)
            else:
                sh(["systemctl", "stop", self.unit], timeout=60)
        self._update(started=None)
        if say:
            say(f"Stopped {self._title(rec['key'])}.")
        return True

    # ── around a model switch ──
    def pause_for_switch(self, job=None) -> bool:
        """Before a model loads: stop the server here (it holds memory and the GPU, and a loading model needs both).
        One that runs beside the chat model starts again afterwards (resume_after_switch); one that runs instead of it
        doesn't: the switch is the way back to the chat model. True if one was running."""
        with self._lock:                      # not while start() or a resume is launching one: it's paused once it is
            if not self._started():           # nothing was started here: nothing to ask docker or systemd
                return False
            srv = self.server(fresh=True)
            if not srv:
                return False
            st = self._state()
            instead = (st.get("instead") or {}).get("key") == srv["key"]
            self._halt()
            upd = {"instead": None} if st.get("instead") else {}
            if not instead and srv["alive"] and st.get("on") == srv["key"]:
                upd["paused"] = True
            if upd:
                self._update(**upd)
        if srv["alive"] and job:
            title = self._title(srv["key"])
            job.say(f"Stopped {title}, which ran instead of the chat model." if instead else
                    f"Paused {title} while the model loads; it starts again afterwards if there's room.")
        return srv["alive"]

    def resume_after_switch(self, job=None) -> str | None:
        """After a switch (done or failed): start the paused server again if there's room. Returns what happened."""
        if not self._state().get("paused"):
            return None
        with self._lock:
            st = self._state()
            key = st.get("on")
            e = self.entries.get(key) if key else None
            if not st.get("paused"):
                return None
            if job is None and self.switching():
                return None                   # at boot, a switch began meanwhile: its own resume starts it afterwards
            if not e or not self.installed(e) or e.get("mode") == "instead":
                self._update(paused=False)
                return None
            srv = self.server(fresh=True)
            if srv and srv["alive"]:
                if srv["key"] == key:         # the paused one runs again already
                    self._update(paused=False)
                return None                   # another runs instead of the chat model: this one stays paused meanwhile
            ok, why = self.room(e, self.budget())
            if not ok:
                msg = (f"{e['title']} stays paused: {why} It starts again after a switch to a smaller model, or with "
                       f"Start on the {self.tab} tab.")
                if job:
                    job.say(msg)
                self.engine.activity(f"{self.tab}: {e['title']} stays paused (no room)")
                return msg
            try:
                self._launch(e)
            except Exception as ex:  # noqa: BLE001 — said, and tried again after the next switch
                msg = f"Couldn't start {e['title']} again: {ex}"
                if job:
                    job.say(f"⚠ {msg}")
                self.engine.activity(f"{self.tab}: {msg}")
                return msg
            self._update(paused=False)
        msg = f"Started {e['title']} again; it's ready in a minute or two."
        if job:
            job.say(msg)
        self.engine.activity(f"{self.tab}: {msg}")
        return msg

    def instead_alive(self) -> bool:
        """A server here runs instead of the chat model (the chat model must not be started beside it)."""
        inst = self._state().get("instead")
        if not inst or not self._started():
            return False
        srv = self.server(fresh=True)
        return bool(srv and srv["alive"] and srv["key"] == inst.get("key"))

    def at_start(self) -> str | None:
        """When the Swapper starts (after a reboot, or an update): one that ran instead of the chat model and stopped
        meanwhile is forgotten, never started again (the chat model comes back instead); the one that ran beside it
        starts again if there's room, after the model (a switch that's running starts it when it's done)."""
        st = self._state()
        said = []
        inst = st.get("instead")
        if inst:
            if self.instead_alive():
                return None
            upd = {"instead": None}
            if (self._started() or {}).get("key") == inst.get("key"):
                upd["started"] = None
            self._update(**upd)
            said.append(f"{self._title(inst.get('key'))} ran instead of the chat model; it isn't started again.")
        srv = self.server(fresh=True)
        if srv and srv["alive"]:
            return " ".join(said) or None
        if srv:
            self._update(started=None)
        key = self._state().get("on")
        e = self.entries.get(key) if key else None
        if not e or not self.installed(e) or e.get("mode") == "instead":
            return " ".join(said) or None
        self._update(paused=True)
        if self.switching():
            return " ".join(said) or None
        msg = self.resume_after_switch(None)
        return " ".join(said + ([msg] if msg else [])) or None

    # ── instead of the chat model (an engine job, like a switch) ──
    def begin_instead(self, key: str, by: str = "the page"):
        e = self.entry(key)
        title = e.get("title", key)
        if (e.get("mode") if e.get("mode") in MODES else "beside") == "beside":
            raise ValueError(f"{title} runs beside the chat model: press Start.")
        if not self.installed(e):
            raise MediaError(f"{title} isn't installed. Install it first.", reason="not_installed")
        eng = self.engine
        if eng.updating():
            raise RuntimeError("Spark Swapper is updating itself — try again in a minute.")
        if not eng._swap_lock.acquire(blocking=False):
            raise RuntimeError("A model switch is in progress: wait for it to finish, or cancel it.")
        try:
            if self.instead_alive() and (self._state().get("instead") or {}).get("key") == key:
                raise MediaError(f"{title} already runs instead of the chat model.", reason="busy")
            st = eng.status(fresh=True) if not engine_mod.DEMO else eng.status()
            source = st.get("active") or st.get("loading")
            job = engine_mod.Job(f"media:{self.section}:{key}", source,
                                 ["prepare", "stop", "memory", "start", "ready"])
            job.kind = "media"
            self._label(job)
            eng.job = job
            threading.Thread(target=self._run_instead, args=(job, e, by), daemon=True).start()
            return job
        except Exception:
            eng._swap_lock.release()
            raise

    @staticmethod
    def _label(job):
        for st in job.steps:
            st["label"] = STEP_LABELS.get(st["key"], st["label"])

    def _preflight(self, e: dict):
        if e.get("kind") == "sdcpp" and not engine_mod.DEMO:
            self.sd_argv(e, self.engine.llama_runner)       # sd-server and every file are here
        need = float(e.get("gpu_gib") or 0)
        if need and self.engine.platform == hardware.AMD_STRIX_HALO and not engine_mod.DEMO:
            gpu = gpu_memory()
            if gpu and gpu.get("total_gib") and gpu["total_gib"] < need:
                where = ("raise Variable Graphics Memory in AMD Software: Adrenalin Edition (Performance › Tuning) and "
                         "restart Windows" if winplat.IS_WINDOWS else
                         "raise the limit on the Provisioning tab (\"GPU memory limit\") and reboot")
                raise MediaError(f"{e['title']} needs about {need:g} GiB of GPU memory, but the GPU may only use "
                                 f"{gpu['total_gib']:.0f} GiB: {where}, then try again.")

    def _run_instead(self, job, e: dict, by: str):
        eng = self.engine
        key, title = e["key"], e.get("title", e["key"])
        cur = None
        ok = False
        launched = False          # whether this job started the server: the same model running beside isn't its own
        try:
            cur = "prepare"; job.step(cur, "running")
            self._preflight(e)
            job.say(f"Running {title} instead of the chat model. Switch back on the Models tab when you're done.")
            eng.activity(f"{self.tab}: running {title} instead of the chat model ({by})")
            job.step(cur, "done")

            cur = "stop"; job.step(cur, "running")
            eng.check_cancel(job)
            stopped = 0
            if engine_mod.DEMO:
                time.sleep(1)
            else:
                containers, units = eng.running_containers(), eng.active_units()
                for k in [k for k in eng.models if eng.model_running(k, containers, units)]:
                    eng.stop_model(k, job)
                    stopped += 1
            for media in (getattr(eng, s, None) for s in SECTIONS):     # the picture and video servers, then voice
                if media is not None and media.pause_for_switch(job):
                    stopped += 1
            eng._voice("pause_for_switch", job)
            job.step(cur, "done" if stopped else "skipped")

            cur = "memory"; job.step(cur, "running")
            eng.check_cancel(job)
            if not engine_mod.DEMO:
                eng.wait_free(float(e.get("need_gib") or 0), job)
            job.step(cur, "done")

            cur = "start"; job.step(cur, "running")
            eng.check_cancel(job)
            launched = True                     # before it: a launch that fails clears its own record of the server
            self._launch(e, say=job.say)
            job.step(cur, "done")

            cur = "ready"; job.step(cur, "running")
            self.wait_ready(job, e)
            self._update(instead={"key": key, "since": time.time(), "by": by},
                         history=self._history("instead", key, by))
            job.step(cur, "done")
            job.state = "done"
            job.note = f"{title} runs instead of the chat model. Switch back to the chat model on the Models tab."
            eng.activity(f"{self.tab}: {title} runs instead of the chat model")
            ok = True
        except Exception as ex:  # noqa: BLE001 — every failure must reach the page
            msg = str(ex) if isinstance(ex, engine_mod.SwapFailed) else f"{type(ex).__name__}: {ex}"
            job.say(f"✗ {msg}")
            if cur:
                job.step(cur, "failed", msg)
            job.error = msg
            job.state = "failed"
            eng.activity(f"{self.tab}: running {title} instead of the chat model failed: {msg}")
            try:
                if launched and (self._started() or {}).get("key") == key:
                    self._halt(job.say)       # not left holding the memory
            except Exception as e2:  # noqa: BLE001
                job.say(f"Couldn't stop it: {e2}")
            if job.source in eng.models and cur in ("stop", "memory", "start", "ready") and not engine_mod.DEMO:
                self._rollback(job, job.source)
        finally:
            if not ok:
                eng._voice("resume_after_switch", job)
                eng._media("resume_after_switch", job)
            job.finished = time.time()
            eng._status_cache = None
            eng._swap_lock.release()

    def _rollback(self, job, source: str):
        """Bring back the chat model that was serving, after a failed or cancelled start."""
        eng = self.engine
        title = eng.models[source]["title"]
        if eng.model_running(source, eng.running_containers(), eng.active_units()):
            job.say(f"{title} is still running; nothing to bring back.")
            return
        job.step("rollback", "running")
        job.say(f"Bringing {title} back so you are not left without a model…")
        try:
            # what still runs beside it (the stop failed before it was paused) is paused as a switch pauses it: the
            # model needs the memory and the GPU while it loads. It starts again afterwards, if there's room.
            eng._media("pause_for_switch", job)
            eng.wait_memory(source, job)
            eng.start_model(source, job)
            job.step("rollback", "done")
            job.note = f"{eng.models[source]['title']} was restored and is serving again."
        except Exception as e:  # noqa: BLE001
            job.step("rollback", "failed", str(e))
            job.say(f"✗ Bringing it back failed too: {e}")

    def wait_ready(self, job, e: dict):
        limit = int(e.get("start_timeout_s", 900))
        deadline = time.time() + limit
        said = time.time()
        while True:
            self.engine.check_cancel(job)
            if self.ready(fresh=True):
                job.say(f"{e['title']} is ready on {self.api_url()}.")
                return
            srv = self.server(fresh=True)
            if not srv or not srv["alive"]:
                raise MediaError(f"{e['title']} stopped while it loaded. Its last lines:\n" + "\n".join(self.logs(12)))
            if time.time() > deadline:
                raise MediaError(f"{e['title']} wasn't ready after {limit // 60} minutes. Its last lines:\n"
                                 + "\n".join(self.logs(12)))
            if time.time() - said >= 60:
                tail = self.logs(1)
                job.say(f"… still loading{': ' + tail[-1][:200] if tail and tail[-1] else ''}")
                said = time.time()
            time.sleep(0.2 if engine_mod.DEMO else 3)

    # ── install and remove (run as the installer's one job) ──
    def begin_install(self, installer, key: str, accept_license: bool = False, by: str = "the page",
                      allow_infra: bool = True):
        e = self.entry(key)
        title = e.get("title", key)
        kind = e.get("kind")
        if kind not in KINDS:
            raise ValueError(f"{title} has a kind this Swapper doesn't run ({kind}).")
        lic = self.license_view(e)
        if lic["ack"] and not accept_license:
            raise MediaError(f"{title} comes under its own license" + (f" ({lic['name']})" if lic["name"] else "")
                             + ", which you need to accept before it's installed"
                             + (f": {lic['notice']}" if lic["notice"] else "."), reason="license", license=lic)
        if lic["gated"] and not self.engine.hf_token():
            raise MediaError(f"{title}'s files are gated on Hugging Face: accept its terms on its page"
                             + (f" ({e['repo']})" if e.get("repo") else "") + " with your Hugging Face account, save a "
                             "token on the Settings tab, then install again.", reason="hf_token")
        steps = ["requires", "pull", "fetch", "check"] if kind == "docker" else ["requires", "fetch", "check"]

        def work(job):
            self._label(job)
            if kind == "sdcpp":
                job.steps[1]["label"] = "Downloading the model files from Hugging Face"
            self._installing = key
            try:
                self._install(installer, job, e, allow_infra)
            finally:
                self._installing = None
        job = installer._begin_job(f"media-install:{self.section}:{key}", steps, work)
        if lic["ack"]:
            self._update(license={**(self._state().get("license") or {}), key: {"by": by, "at": _now_iso()}})
            self.engine.activity(f"{self.tab}: {by} accepted the license of {title}"
                                 + (f" ({lic['name']})" if lic["name"] else ""))
        return job

    def _install(self, installer, job, e: dict, allow_infra: bool):
        import installer as installer_mod      # here: it imports storage, which media itself never needs
        inst = e.get("install") or {}
        kind, title = e["kind"], e.get("title", e["key"])
        job.step("requires", "running")
        job.say(f"Installing {title} — {inst.get('time', '')}".rstrip(" —"))
        if not engine_mod.DEMO:
            for req in inst.get("requires") or [kind]:
                if req not in installer_mod.INFRA or not hasattr(installer, f"_do_{req}"):
                    continue
                state = installer.check(req)
                label = installer_mod.INFRA[req][0]
                if state.get("present"):
                    job.say(f"✓ {label}: {state.get('detail', 'present')}")
                    continue
                if not allow_infra:
                    raise MediaError(f"{title} needs {label}, which isn't installed. An admin can install it on the "
                                     "Provisioning tab (signed in to the page), then install this.")
                job.say(f"{label} is missing — installing it first.")
                getattr(installer, f"_do_{req}")(job)
        job.step("requires", "done")

        steps = list(inst.get("steps") or [])
        if kind == "docker":
            job.step("pull", "running")
            builds = [s for s in steps if s.get("do") == "docker_build"]
            pulls = [s for s in steps if s.get("do") == "docker_pull"] or \
                ([{"do": "docker_pull", "image": e["image"]}] if e.get("image") and not builds else [])
            for step in pulls + builds:
                if engine_mod.DEMO:
                    time.sleep(1)
                elif step.get("do") == "docker_build":
                    installer._step_docker_build(job, e, step)      # an engine built on the box (ACE-Step 1.5)
                else:
                    installer._step_docker_pull(job, e, step)
            job.step("pull", "done")
        job.step("fetch", "running")
        for step in steps:
            do = step.get("do")
            if do in ("docker_pull", "docker_build"):
                continue
            if do not in ("hf_snapshot", "hf_files"):
                raise MediaError(f"{title}'s catalog entry has an install step this Swapper doesn't run ({do}).")
            if engine_mod.DEMO:
                time.sleep(1)
            else:
                getattr(installer, f"_step_{do}")(job, e, step)
        job.step("fetch", "done")

        job.step("check", "running")
        if not engine_mod.DEMO:
            bad = self._not_ready(e)
            if bad:
                raise MediaError(f"{title} still isn't ready: {'; '.join(bad)}.")
        self._update(installed={**self._marks(), e["key"]: _now_iso()})
        self.engine.activity(f"{self.tab}: installed {title}")
        mode = e.get("mode") if e.get("mode") in MODES else "beside"
        job.say(f"✓ {title} is installed. " + ("Run it instead of the chat model on the " if mode == "instead" else
                                                "Press Start on the ") + f"{self.tab} tab.")
        job.step("check", "done")

    def _footprint(self, e: dict) -> dict:
        steps = (e.get("install") or {}).get("steps") or []
        images = ([e["image"]] if e.get("image") else []) + [s["image"] for s in steps
                                                             if s.get("do") == "docker_pull" and s.get("image")] \
            + ([e["executor"]] if e.get("executor") else [])        # the 3D tab's program executor
        return {"images": list(dict.fromkeys(images)),
                "repos": list(dict.fromkeys(s["repo"] for s in steps if s.get("do") == "hf_snapshot" and s.get("repo"))),
                "snapshots": [s for s in steps if s.get("do") == "hf_snapshot" and s.get("repo")],
                "files": [(f["repo"], f["path"]) for f in e.get("files") or []]}

    def _not_ready(self, e: dict) -> list[str]:
        """What a finished install still lacks (an empty list when nothing)."""
        bad = []
        fp = self._footprint(e)
        if e.get("kind") == "docker":
            for image in fp["images"]:
                if sh(["docker", "image", "inspect", image], timeout=15)[0] != 0:
                    bad.append(f"image {image} not pulled or built")
            for s in fp["snapshots"]:
                have = self.engine.hf_status(s["repo"], s.get("revision"), include=s.get("include") or None)
                if not have["complete"]:
                    bad.append(have["detail"])
        else:
            missing = [p for r, p in fp["files"] if not self.engine.file_verified(r, p)]
            if missing or not fp["files"]:
                bad.append(f"{len(missing)} file(s) not downloaded")
            if not self.sd_server():
                bad.append("stable-diffusion.cpp isn't installed (Provisioning tab)")
        return bad

    def _used_elsewhere(self, key: str, storage) -> dict:
        """What other installed picture and video models, the chat models and the voice models use, so removing
        this one leaves it alone: {"images", "repos", "files"}."""
        out = {"images": set(), "repos": set(), "files": set()}
        for media in (getattr(self.engine, s, None) for s in SECTIONS):
            if media is None:
                continue
            for k, x in media.entries.items():
                if (media is self and k == key) or not isinstance(x, dict) or not media.installed(x):
                    continue
                fp = media._footprint(x)
                out["images"].update(fp["images"])
                out["repos"].update(fp["repos"])
                out["files"].update(fp["files"])
        for m in self.engine.models.values():
            fp = storage.footprint(m)
            out["images"].update(fp["images"])
            out["repos"].update(fp["hf"])
            out["files"].update(fp["files"])
        voice = getattr(self.engine, "voice", None)
        if voice is not None:
            got = voice.claimed()
            out["repos"].update(got[0])
            out["images"].update(got[1])
        return out

    def begin_remove(self, installer, key: str):
        e = self.entry(key)
        title = e.get("title", key)
        if self.switching() and (self.engine.job.target == f"media:{self.section}:{key}"):
            raise MediaError(f"{title} is starting instead of the chat model; wait for that to finish.", reason="busy")

        def work(job):
            self._label(job)
            job.step("remove", "running")
            with self._lock:
                srv = self.server(fresh=True)
                if srv and srv["key"] == key:
                    self._halt(job.say)
                st = self._state()
                upd = {}
                if st.get("on") == key:
                    upd.update(on=None, paused=False)
                if (st.get("instead") or {}).get("key") == key:
                    upd["instead"] = None
                if upd:
                    self._update(**upd)
            freed = False
            if not engine_mod.DEMO:
                storage = installer.storage
                keep = self._used_elsewhere(key, storage)
                fp = self._footprint(e)
                if e.get("kind") == "docker":
                    box = self.inspect()
                    if box["status"] != "absent" and box["key"] == key:
                        sh(["docker", "rm", "-f", self.unit], timeout=120)
                        job.say(f"removed container {self.unit}")
                    for image in fp["images"]:
                        if image in keep["images"]:
                            job.say(f"keeping {image}: another model uses it")
                            continue
                        if sh(["docker", "image", "inspect", image], timeout=15)[0] != 0:
                            continue
                        rc, out = sh(["docker", "rmi", image], timeout=300)
                        job.say(f"removed image {image}" if rc == 0 else f"⚠ couldn't remove {image}: {out[-200:]}")
                        freed = freed or rc == 0
                    for repo in fp["repos"]:
                        if repo in keep["repos"]:
                            job.say(f"keeping {repo}: another model uses it")
                            continue
                        freed = storage.remove_path(fetch.hf_repo_dir(self.engine.hf_hub(), repo), job) or freed
                else:
                    for repo, path in fp["files"]:
                        if (repo, path) in keep["files"]:
                            job.say(f"keeping {Path(path).name}: another model uses it")
                            continue
                        f = self.engine.local_file(repo, path)
                        f.with_name(f.name + ".ok").unlink(missing_ok=True)
                        if storage.remove_path(f, job):
                            freed = True
                            storage._prune_empty(f.parent)
            marks = self._marks()
            marks.pop(key, None)
            self._update(installed=marks)
            self.engine.activity(f"{self.tab}: removed {title}")
            job.say(f"✓ Removed {title}{'' if freed or engine_mod.DEMO else ' (nothing was left on the disk)'}.")
            job.step("remove", "done")
        return installer._begin_job(f"media-remove:{self.section}:{key}", ["remove"], work)

    # ── what Storage must leave alone ──
    def claimed(self) -> tuple[set[str], list[str]]:
        """(Hugging Face repos, docker images) this section's models own: not "other" things to clean up."""
        repos: set[str] = set()
        images: list[str] = []
        for e in self.entries.values():
            if isinstance(e, dict):
                fp = self._footprint(e)
                repos.update(fp["repos"])
                images += fp["images"]
        return repos, list(dict.fromkeys(images))

    # ── making pictures ──
    def _running_entry(self) -> dict:
        srv = self.server(fresh=True)
        if not srv or not srv["alive"]:
            raise MediaError(f"No {self.noun} is running. Start one on the {self.tab} tab.", reason="not_running")
        e = self.entries.get(srv["key"])
        if not e:
            raise MediaError(f"The {self.noun} that runs here isn't in the catalog any more. Stop it on the "
                             f"{self.tab} tab.", reason="not_running")
        if not self.ready(fresh=True):
            raise MediaError(f"{e['title']} is still starting. Try again once it's ready.", reason="starting")
        return e

    def generate_image(self, body: dict) -> dict:
        """Make one picture with the picture model running here: {"image": a data URL, "seconds", "seed", "size"}."""
        if self.section != "images":
            raise ValueError("Pictures are made on the Images tab.")
        e = self._running_entry()
        d = e.get("defaults") or {}
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("Say what the picture should show.")
        if len(prompt) > 4000:
            raise ValueError("That prompt is too long (4,000 characters at most).")
        size = str(body.get("size") or d.get("size") or "1024x1024").strip()
        _size(size)
        steps = None        # a card without steps (Qwen-Image's Turbo) keeps the model's own schedule unless one is typed
        if body.get("steps") not in (None, "") or d.get("steps"):
            steps = _whole(body.get("steps"), d.get("steps") or 0, 1, 200, "steps")
        seed = _whole(body.get("seed"), random.randrange(2 ** 31 - 1), 0, 2 ** 32 - 1, "seed")
        negative = str(body.get("negative_prompt") or "").strip()[:4000]
        t0 = time.time()
        if engine_mod.DEMO:
            time.sleep(0.3)
            return {"image": demo_png(prompt, seed, size), "seconds": round(time.time() - t0, 1), "seed": seed,
                    "size": size, "key": e["key"]}
        if e.get("kind") == "sdcpp":
            # sd-server takes its own settings inside the prompt (sd_cpp_extra_args), in its native schema
            sample = {"sample_steps": steps} if steps else {}     # none: sd-server's own (--steps, or 20)
            if d.get("cfg_scale") is not None:
                sample["guidance"] = {"txt_cfg": d["cfg_scale"]}
            extra = {"seed": seed, **({"sample_params": sample} if sample else {})}
            if negative:
                extra["negative_prompt"] = negative
            payload = {"prompt": f"{prompt} <sd_cpp_extra_args>{json.dumps(extra)}</sd_cpp_extra_args>", "n": 1,
                       "size": size, "output_format": "png"}
        else:
            payload = {"model": self.served_id(e), "prompt": prompt, "n": 1, "size": size,
                       "response_format": "b64_json", "seed": seed}
            if steps:
                payload["num_inference_steps"] = steps
            if negative:
                payload["negative_prompt"] = negative
            for ours, theirs in (("cfg_scale", "guidance_scale"), ("guidance_scale", "guidance_scale"),
                                 ("true_cfg_scale", "true_cfg_scale")):
                if d.get(ours) is not None:
                    payload[theirs] = d[ours]
        code, raw = self._request("POST", "/v1/images/generations", json.dumps(payload).encode(),
                                  {"Content-Type": "application/json"}, timeout=IMAGE_TIMEOUT_S)
        if code != 200:
            raise MediaError(f"{e['title']} couldn't make the picture: {_why(raw, code)}", reason="upstream")
        data = _json_of(raw).get("data") or []
        b64 = data[0].get("b64_json") if data and isinstance(data[0], dict) else None
        try:
            png = base64.b64decode(b64 or "", validate=True)
        except ValueError:
            png = b""
        if not png:
            raise MediaError(f"{e['title']} answered without a picture.", reason="upstream")
        return {"image": f"data:{_image_type(png)};base64,{base64.b64encode(png).decode()}",
                "seconds": round(time.time() - t0, 1), "seed": seed, "size": size, "key": e["key"]}

    # ── making videos (jobs the server runs; the Swapper follows them and keeps the file) ──
    @property
    def jobs_dir(self) -> Path:
        # songs keep a folder of their own: each section clears its folder's leftovers with its first job
        return self.engine.state_dir / "media" / {"music": "music-jobs", "threed": "threed-jobs"}.get(self.section, "jobs")

    def _keep_job(self, job: dict):
        """Add `job`, dropping the oldest finished ones (and their files) beyond MAX_JOBS. Files left from before a
        restart are cleared out with the first job."""
        with self._jobs_lock:
            if not self._purged:
                self._purged = True
                for f in self.jobs_dir.glob("*") if self.jobs_dir.is_dir() else []:
                    if f.is_file():
                        f.unlink(missing_ok=True)
            while len(self._jobs) >= MAX_JOBS:
                done = sorted((j for j in self._jobs.values() if j["state"] in ("done", "failed")),
                              key=lambda j: j["created"])
                if not done:
                    raise MediaError(f"{MAX_JOBS} videos are being made already. Try again once one is done.",
                                     reason="busy")
                old = self._jobs.pop(done[0]["id"])
                if old.get("file"):
                    Path(old["file"]).unlink(missing_ok=True)
            self._jobs[job["id"]] = job

    def begin_video(self, body: dict, by: str = "the page") -> dict:
        """Ask the video model running here for a video. Returns {"id"} at once; the job is followed in the
        background and its file kept until it's one of the oldest of MAX_JOBS."""
        if self.section != "videos":
            raise ValueError("Videos are made on the Video tab.")
        if engine_mod.DEMO:
            raise MediaError("The demo makes no videos.", reason="demo")
        e = self._running_entry()
        d = e.get("defaults") or {}
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("Say what the video should show.")
        if len(prompt) > 4000:
            raise ValueError("That prompt is too long (4,000 characters at most).")
        size = str(body.get("size") or d.get("size") or "832x480").strip()
        w, h = _size(size)
        fps = _whole(body.get("fps"), d.get("fps") or 16, 1, 60, "fps")
        try:
            seconds = float(body["seconds"]) if body.get("seconds") not in (None, "") else None
        except (TypeError, ValueError):
            raise ValueError("seconds is a number.") from None
        if seconds is not None and not 0 < seconds <= 60:
            raise ValueError("A video is up to 60 seconds long.")
        frames = _frames(seconds, fps, e.get("family") or "") if seconds else \
            int(d.get("frames") or _frames(float(d.get("seconds") or 5), fps, e.get("family") or ""))
        steps = _whole(body.get("steps"), d.get("steps") or 30, 1, 200, "steps")
        seed = _whole(body.get("seed"), random.randrange(2 ** 31 - 1), 0, 2 ** 32 - 1, "seed")
        negative = str(body.get("negative_prompt") or "").strip()[:4000]
        image = body.get("image")
        if image in (None, ""):
            image = None
        else:
            if "image-to-video" not in (e.get("tasks") or []):
                raise ValueError(f"{e['title']} makes videos from words only, not from a picture.")
            head, comma, encoded = image.partition(",") if isinstance(image, str) else ("", "", "")
            if not comma or head not in _IMAGE_URL_HEADS or not encoded or len(image) > MAX_IMAGE_URL:
                raise ValueError("The picture to start from must be a PNG, JPEG or WebP data URL (24 MB at most).")
        job = {"id": uuid.uuid4().hex[:12], "key": e["key"], "title": e["title"], "kind": e.get("kind"),
               "remote": None, "state": "queued", "progress": None, "stage": None, "error": None,
               "created": time.time(), "finished": None, "seconds": round(frames / fps, 2), "frames": frames,
               "fps": fps, "size": size, "seed": seed, "prompt": prompt[:300], "file": None, "mime": None, "by": by}
        self._keep_job(job)
        try:
            if e.get("kind") == "sdcpp":
                payload = {"prompt": prompt, "negative_prompt": negative, "width": w, "height": h, "seed": seed,
                           "video_frames": frames, "fps": fps, "sample_params": {"sample_steps": steps},
                           "output_format": "webm"}
                if d.get("cfg_scale") is not None:
                    payload["sample_params"]["guidance"] = {"txt_cfg": d["cfg_scale"]}
                if image:
                    payload["init_image"] = image
                code, raw = self._request("POST", "/sdcpp/v1/vid_gen", json.dumps(payload).encode(),
                                          {"Content-Type": "application/json"}, timeout=120)
            else:
                fields = {"prompt": prompt, "model": self.served_id(e), "width": w, "height": h,
                          "num_frames": frames, "fps": fps, "num_inference_steps": steps, "seed": seed,
                          "negative_prompt": negative or None,
                          "guidance_scale": d.get("cfg_scale", d.get("guidance_scale")),
                          "image_reference": json.dumps({"image_url": image}) if image else None}
                # the card's own request fields fill in what isn't set above, and never replace it
                for k, v in _request_fields(d.get("request"), frames, fps, bool(image)).items():
                    if fields.get(k) is None:
                        fields[k] = v
                data, ctype = _multipart(fields)
                code, raw = self._request("POST", "/v1/videos", data, {"Content-Type": ctype}, timeout=120)
            remote = _json_of(raw).get("id")
            if code not in (200, 201, 202) or not remote:
                raise MediaError(f"{e['title']} didn't take the video: {_why(raw, code)}", reason="upstream")
        except Exception:
            with self._jobs_lock:
                self._jobs.pop(job["id"], None)
            raise
        job["remote"] = str(remote)
        threading.Thread(target=self._follow, args=(job,), daemon=True).start()
        self.engine.activity(f"{self.tab}: {by} asked {e['title']} for a video ({job['seconds']:g} s, {size})")
        return {"id": job["id"]}

    def _follow(self, job: dict):
        """Poll the server's job until it's done, then keep the video in the state dir (sd-server sends it with its
        last answer; vLLM-Omni has it fetched from /content, then forgets it)."""
        rid = job["remote"]
        sd = job["kind"] == "sdcpp"
        deadline = time.time() + VIDEO_TIMEOUT_S
        misses = 0
        try:
            while True:
                time.sleep(POLL_S)
                code, raw = self._request("GET", f"/sdcpp/v1/jobs/{rid}" if sd else f"/v1/videos/{rid}", timeout=30)
                if code is None:
                    misses += 1
                    if misses >= 20 or not (self.server(fresh=True) or {}).get("alive"):
                        raise MediaError("The video server stopped before the video was done.")
                    continue
                misses = 0
                d = _json_of(raw)
                status = d.get("status")
                if status in ("failed", "cancelled") or (code >= 400 and code != 404):
                    raise MediaError(_why(raw, code) if not isinstance(d.get("error"), dict) else
                                     str(d["error"].get("message") or d["error"].get("code") or status))
                if code == 404:
                    raise MediaError("The video server forgot the job (did it restart?).")
                if status == "completed":
                    self._save(job, d)
                    return
                job["state"] = "running" if status in ("generating", "in_progress") else "queued"
                p = d.get("progress")
                if isinstance(p, dict):          # sd-server: the stage, and how far into it
                    job["stage"] = p.get("stage")
                    if isinstance(p.get("total"), int) and p["total"] > 0 and isinstance(p.get("completed"), int):
                        job["progress"] = int(100 * p["completed"] / p["total"])
                elif isinstance(p, (int, float)) and not isinstance(p, bool):
                    job["progress"] = int(p)
                if time.time() > deadline:
                    raise MediaError(f"The video wasn't done after {VIDEO_TIMEOUT_S // 3600} hours.")
        except Exception as ex:  # noqa: BLE001 — said on the job
            job["error"] = str(ex) if isinstance(ex, engine_mod.SwapFailed) else f"{type(ex).__name__}: {ex}"
            job["state"] = "failed"
            job["finished"] = time.time()

    def _save(self, job: dict, d: dict):
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        if job["kind"] == "sdcpp":
            result = d.get("result") or {}
            try:
                data = base64.b64decode(result.get("b64_json") or "", validate=True)
            except ValueError:
                data = b""
            if not data:
                raise MediaError("The video server finished without a video.")
            mime = str(result.get("mime_type") or "video/webm")
            if mime not in _VIDEO_EXT:
                mime = "video/webm"
            dest = self.jobs_dir / f"{job['id']}.{_VIDEO_EXT[mime]}"
            dest.write_bytes(data)
            if result.get("frame_count") and result.get("fps"):
                job["seconds"] = round(int(result["frame_count"]) / float(result["fps"]), 2)
        else:
            mime = "video/mp4"
            dest = self.jobs_dir / f"{job['id']}.mp4"
            req = urllib.request.Request(f"{self.url()}/v1/videos/{job['remote']}/content",
                                         headers={"Authorization": f"Bearer {self.engine.key}"})
            try:
                with NO_PROXY.open(req, timeout=300) as r, open(dest, "wb") as fh:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        fh.write(chunk)
            except (OSError, ValueError) as ex:
                dest.unlink(missing_ok=True)
                raise MediaError(f"Couldn't fetch the finished video: {ex}") from ex
            self._request("DELETE", f"/v1/videos/{job['remote']}", timeout=30)    # it's kept here now
        job.update(file=str(dest), mime=mime, state="done", progress=100, finished=time.time())

    def video_job(self, jid: str) -> dict | None:
        job = self._jobs.get(jid)
        if not job:
            return None
        return {"id": jid, "key": job["key"], "title": job["title"], "state": job["state"],
                "progress": job["progress"], "stage": job["stage"], "seconds": job["seconds"], "error": job["error"],
                "content": f"/api/media/jobs/{jid}/content", "mime": job["mime"], "size": job.get("size"),
                "fps": job.get("fps"), "frames": job.get("frames"), "seed": job["seed"], "prompt": job["prompt"],
                "lyrics": job.get("lyrics"), "section": self.section, "program": job.get("program"),
                "attempts": job.get("attempts"), "form": job.get("form"),
                "created": job["created"], "finished": job["finished"]}

    def job_content(self, jid: str) -> tuple[Path, str] | None:
        """(the finished video's file, its type), or None."""
        job = self._jobs.get(jid)
        if not job or job["state"] != "done" or not job.get("file"):
            return None
        p = Path(job["file"])
        return (p, job["mime"] or "video/mp4") if p.is_file() else None

    # ── making music (DGX Spark): a song is a job, followed in the background, its file kept ──
    def begin_music(self, body: dict, by: str = "the page") -> dict:
        """Ask the music model running here for a song: {"prompt" (the style), "lyrics"?, "seconds"?, "seed"?}.
        Returns {"id"} at once; the job runs in the background and its file is kept until it's one of the oldest of
        MAX_JOBS."""
        if self.section != "music":
            raise ValueError("Songs are made on the Music tab.")
        e = self._running_entry()
        d = e.get("defaults") or {}
        prompt = str(body.get("prompt") or "").strip()
        lyrics = str(body.get("lyrics") or "").strip()
        if not prompt and not lyrics:
            raise ValueError("Say what the music should sound like (and give lyrics for a song with vocals).")
        if len(prompt) > 4000 or len(lyrics) > 12000:
            raise ValueError("That's too long: the style is 4,000 characters at most, the lyrics 12,000.")
        if lyrics and not e.get("vocals"):
            raise ValueError(f"{e['title']} makes instrumental music only: leave the lyrics empty.")
        if not prompt and e.get("api") == "vllm-omni-generate":
            raise ValueError("Say what the music should sound like.")
        top = float(e.get("max_seconds") or MUSIC_MAX_S)
        try:
            seconds = float(body["seconds"]) if body.get("seconds") not in (None, "") else float(d.get("seconds") or 30)
        except (TypeError, ValueError):
            raise ValueError("seconds is a number.") from None
        if not 1 <= seconds <= top:
            raise ValueError(f"{e['title']} makes 1 to {top:g} seconds of music.")
        seed = _whole(body.get("seed"), random.randrange(2 ** 31 - 1), 0, 2 ** 31 - 1, "seed")
        job = {"id": uuid.uuid4().hex[:12], "key": e["key"], "title": e["title"], "kind": e.get("kind"),
               "api": self.contract(e), "remote": None, "state": "queued", "progress": None, "stage": None,
               "error": None, "created": time.time(), "finished": None, "seconds": seconds, "seed": seed,
               "prompt": prompt[:300], "lyrics": lyrics[:600], "file": None, "mime": None, "by": by}
        self._keep_job(job)
        threading.Thread(target=self._make_music, args=(job, e, prompt, lyrics), daemon=True).start()
        self.engine.activity(f"{self.tab}: {by} asked {e['title']} for {seconds:g} s of music")
        return {"id": job["id"]}

    def _make_music(self, job: dict, e: dict, prompt: str, lyrics: str):
        d = e.get("defaults") or {}
        try:
            job["state"] = "running"
            if engine_mod.DEMO:
                time.sleep(1.0)
                data, mime = demo_wav(job["seed"], min(job["seconds"], 8.0)), "audio/wav"
            elif job["api"] == "acestep":
                data, mime = self._acestep(job, e, prompt, lyrics)
            elif job["api"] == "vllm-omni-generate":
                payload = {"model": self.served_id(e), "input": prompt, "audio_length": job["seconds"],
                           "seed": job["seed"], "response_format": "wav"}
                for k in ("num_inference_steps", "guidance_scale", "negative_prompt"):
                    if d.get(k) is not None:
                        payload[k] = d[k]
                data, mime = self._audio_post("/v1/audio/generate", payload, e)
            else:   # vllm-omni-speech: MiniMax Music 3, YuE2 — lyrics in "input", the style in "instructions"
                rate = float(e.get("frames_per_second") or 25)
                payload = {"model": self.served_id(e), "input": lyrics or prompt, "instructions": prompt or None,
                           "seed": job["seed"], "max_new_tokens": max(250, int(job["seconds"] * rate)),
                           "response_format": "wav"}
                for k, v in (d.get("request") or {}).items():
                    payload.setdefault(k, v)
                payload = {k: v for k, v in payload.items() if v is not None}
                data, mime = self._audio_post("/v1/audio/speech", payload, e)
            self.jobs_dir.mkdir(parents=True, exist_ok=True)
            dest = self.jobs_dir / f"{job['id']}.{_AUDIO_EXT.get(mime, 'wav')}"
            dest.write_bytes(data)
            length = wav_seconds(data)
            if length:
                job["seconds"] = round(length, 1)
            job.update(file=str(dest), mime=mime, state="done", progress=100, finished=time.time())
        except Exception as ex:  # noqa: BLE001 — said on the job
            job["error"] = str(ex) if isinstance(ex, engine_mod.SwapFailed) else f"{type(ex).__name__}: {ex}"
            job["state"] = "failed"
            job["finished"] = time.time()

    def _audio_post(self, path: str, payload: dict, e: dict) -> tuple[bytes, str]:
        """vLLM-Omni's audio endpoints answer with the audio itself."""
        code, raw = self._request("POST", path, json.dumps(payload).encode(), {"Content-Type": "application/json"},
                                  timeout=MUSIC_TIMEOUT_S)
        if code != 200:
            raise MediaError(f"{e['title']} couldn't make the music: {_why(raw, code)}", reason="upstream")
        mime = audio_type(raw)
        if not mime:
            raise MediaError(f"{e['title']} answered without audio.", reason="upstream")
        return raw, mime

    def _acestep(self, job: dict, e: dict, prompt: str, lyrics: str) -> tuple[bytes, str]:
        """ACE-Step 1.5's API: /release_task, then /query_result until status 1 (2: failed), then the file at
        /v1/audio?path=…. Every answer is wrapped as {"data", "code", "error"}; a result is a JSON string."""
        d = e.get("defaults") or {}
        body = {"prompt": prompt, "lyrics": lyrics or "[Instrumental]", "audio_duration": job["seconds"],
                "audio_format": "wav", "seed": job["seed"], "use_random_seed": False, "batch_size": 1,
                "thinking": bool(d.get("thinking", False)), "inference_steps": int(d.get("steps") or 8)}
        for k in ("vocal_language", "guidance_scale", "shift", "infer_method", "model"):   # the XL base sets its own
            if d.get(k) is not None:
                body[k] = d[k]
        code, raw = self._request("POST", "/release_task", json.dumps(body).encode(),
                                  {"Content-Type": "application/json"}, timeout=60)
        task = (_json_of(raw).get("data") or {}).get("task_id") if code == 200 else None
        if not task:
            raise MediaError(f"{e['title']} didn't take the song: {_why(raw, code)}", reason="upstream")
        job["remote"] = str(task)
        deadline = time.time() + MUSIC_TIMEOUT_S
        misses = 0
        while True:
            time.sleep(POLL_S)
            code, raw = self._request("POST", "/query_result", json.dumps({"task_id_list": [task]}).encode(),
                                      {"Content-Type": "application/json"}, timeout=30)
            if code is None:
                misses += 1
                if misses >= 20 or not (self.server(fresh=True) or {}).get("alive"):
                    raise MediaError("The music server stopped before the song was done.")
                continue
            misses = 0
            items = _json_of(raw).get("data") or []
            item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
            status = item.get("status")
            if status == 2:
                raise MediaError(f"{e['title']} couldn't make the song.", reason="upstream")
            if status == 1:
                result = item.get("result")
                if isinstance(result, str):
                    try:
                        result = json.loads(result)
                    except ValueError:
                        result = []
                first = result[0] if isinstance(result, list) and result else result
                path = (first or {}).get("file") if isinstance(first, dict) else None
                if not path:
                    raise MediaError(f"{e['title']} finished without a file.", reason="upstream")
                if not str(path).startswith("/"):
                    path = "/" + str(path)
                if not str(path).startswith("/v1/audio"):
                    path = "/v1/audio?path=" + urllib.parse.quote(str(path))
                code, data = self._request("GET", str(path), timeout=300)
                mime = audio_type(data) if code == 200 else None
                if not mime:
                    raise MediaError(f"Couldn't fetch the finished song ({_why(data, code)}).", reason="upstream")
                return data, mime
            if time.time() > deadline:
                raise MediaError(f"The song wasn't done after {MUSIC_TIMEOUT_S // 60} minutes.")


    # ── making 3D models (DGX Spark): Dust writes a Sand3D program, the executor builds the GLB ──
    def begin_3d(self, body: dict, by: str = "the page") -> dict:
        """Ask the Dust model running here for a 3D asset: {"prompt"} or {"images": [1–4 data URLs]}, "form" (parts |
        flat), "joints", "largest_dimension" (mm). Returns {"id"}; the job writes the program, runs it in the executor
        container and keeps the GLB."""
        if self.section != "threed":
            raise ValueError("3D models are made on the 3D tab.")
        e = self._running_entry()
        prompt = str(body.get("prompt") or "").strip()
        images = body.get("images") or []
        if not isinstance(images, list):
            raise ValueError("images is a list of pictures.")
        top = int(e.get("max_images") or 4)
        if len(images) > top:
            raise ValueError(f"{e['title']} takes {top} pictures at most (views of the same object).")
        for img in images:
            head, comma, encoded = img.partition(",") if isinstance(img, str) else ("", "", "")
            if not comma or head not in _IMAGE_URL_HEADS or not encoded or len(img) > MAX_IMAGE_URL:
                raise ValueError("Each picture must be a PNG, JPEG or WebP data URL (24 MB at most).")
        if images and prompt:
            raise ValueError("Dust works from words or from pictures, not both: leave one of them empty.")
        if not images and not prompt:
            raise ValueError("Describe the object, or give one to four pictures of it.")
        if len(prompt) > 4000:
            raise ValueError("That description is too long (4,000 characters at most).")
        form = str(body.get("form") or "parts")
        if form not in ("parts", "flat"):
            raise ValueError("form is parts or flat.")
        size = body.get("largest_dimension")
        if size not in (None, ""):
            try:
                size = float(size)
            except (TypeError, ValueError):
                raise ValueError("largest_dimension is a number of millimetres.") from None
            if not 1 <= size <= 100000:
                raise ValueError("largest_dimension is between 1 mm and 100 m.")
        else:
            size = None
        job = {"id": uuid.uuid4().hex[:12], "key": e["key"], "title": e["title"], "kind": e.get("kind"),
               "remote": None, "state": "queued", "progress": None, "stage": None, "error": None,
               "created": time.time(), "finished": None, "seconds": None, "seed": None, "prompt": prompt[:300],
               "form": form, "file": None, "mime": None, "by": by, "program": None, "attempts": 0}
        self._keep_job(job)
        threading.Thread(target=self._make_3d, args=(job, e, prompt, images, form, bool(body.get("joints")), size),
                         daemon=True).start()
        self.engine.activity(f"{self.tab}: {by} asked {e['title']} for a 3D model "
                             f"({'from ' + str(len(images)) + ' picture(s)' if images else 'from words'})")
        return {"id": job["id"]}

    @staticmethod
    def dust_header(form: str, joints: bool, size: float | None) -> str:
        """The first line of a Dust prompt, as the model card writes it: compact, keys in this order."""
        head = {"task": "generate", "lang": "sand3d", "version": "1.x.x", "form": form, "joints": joints}
        if size is not None:
            head["largest_dimension"] = round(size, 1) if size != int(size) else int(size)
        return json.dumps(head, separators=(",", ":"))

    def dust_messages(self, prompt: str, images: list, form: str, joints: bool, size: float | None) -> list:
        head = self.dust_header(form, joints, size)
        if images:
            content = [{"type": "text", "text": head + "\n\n"}]
            for i, img in enumerate(images):
                content.append({"type": "image_url", "image_url": {"url": img}})
                if i < len(images) - 1:
                    content.append({"type": "text", "text": "\n"})
        else:
            content = head + "\n\n" + prompt
        return [{"role": "system", "content": DUST_SYSTEM}, {"role": "user", "content": content}]

    def _make_3d(self, job: dict, e: dict, prompt: str, images: list, form: str, joints: bool, size: float | None):
        t0 = time.time()
        try:
            job["state"] = "running"
            if engine_mod.DEMO:
                time.sleep(1.0)
                job["program"] = "# the demo has no Dust model: a cube stands in\n"
                self._keep_3d(job, demo_glb(), t0)
                return
            messages = self.dust_messages(prompt, images, form, joints, size)
            last = ""
            for n, temp in enumerate(DUST_TEMPERATURES, 1):
                job["attempts"] = n
                job["stage"] = "writing the program" + (f" (try {n}, warmer)" if n > 1 else "")
                payload = {"model": self.served_id(e), "messages": messages, "temperature": temp,
                           "max_tokens": int((e.get("defaults") or {}).get("max_tokens") or 15000)}
                code, raw = self._request("POST", "/v1/chat/completions", json.dumps(payload).encode(),
                                          {"Content-Type": "application/json"}, timeout=1800)
                if code != 200:
                    raise MediaError(f"{e['title']} couldn't write the program: {_why(raw, code)}", reason="upstream")
                choices = _json_of(raw).get("choices") or []
                program = ((choices[0] if choices else {}).get("message") or {}).get("content") or ""
                if not program.strip():
                    last = "the model wrote nothing"
                    continue
                job["program"] = program[:60000]
                job["stage"] = "building the mesh (Blender)"
                ok, glb, why = self._execute_program(job, e, program, form)
                if ok:
                    self._keep_3d(job, glb, t0)
                    return
                last = why
            raise MediaError(f"The program didn't build a model after {len(DUST_TEMPERATURES)} tries: {last}")
        except Exception as ex:  # noqa: BLE001 — said on the job
            job["error"] = str(ex) if isinstance(ex, engine_mod.SwapFailed) else f"{type(ex).__name__}: {ex}"
            job["state"] = "failed"
            job["finished"] = time.time()

    def _execute_program(self, job: dict, e: dict, program: str, form: str) -> tuple[bool, bytes, str]:
        """Run one Sand3D program in the executor container: no network, no capabilities, a memory and process cap,
        nothing of the box but its own work folder. (whether it built a GLB, the GLB, why not)."""
        image = e.get("executor")
        if not image:
            return False, b"", "the catalog entry names no executor image"
        work = self.jobs_dir / f"{job['id']}-work"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        os.chmod(work, 0o777)                  # the executor runs as its own unprivileged user
        (work / "program.py").write_text(program, encoding="utf-8")
        (work / "job.json").write_text(json.dumps({"form": form if form in ("parts", "flat") else "auto",
                                                   "timeout": DUST_EXEC_TIMEOUT_S - 120}), encoding="utf-8")
        try:
            rc, out = sh(["docker", "run", "--rm", "--platform", "linux/amd64", "--network", "none",
                          "--memory", "8g", "--pids-limit", "512", "--cap-drop", "ALL",
                          "--security-opt", "no-new-privileges", "-v", f"{work}:/work", image,
                          "python", "-I", "-c", DUST_DRIVER], timeout=DUST_EXEC_TIMEOUT_S)
            try:
                res = json.loads((work / "result.json").read_text())
            except (OSError, ValueError):
                tail = (out or "").strip().splitlines()[-3:]
                hint = " (is x86-64 emulation set up? Provisioning tab)" if "exec format" in (out or "") else ""
                return False, b"", f"the executor failed (exit {rc}){hint}: {' '.join(tail)[:400]}"
            if res.get("ok") and (work / "mesh.glb").is_file():
                return True, (work / "mesh.glb").read_bytes(), ""
            return False, b"", f"{res.get('status')}: {(res.get('error') or res.get('log') or '')[-300:]}"
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _keep_3d(self, job: dict, glb: bytes, t0: float):
        if glb[:4] != b"glTF":
            raise MediaError("The executor answered without a GLB.")
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        dest = self.jobs_dir / f"{job['id']}.glb"
        dest.write_bytes(glb)
        job.update(file=str(dest), mime="model/gltf-binary", state="done", progress=100, stage=None,
                   seconds=round(time.time() - t0, 1), finished=time.time())


def demo_glb() -> bytes:
    """A unit cube as a GLB (one mesh, one material): what the demo's 3D tab makes."""
    pos = [(-.5, -.5, -.5), (.5, -.5, -.5), (.5, .5, -.5), (-.5, .5, -.5),
           (-.5, -.5, .5), (.5, -.5, .5), (.5, .5, .5), (-.5, .5, .5)]
    idx = [0, 2, 1, 0, 3, 2, 4, 5, 6, 4, 6, 7, 0, 1, 5, 0, 5, 4, 3, 7, 6, 3, 6, 2, 0, 4, 7, 0, 7, 3, 1, 2, 6, 1, 6, 5]
    vb = b"".join(struct.pack("<3f", *v) for v in pos)
    ib = b"".join(struct.pack("<H", i) for i in idx)
    ib += b"\0" * (-len(ib) % 4)
    gltf = {"asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0}],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1, "material": 0}]}],
            "materials": [{"pbrMetallicRoughness": {"baseColorFactor": [0.37, 0.62, 0.53, 1]}}],
            "buffers": [{"byteLength": len(vb) + len(ib)}],
            "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(vb)},
                            {"buffer": 0, "byteOffset": len(vb), "byteLength": len(ib)}],
            "accessors": [{"bufferView": 0, "componentType": 5126, "count": 8, "type": "VEC3",
                           "min": [-.5, -.5, -.5], "max": [.5, .5, .5]},
                          {"bufferView": 1, "componentType": 5123, "count": len(idx), "type": "SCALAR"}]}
    js = json.dumps(gltf, separators=(",", ":")).encode()
    js += b" " * (-len(js) % 4)
    binc = vb + ib
    body = struct.pack("<I4s", len(js), b"JSON") + js + struct.pack("<I4s", len(binc), b"BIN\0") + binc
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body


def audio_type(data: bytes) -> str | None:
    """The audio type of `data` from its first bytes (WAV, MP3, FLAC, Ogg), or None."""
    if len(data) < 12:
        return None
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[:4] == b"fLaC":
        return "audio/flac"
    if data[:4] == b"OggS":
        return "audio/ogg"
    if data[:3] == b"ID3" or (data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    return None


def wav_seconds(data: bytes) -> float | None:
    """A WAV's length in seconds from its fmt and data chunks, or None."""
    if audio_type(data) != "audio/wav":
        return None
    pos, rate, block = 12, None, None
    while pos + 8 <= len(data):
        tag, size = data[pos:pos + 4], struct.unpack("<I", data[pos + 4:pos + 8])[0]
        if tag == b"fmt " and size >= 16:
            _, channels, rate, _, block = struct.unpack("<HHIIH", data[pos + 8:pos + 22])
        elif tag == b"data" and rate and block:
            size = min(size, len(data) - pos - 8) if size != 0xFFFFFFFF else len(data) - pos - 8
            return size / (rate * block)
        pos += 8 + size + (size & 1)
    return None


def demo_wav(seed: int, seconds: float) -> bytes:
    """A short tune for the demo: a few notes of a pentatonic scale picked by `seed`, as 16-bit mono WAV."""
    import math
    rate = 22050
    rnd = random.Random(seed)
    scale = [261.63, 293.66, 329.63, 392.0, 440.0, 523.25]
    notes = [rnd.choice(scale) for _ in range(max(1, int(seconds * 2)))]
    per = int(rate * seconds / len(notes))
    frames = bytearray()
    for f in notes:
        for i in range(per):
            env = min(1.0, i / 400) * max(0.0, 1 - i / per)
            frames += struct.pack("<h", int(9000 * env * math.sin(2 * math.pi * f * i / rate)))
    head = b"RIFF" + struct.pack("<I", 36 + len(frames)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate,
                                                                                         rate * 2, 2, 16)
    return head + b"data" + struct.pack("<I", len(frames)) + bytes(frames)


def overview(engine) -> dict:
    """GET /api/media: both tabs, and the memory there is."""
    mem = meminfo(engine)
    out: dict = {s: getattr(engine, s).status() for s in SECTIONS}
    memory = {"available_gib": float(mem.get("available") or 0), "total_gib": float(mem.get("total") or 0)}
    if engine.platform == hardware.AMD_STRIX_HALO:
        try:
            gpu = gpu_memory()
        except Exception:  # noqa: BLE001
            gpu = None
        if gpu and gpu.get("total_gib"):
            memory["gpu_total_gib"] = float(gpu["total_gib"])
    out["memory"] = memory
    return out
