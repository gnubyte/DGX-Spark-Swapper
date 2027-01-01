"""Provisioning: detect what is already on the box and install what isn't.

Infrastructure actions depend on the platform:
  both          git, OpenClaw, the HTTPS front (nginx on :11443, checks the API key)
  DGX Spark     Docker with NVIDIA GPU passthrough (+ the two original recipe clones)
  Strix Halo    Vulkan drivers, llama.cpp (Unsloth's build, which has MTP drafts),
                the GPU memory limit (how much RAM the integrated GPU may map)

Each model in the catalog also has an install action, "model:<key>", driven by
the steps in its catalog entry (clone a recipe, run its prepare script, pull an
image, download GGUF files from Hugging Face …). Every action is a Job you can
kick off from the UI; it streams its own log like a model swap. `report()`
returns a live presence snapshot of the infrastructure actions.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

import dsv41
import fetch
import hardware
import winplat
from engine import DEMO, FRONT_CONF, FRONT_MARK, Job, SwapFailed, key_digest, meminfo, port_open, sh
from storage import Storage, StorageError

LLAMACPP_REPO = "unslothai/llama.cpp"
# stable-diffusion.cpp's sd-server (the Images and Video tabs on a Strix Halo): one pinned release, its Vulkan build
# for each OS, checked against the sha256 GitHub publishes for it (the release API's "digest").
SDCPP_REPO = "leejet/stable-diffusion.cpp"
SDCPP_TAG = "master-1204-682da3a"
SDCPP_ASSETS = {   # OS → (asset, bytes, sha256)
    "windows": ("sd-master-682da3a-bin-win-vulkan-x64.zip", 32536929,
                "d78ffb51b56a9a37ff9536438c440f00a824ba8a2a509f64e92268b2d9709224"),
    "linux": ("sd-master-682da3a-bin-Linux-Ubuntu-26.04-x86_64-vulkan.zip", 50894652,
              "df4a88cf81f4c749ec50f67e4d5ba4ded4a66d25793d231236b3375e0fc44a07"),
}
# spark-attic's own installer verifies this exact release tarball again, including every file in it.
ATTIC_VERSION = "0.1.9"
ATTIC_URL = f"https://github.com/bertholomus/spark-attic/releases/download/v{ATTIC_VERSION}"
ATTIC_INSTALL_SHA256 = "3bb866fbc7658526fd7f71533fbaf477767f2780453adb35f6a238a49d343019"
ATTIC_TARBALL_SHA256 = "950ba0a9d3436890c697838e33b51b212f6078ac6b59ff48bc24b2d573e0aa7c"
ATTIC_TARBALL = f"spark-attic-{ATTIC_VERSION}-aarch64.tar.gz"
_PROGRESS = re.compile(r"\d+(\.\d+)?%|\d+(\.\d+)?\s*[KMGT]i?B/s|\bETA\b", re.I)

INFRA = {
    "git": ("git", "Needed to fetch the model recipes and OpenClaw."),
    "docker": ("Docker + NVIDIA GPU passthrough", "Hosts the model containers."),
    "amd64": ("x86-64 emulation (QEMU)", "Ubuntu's qemu-user-static, so a container built for x86-64 runs on the Spark's "
                                        "Arm cores: the 3D tab's Blender step (bpy has no Arm build for Linux). Optional."),
    "crashsafety": ("Crash safety", "Optional. Makes a box that runs out of memory recover and leave evidence instead "
                                    "of freezing: the kernel reclaims memory earlier (vm.min_free_kbytes raised to at "
                                    "least 512 MiB, vm.watermark_scale_factor 20), a task stuck in the kernel for 5 "
                                    "minutes panics (kernel.hung_task_panic, hung_task_timeout_secs 300) and the box "
                                    "reboots 3 minutes later (kernel.panic 180: the SoC cools first, since a warm "
                                    "reboot right after a heavy GPU load can latch the GPU), the journal is kept on "
                                    "disk and synced every 15 s, and time is kept by chrony (it replaces "
                                    "systemd-timesyncd, whose NTP servers are carried over) without rtcsync, so the "
                                    "kernel never writes the hardware clock (a GB10 firmware fault can leave the GPU "
                                    "stuck near 611 MHz after such a write). A soft lockup (a CPU busy in the kernel "
                                    "for 20 s, as when ~110 GiB of GPU memory is torn down) still only logs a warning. "
                                    "The cost: about 1 GiB less memory for the models' KV caches and pools. Undo: "
                                    "delete /etc/sysctl.d/60-spark-swapper-crash.conf and the journald drop-in."),
    "dsv41_host": ("DeepSeek 1214 host setup (headless + spark-attic)",
                   "Required by DeepSeek V4.1 Flash 1214's one-Spark TensorFold recipe. Changes the Spark's default "
                   "boot target to headless multi-user.target, adds kho=off to GRUB, applies the recipe's three GB10 "
                   "memory sysctls, and installs spark-attic 0.1.9 to lend 2,044 MiB of display memory. A reboot is "
                   "needed when the desktop is running; the pinned attic install finishes automatically on that boot. "
                   "Nothing else memory-heavy may run beside this model. Undo the boot changes in /etc/default/grub "
                   "and systemctl set-default graphical.target; remove /etc/sysctl.d/90-gb10-unified-memory.conf and "
                   "run spark-attic uninstall to remove the lender."),
    "sglang_recipe": ("Qwen3.8 27B (SGLang) recipe", "MiaAI-Lab/Qwen3.8-27B-SGLang-DGX-Spark"),
    "flash_recipe": ("Qwen3.8 Flash Next (vLLM) recipe", "MiaAI-Lab/Qwen3.8-Flash-Next-Single-DGX-Spark"),
    "vulkan": ("AMD GPU drivers (Vulkan)", "Mesa's RADV driver, which llama.cpp uses to run models on the Radeon 8060S."),
    "llamacpp": ("llama.cpp (Vulkan, with MTP drafts)", "Unsloth's prebuilt llama.cpp — it has the MTP drafting the Qwen3.8 recipes need. Checksum-verified."),
    "sdcpp": ("stable-diffusion.cpp (Vulkan)", f"sd-server {SDCPP_TAG}, which runs the picture and video models on the Images and Video tabs. Checksum-verified."),
    "gpumem": ("GPU memory limit", "Lets the GPU map up to ~108 GiB of the 128 GB, which Qwen3.8 Flash Next needs. Changes a boot setting; takes effect after a reboot."),
    "openclaw": ("OpenClaw", "Agent gateway; the Swapper repoints it at the active model."),
    "ssl": ("HTTPS front for the model API", "nginx on :11443 with this page's certificate. It requires the API key, so models without a key of their own aren't open to the network."),
}

ORDER = ["git", "docker", "amd64", "crashsafety", "dsv41_host", "vulkan", "llamacpp", "sdcpp", "gpumem", "sglang_recipe", "flash_recipe", "openclaw", "ssl"]

# The Windows edition: what each of its actions is called on the Provisioning tab
INFRA_WINDOWS = {
    "vulkan": ("AMD graphics driver (Vulkan)", "AMD Software: Adrenalin Edition, whose Vulkan driver llama.cpp runs "
                                                "models on. Install or update it from amd.com/support."),
    "llamacpp": ("llama.cpp (Vulkan, with MTP drafts)", "Unsloth's prebuilt llama.cpp for Windows — it has the MTP "
                                                        "drafting the Qwen models use. Checksum-verified."),
    "sdcpp": ("stable-diffusion.cpp (Vulkan)", f"sd-server {SDCPP_TAG} for Windows, which runs the picture and video "
                                               "models on the Images and Video tabs. Checksum-verified."),
    "gpumem": ("GPU memory", "How much memory the GPU may use: its dedicated memory (Variable Graphics Memory, set in "
                             "AMD Software) plus the shared memory Windows lends it."),
}


class InstallFailed(Exception):
    pass


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _host_apk() -> str:
    """Return the host package manager: 'apt' or 'apk' (best guess)."""
    if Path("/etc/debian_version").exists():
        return "apt"
    if Path("/etc/alpine-release").exists():
        return "apk"
    if shutil.which("apt-get"):
        return "apt"
    return "apk"


def nginx_front_conf(cfg: dict, cert: str, key_file: str) -> str:
    """The nginx config for the :11443 front. /v1/ goes to the model server
    (unbuffered, so replies stream) and requires the API key — as a Bearer
    token or an x-api-key header (Anthropic-style clients); everything else
    goes to the OpenClaw gateway, which has its own token."""
    port = int(cfg.get("nginx_port", 11443))
    api = int(cfg.get("api_port", 8888))
    gw = int((cfg.get("openclaw") or {}).get("gateway_port", 18789))
    api_key = str(cfg.get("api_key") or "")
    if api_key and not re.fullmatch(r"[A-Za-z0-9._\-]+", api_key):
        raise InstallFailed("The API key may only use letters, digits, '.', '_' and '-' for the HTTPS front.")
    esc = re.escape(api_key)
    lines = [
        f"{FRONT_MARK} — re-run Provisioning ▸ HTTPS front to regenerate; edits are overwritten.",
        "# HTTPS front for the model API (/v1/, API key required) and the OpenClaw gateway (/).",
        f"# api-key-sha256: {key_digest(api_key) if api_key else 'none'}",
        "map $http_upgrade $swapper_connection_upgrade { default upgrade; '' close; }",
    ]
    if api_key:
        # Regex keys: the token compares case-sensitively (only the word "Bearer"
        # is case-insensitive), and a key like "default" can't collide with
        # map's own keywords.
        lines += [
            f"map $http_authorization $swapper_bearer_ok {{ default 0; \"~^(?i:bearer)[ \\t]+{esc}$\" 1; }}",
            f"map $http_x_api_key $swapper_xkey_ok {{ default 0; \"~^{esc}$\" 1; }}",
        ]
    lines += [
        "server {",
        f"    listen {port} ssl;",
        "    server_name _;",
        f"    ssl_certificate     {cert};",
        f"    ssl_certificate_key {key_file};",
        "    ssl_protocols TLSv1.2 TLSv1.3;",
        "    client_max_body_size 100m;",
        "    location /v1/ {",
    ]
    if api_key:
        lines += [
            "        default_type application/json;",
            '        set $swapper_auth "$swapper_bearer_ok$swapper_xkey_ok";',
            '        if ($swapper_auth = "00") {',
            """            return 401 '{"error":{"message":"Missing or wrong API key (see the Connect tab of Spark Swapper)","type":"invalid_request_error","code":"invalid_api_key"}}';""",
            "        }",
        ]
    lines += [
        f"        proxy_pass http://127.0.0.1:{api};",
        "        proxy_http_version 1.1;",
        "        proxy_set_header Host $host;",
        '        proxy_set_header Connection "";',
        "        proxy_buffering off;",
        "        proxy_request_buffering off;",
        "        proxy_read_timeout 3600s;",
        "        proxy_send_timeout 3600s;",
        "    }",
        "    location / {",
        f"        proxy_pass http://127.0.0.1:{gw};",
        "        proxy_http_version 1.1;",
        "        proxy_set_header Host $host;",
        "        proxy_set_header Upgrade $http_upgrade;",
        "        proxy_set_header Connection $swapper_connection_upgrade;",
        "        proxy_read_timeout 3600s;",
        "    }",
        "}",
        "",
    ]
    return "\n".join(lines)


def grub_with_gpu_limit(text: str, pages: int) -> str:
    """/etc/default/grub with ttm.pages_limit / ttm.page_pool_size set in
    GRUB_CMDLINE_LINUX_DEFAULT (older amdgpu.gttsize values removed)."""
    def fix(m: re.Match) -> str:
        args = [a for a in m.group(2).split()
                if not a.startswith(("ttm.pages_limit=", "ttm.page_pool_size=", "amdgpu.gttsize="))]
        args += [f"ttm.pages_limit={pages}", f"ttm.page_pool_size={pages}"]
        return f'{m.group(1)}"{" ".join(args)}"'
    pattern = re.compile(r'^(GRUB_CMDLINE_LINUX_DEFAULT=)"([^"]*)"', re.M)
    if pattern.search(text):
        return pattern.sub(fix, text, count=1)
    return text.rstrip("\n") + f'\nGRUB_CMDLINE_LINUX_DEFAULT="ttm.pages_limit={pages} ttm.page_pool_size={pages}"\n'


def world_readable(root: Path):
    """Directories 0755 and files at least 0644 under `root`: the sandboxed
    llama-server (a throwaway user) has to read the weights and the build. (Windows
    has no such sandbox: llama-server runs as the signed-in user.)"""
    if winplat.ON_WINDOWS or not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        os.chmod(dirpath, 0o755)
        for name in filenames:
            f = os.path.join(dirpath, name)
            if not os.path.islink(f):
                os.chmod(f, os.stat(f).st_mode | 0o444)


class Installer:
    def __init__(self, engine):
        self.engine = engine
        self.cfg = engine.cfg
        self.job: Job | None = None
        self._lock = threading.Lock()
        self.storage = Storage(engine)

    @property
    def platform(self) -> str:
        return self.engine.platform

    @property
    def infra_actions(self) -> list[str]:
        if winplat.IS_WINDOWS:
            # no git, Docker, nginx front or OpenClaw on Windows: the driver, llama.cpp, sd.cpp and the GPU's memory
            return ["vulkan", "llamacpp", "sdcpp", "gpumem"]
        if self.platform == hardware.AMD_STRIX_HALO:
            keep = {"git", "vulkan", "llamacpp", "sdcpp", "gpumem", "openclaw", "ssl"}
        else:
            keep = {"git", "docker", "amd64", "crashsafety", "dsv41_host", "sglang_recipe", "flash_recipe", "openclaw", "ssl"}
        return [a for a in ORDER if a in keep]

    @property
    def ACTIONS(self) -> set[str]:
        models = {f"model:{k}" for k, m in self.engine.models.items() if m.get("install")}
        # a card's other builds install on their own: "model:<key>@<variant>" (Flash Next's long-context build, the
        # quantizations of a GGUF card — its own one too, for when another is the one chosen)
        variants = {f"model:{k}@{v}" for k, m in self.engine.models.items() for v, x in self.engine.variants_of(m).items()
                    if (x["fields"].get("install") or {}).get("steps")}
        variants |= {f"model:{k}@{b}" for k, m in self.engine.models.items() for b, x in self.engine.builds_of(m).items()
                     if x.get("own") and (m.get("install") or {}).get("steps")}
        return set(self.infra_actions) | models | variants

    # ── config: where things live ──
    @property
    def recipes(self) -> dict:
        return self.cfg.get("recipes", {})

    def recipe_dir(self, which: str) -> Path | None:
        return Path(self.recipes.get(which, {}).get("dir", "")) if self.recipes.get(which) else None

    # ── presence detection ──
    def report(self) -> dict:
        if DEMO:
            demo = {
                "git": {"present": True, "detail": "git version 2.43.0"},
                "docker": {"present": True, "detail": "26.1.0"},
                "amd64": {"present": True, "detail": "qemu-x86_64 registered"},
                "crashsafety": {"present": False, "detail": "not set up: the journal syncs every 5 minutes, "
                                                            "systemd-timesyncd writes the hardware clock"},
                "sglang_recipe": {"present": True, "dir": "/home/demo/Qwen3.8-27B-SGLang-DGX-Spark",
                                  "rev": "a1b2c3d", "git": True, "env": True,
                                  "detail": "cloned at /home/demo/Qwen3.8-27B-SGLang-DGX-Spark (rev a1b2c3d)"},
                "flash_recipe": {"present": False, "dir": "/home/demo/Qwen3.8-Flash-Next-Single-DGX-Spark",
                                 "detail": "directory missing"},
                "vulkan": {"present": True, "detail": "AMD Radeon 8060S Graphics (RADV GFX1151)"},
                "llamacpp": {"present": True, "detail": "b11541-mix-2500203 (Vulkan, MTP drafts)"},
                "sdcpp": {"present": True, "tag": SDCPP_TAG, "detail": f"{SDCPP_TAG} (Vulkan)"},
                "gpumem": {"present": True, "detail": "The GPU may use 108 GiB (enough for every model here)."},
                "openclaw": {"present": True, "running": True, "detail": "openclaw 1.4.2"},
                "ssl": {"present": True, "swapper_cert": True, "nginx_up": True, "nginx_configured": True,
                        "ours": True, "port": 11443, "detail": "nginx on :11443, API key required"},
            }
            out = {a: demo.get(a, {"present": True, "detail": "demo"}) for a in self.infra_actions}
        else:
            out = {}
            for a in self.infra_actions:
                try:
                    out[a] = getattr(self, f"_state_{a}")()
                except Exception as e:  # noqa: BLE001 — one broken probe must not hide the rest
                    out[a] = {"present": False, "detail": f"couldn't check: {e}"}
        for i, a in enumerate(self.infra_actions):
            label, desc = (INFRA_WINDOWS if winplat.IS_WINDOWS else {}).get(a) or INFRA[a]
            out[a].setdefault("label", label)
            out[a].setdefault("desc", desc)
            out[a]["order"] = i
        return out

    def check(self, action: str) -> dict:
        if DEMO:
            return {"present": True, "detail": "demo"}
        return getattr(self, f"_state_{action}")()

    def _state_git(self) -> dict:
        return self._have("git")

    @staticmethod
    def _have(bin_: str) -> dict:
        rc, out = sh([bin_, "--version"], timeout=10)
        present = rc == 0
        line = out.splitlines()[0] if out and rc == 0 else ""
        return {"present": present, "detail": line or ("found" if present else "not found")}

    def _state_docker(self) -> dict:
        rc, out = sh(["docker", "version", "--format", "{{.Server.Version}}"], timeout=15)
        if rc != 0:
            # docker binary there but daemon down / nvidia not configured?
            rc2, _ = sh(["which", "docker"], timeout=5)
            if rc2 == 0:
                return {"present": True, "detail": "installed but daemon not answering"}
            return {"present": False, "detail": "not installed"}
        return {"present": True, "detail": out}

    def _state_sglang_recipe(self) -> dict:
        return self._recipe_state("sglang_recipe")

    def _state_flash_recipe(self) -> dict:
        return self._recipe_state("flash_recipe")

    def _recipe_state(self, which: str) -> dict:
        d = self.recipe_dir(which)
        if not d or not str(d).strip():
            return {"present": False, "dir": None, "detail": "no path configured"}
        d = Path(d)
        if not d.is_dir() or not (d / ".git").is_dir():
            # maybe a plain checkout without git
            if not (d / "start.sh").is_file():
                return {"present": False, "dir": str(d), "detail": "directory missing"}
            return {"present": True, "dir": str(d), "detail": "present (no git)", "git": False}
        rc, out = sh(["git", "-C", str(d), "rev-parse", "--short", "HEAD"], timeout=10)
        rev = out if rc == 0 else "?"
        env = (d / ".env").is_file()
        download = (d / "download.sh").is_file()
        return {"present": True, "dir": str(d), "rev": rev, "git": True,
                "env": env, "download": download,
                "detail": f"cloned at {d} (rev {rev})" + ("" if env else " — .env missing")}

    def _state_openclaw(self) -> dict:
        oc = self.cfg.get("openclaw", {})
        binpath = oc.get("bin")
        present = False
        detail = "not installed"
        if binpath and Path(binpath).exists():
            present = True
            rc, out = sh([binpath, "--version"], timeout=15)
            detail = out.splitlines()[0] if out and rc == 0 else "present"
        else:
            rc, out = sh(["which", "openclaw"], timeout=8)
            if rc == 0:
                present = True
                detail = out
        running = port_open(oc.get("gateway_port", 18789))
        return {"present": present, "running": running, "detail": detail}

    def _state_ssl(self) -> dict:
        ng = self.cfg.get("nginx_port", 11443)
        swapper_cert = Path(os.environ.get("SWAPPER_CONF", "/etc/spark-swapper")) / "tls.crt"
        front = self.engine.front_state()
        nginx_up, ours, enforces = front["up"], front["ours"], front["enforces_key"]
        configured = ours or self._other_front(ng)
        # Our config is written but something else answers the port (another nginx site on it, or a program with TLS
        # of its own): apps pinning this box's certificate are turned away there, and the key may not be checked.
        taken = bool(ours and nginx_up and front.get("served_fingerprint") and not front.get("serving", True))
        if taken:
            holder = self._port_holder(ng)
            detail = (f"something else answers :{ng} with another certificate"
                      + (f" ({holder})" if holder else "") + " — run this again to give the port back to Spark Swapper")
        elif ours and nginx_up and enforces:
            detail = f"nginx on :{ng}, API key required"
        elif ours and nginx_up and not self.engine.key:
            detail = f"nginx on :{ng}; no API key is set in the config, so none is required"
        elif ours and nginx_up:
            detail = f"nginx on :{ng}, but set up for an older API key — run this again"
        elif nginx_up:
            detail = f"something already serves :{ng} (not set up by Spark Swapper — it may not check the API key)"
        elif configured:
            detail = f"configured, but nothing answers on :{ng}"
        else:
            detail = "not set up"
        return {"swapper_cert": swapper_cert.exists(), "nginx_up": nginx_up,
                "nginx_configured": configured, "ours": ours, "port": ng, "enforces_key": enforces,
                "present": bool(ours and nginx_up and not taken and (enforces or not self.engine.key)),
                "detail": detail}

    @staticmethod
    def _other_fronts(port: int) -> list[Path]:
        """The nginx sites other than ours that listen on `port`."""
        found = []
        for p in ("/etc/nginx/sites-enabled/", "/etc/nginx/conf.d/"):
            d = Path(p)
            if not d.is_dir():
                continue
            for f in d.iterdir():
                if f == FRONT_CONF or (d.name == "conf.d" and f.suffix != ".conf"):
                    continue
                try:
                    if re.search(rf"listen[^;]*\b{port}\b", f.read_text(errors="replace")):
                        found.append(f)
                except OSError:
                    continue
        return found

    @classmethod
    def _other_front(cls, port: int) -> bool:
        return bool(cls._other_fronts(port))

    @staticmethod
    def _port_holder(port: int) -> str | None:
        """The program listening on `port` ("nginx", "openclaw-gateway"), from ss; None when it can't tell."""
        rc, out = sh(["ss", "-ltnpH", f"sport = :{port}"], timeout=10)
        hit = re.search(r'users:\(\("([^"]+)"', out or "") if rc == 0 else None
        return hit.group(1) if hit else None

    @staticmethod
    def _set_aside(site: Path, backup_dir: Path) -> Path:
        """Take another nginx site off the model API's port: keep a copy in `backup_dir`, then remove it from nginx
        (a sites-enabled link is just unlinked; its file in sites-available stays)."""
        backup_dir.mkdir(parents=True, exist_ok=True)
        kept = backup_dir / f"{site.parent.name}-{site.name}"
        kept.write_bytes(site.read_bytes())
        site.unlink()
        return kept

    def _state_vulkan(self) -> dict:
        if winplat.ON_WINDOWS:
            return winplat.vulkan_state()
        rc, out = sh(["vulkaninfo", "--summary"], timeout=30)
        if rc == 0:
            names = [n.strip() for n in re.findall(r"deviceName\s*=\s*(.+)", out)]
            gpus = [n for n in names if "llvmpipe" not in n.lower()]
            if gpus:
                return {"present": True, "detail": ", ".join(dict.fromkeys(gpus))}
            return {"present": False, "detail": "Vulkan works but only the software renderer was found"}
        icd = any(Path(p).exists() for p in ("/usr/share/vulkan/icd.d/radeon_icd.x86_64.json",
                                             "/usr/share/vulkan/icd.d/radeon_icd.json"))
        loader = any(Path(p).exists() for p in ("/usr/lib/x86_64-linux-gnu/libvulkan.so.1",
                                                "/usr/lib/libvulkan.so.1", "/usr/lib64/libvulkan.so.1"))
        if icd and loader:
            return {"present": True, "detail": "RADV driver installed (vulkaninfo isn't, so the GPU wasn't listed)"}
        return {"present": False, "detail": "not installed"}

    def _state_llamacpp(self) -> dict:
        info = self.engine.load_state().get("llamacpp") or {}
        exe = self.engine.llama_server()
        if not exe:
            return {"present": False, "detail": "not installed"}
        mtp = self.engine.mtp_supported(exe)
        return {"present": True, "tag": info.get("tag"), "mtp": mtp,
                "detail": f"{info.get('tag', '?')} ({info.get('backend', 'vulkan').capitalize()}"
                          + (", MTP drafts)" if mtp else ", no MTP drafts — update it)")}

    def _state_sdcpp(self) -> dict:
        info = self.engine.load_state().get("sdcpp") or {}
        exe = Path(info.get("bin") or "/nonexistent")
        if not exe.is_file():
            return {"present": False, "detail": "not installed"}
        tag = info.get("tag") or "?"
        if tag != SDCPP_TAG:
            return {"present": False, "tag": tag,
                    "detail": f"{tag} is installed; this Spark Swapper runs {SDCPP_TAG}: install it again"}
        return {"present": True, "tag": tag, "detail": f"{tag} ({info.get('backend', 'vulkan').capitalize()})"}

    def _biggest_gpu_need(self) -> int:
        return max([int(m.get("gpu_gib") or 0) for m in self.engine.models.values()
                    if m["kind"] == "llamacpp"] or [0])

    def _state_gpumem(self) -> dict:
        gpu = hardware.amd_gpu_memory()
        need = self._biggest_gpu_need()
        if winplat.IS_WINDOWS:
            if not gpu:
                return {"present": False, "detail": "couldn't read the GPU's memory (no AMD GPU driver?)"}
            smallest = min([int(m.get("gpu_gib") or 0) for m in self.engine.models.values()
                            if m["kind"] == "llamacpp" and m.get("gpu_gib")] or [0])
            detail = (f"The GPU may use {gpu['total_gib']:.0f} GiB: {gpu['vram_gib']:.0f} GiB dedicated + "
                      f"{gpu['shared_gib']:.0f} GiB shared")
            if gpu["total_gib"] >= need:
                detail += " (enough for every model here)."
            elif gpu["total_gib"] >= smallest:
                detail += (f"; the biggest model here needs about {need} GiB. For it, raise Variable Graphics "
                           "Memory in AMD Software (Performance › Tuning) and restart Windows.")
            else:
                detail += (f"; the models here need {smallest}–{need} GiB. Raise Variable Graphics Memory in AMD "
                           "Software (Performance › Tuning) and restart Windows.")
            return {"present": gpu["total_gib"] >= smallest, "detail": detail, "pending_reboot": False, **gpu}
        pending = False
        try:
            grub = Path("/etc/default/grub").read_text()
            want = re.search(r"ttm\.pages_limit=(\d+)", grub)
            pending = bool(want) and hardware.ttm_pages_limit() != int(want.group(1))
        except OSError:
            pass
        if not gpu:
            return {"present": False, "detail": "couldn't read the GPU's memory limits", "pending_reboot": pending}
        enough = gpu["total_gib"] >= need
        detail = f"The GPU may use {gpu['total_gib']:.0f} GiB"
        detail += " (enough for every model here)." if enough else f"; Qwen3.8 Flash Next needs about {need} GiB."
        if pending:
            detail += " A new limit is set — reboot to apply it."
        return {"present": enough, "detail": detail, "pending_reboot": pending, **gpu}

    # ── jobs ──
    def begin(self, action: str, allow_infra: bool = True) -> Job:
        """Start an install job. With allow_infra False (a non-admin, or an app
        token), a model install won't install missing infrastructure for itself."""
        if action not in self.ACTIONS:
            raise ValueError("unknown action")
        if self.engine.updating():
            raise RuntimeError("Spark Swapper is updating itself — try again in a minute.")
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("An install is already in progress.")
        try:
            if action.startswith("model:"):
                key = action.split(":", 1)[1]
                job = Job(f"install:{action}", None, ["requires", "fetch", "check"])
                base, _, variant = key.partition("@")
                if variant:
                    if self.engine.variant_installed(base, variant):
                        job.kind = "update"
                        job.steps[1]["label"] = "Updating the recipe and preparing it"
                elif self.engine.install_state(key).get("installed"):
                    # installing an installed recipe again pulls its newest version and prepares it (Update recipe…)
                    job.kind = "update"
                    job.steps[1]["label"] = "Updating the recipe and preparing it"
            else:
                job = Job(f"install:{action}", None, ["run"])
                job.steps[0]["label"] = f"Installing {INFRA.get(action, (action,))[0]}"
            self.job = job
            threading.Thread(target=self._run, args=(job, action, allow_infra), daemon=True).start()
            return job
        except Exception:
            self._lock.release()
            raise

    def _run(self, job: Job, action: str, allow_infra: bool = True):
        cur = "run"
        try:
            if action.startswith("model:"):
                self._do_model(job, action.split(":", 1)[1], allow_infra)
            else:
                job.step(cur, "running")
                getattr(self, f"_do_{action}")(job)
                job.step(cur, "done")
            job.state = "done"
        except Exception as e:  # noqa: BLE001
            msg = str(e) if isinstance(e, (SwapFailed, InstallFailed, fetch.FetchError)) else f"{type(e).__name__}: {e}"
            job.say(f"✗ {msg}")
            job.error = msg
            job.state = "failed"
            running = next((s["key"] for s in job.steps if s["state"] == "running"), job.steps[-1]["key"])
            job.step(running, "failed", msg)
        finally:
            job.finished = time.time()
            self.engine.forget_install_cache()
            self.storage.invalidate()
            self._lock.release()

    # ── removing models and what they left ──
    def _begin_job(self, target: str, steps: list[str], work) -> Job:
        """Run `work(job)` as the one installer job: the same lock, log and page panel as an install."""
        if self.engine.updating():
            raise RuntimeError("Spark Swapper is updating itself — try again in a minute.")
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("An install or removal is already in progress.")
        try:
            job = Job(target, None, steps)
            self.job = job
            threading.Thread(target=self._run_work, args=(job, work), daemon=True).start()
            return job
        except Exception:
            self._lock.release()
            raise

    def _run_work(self, job: Job, work):
        try:
            work(job)
            job.state = "done"
        except Exception as e:  # noqa: BLE001
            msg = str(e) if isinstance(e, (SwapFailed, InstallFailed, StorageError, fetch.FetchError)) \
                else f"{type(e).__name__}: {e}"
            job.say(f"✗ {msg}")
            job.error = msg
            job.state = "failed"
            running = next((s["key"] for s in job.steps if s["state"] == "running"), job.steps[-1]["key"])
            job.step(running, "failed", msg)
        finally:
            job.finished = time.time()
            self.engine.forget_install_cache()
            self.storage.invalidate()
            self._lock.release()

    def begin_delete(self, key: str) -> Job:
        """Delete a model: stop and remove its container, then its weights, images and caches that
        no other installed model uses. Refused while it is serving or a switch is running."""
        eng = self.engine
        if key not in eng.models:
            raise ValueError("unknown model")
        plan = self.storage.plan_delete(key)
        if plan["blockers"]:
            raise RuntimeError(" ".join(plan["blockers"]))

        def work(job: Job):
            eng.deleting = key
            try:
                self.storage.delete_model(key, job)
            finally:
                eng.deleting = None
        return self._begin_job(f"delete:{key}", ["scan", "remove", "refresh"], work)

    def begin_remove_other(self, kind: str, name: str) -> Job:
        """Remove something no catalog entry accounts for (an old checkpoint, an unused image, docker's build cache)."""
        if kind not in ("hf", "image", "builder"):
            raise ValueError("unknown kind of thing to remove")
        return self._begin_job(f"delete-other:{kind}:{name}", ["scan", "remove", "refresh"],
                               lambda job: self.storage.delete_other(kind, name, job))

    # ── running things with a live log ──
    def _stream(self, job: Job, argv: list[str], cwd: str | None = None, env: dict | None = None,
                timeout: float = 3600) -> int:
        """Run argv, sending its output to the job log line by line (progress bars
        throttled to one line every 10 s). Kills the process group on timeout."""
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", bufsize=1,
                                    **({"creationflags": winplat.CREATE_NO_WINDOW | winplat.CREATE_NEW_PROCESS_GROUP}
                                       if winplat.ON_WINDOWS else {"start_new_session": True}))
        except (FileNotFoundError, NotADirectoryError, PermissionError) as e:
            raise InstallFailed(f"couldn't run {argv[0]}: {e}") from e
        timed_out = threading.Event()

        def killer():
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out.set()
                if winplat.ON_WINDOWS:
                    proc.kill()
                    return
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    time.sleep(10)
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        threading.Thread(target=killer, daemon=True).start()
        last_progress = 0.0
        with proc.stdout:
            for line in proc.stdout:
                line = line.rstrip()
                if not line:
                    continue
                if _PROGRESS.search(line):
                    now = time.time()
                    if now - last_progress < 10:
                        continue
                    last_progress = now
                job.say(line[-2000:])
        rc = proc.wait()
        if timed_out.is_set():
            raise InstallFailed(f"{' '.join(argv[:3])} didn't finish within {int(timeout / 60)} minutes and was stopped.")
        return rc

    def _apt(self, job: Job, *packages: str):
        if not _is_root():
            raise InstallFailed("Installing packages needs root.")
        env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
        job.say("apt-get update…")
        self._stream(job, ["apt-get", "-o", "DPkg::Lock::Timeout=300", "update", "-q"], env=env, timeout=900)
        job.say(f"apt-get install {' '.join(packages)}…")
        rc = self._stream(job, ["apt-get", "-o", "DPkg::Lock::Timeout=300", "install", "-y", "-q", *packages],
                          env=env, timeout=1800)
        if rc != 0:
            raise InstallFailed(f"apt-get install {' '.join(packages)} failed (exit {rc}).")

    # ── x86-64 emulation (the 3D tab's Blender step) ──
    BINFMT = Path("/proc/sys/fs/binfmt_misc/qemu-x86_64")

    def _state_amd64(self) -> dict:
        """Whether the kernel runs x86-64 programs through QEMU (binfmt_misc), as Docker's --platform linux/amd64 needs
        on an Arm box."""
        if platform.machine().lower() in ("x86_64", "amd64"):
            return {"present": True, "detail": "not needed: this box is x86-64"}
        try:
            text = self.BINFMT.read_text()
        except OSError:
            return {"present": False, "detail": "not installed (x86-64 containers can't run)"}
        on = text.splitlines()[0].strip() == "enabled" if text else False
        return {"present": on, "detail": "qemu-x86_64 registered" if on else "registered but disabled"}

    def _do_amd64(self, job: Job):
        if self._state_amd64()["present"]:
            job.say("x86-64 emulation is already set up.")
            return
        if _host_apk() != "apt":
            raise InstallFailed("x86-64 emulation is set up with apt (qemu-user-static); this host has no apt.")
        self._apt(job, "qemu-user-static", "binfmt-support")
        # the packages register their binfmt entries; make sure the kernel has them now, not only after a reboot
        for cmd in (["systemctl", "restart", "systemd-binfmt"], ["update-binfmts", "--enable", "qemu-x86_64"]):
            rc, out = sh(cmd, timeout=60)
            if out.strip():
                job.say(out[-400:])
        st = self._state_amd64()
        if not st["present"]:
            raise InstallFailed(f"x86-64 emulation still isn't registered ({st['detail']}).")
        job.say("✓ x86-64 containers run now (through QEMU, a few times slower than native).")

    # ── crash safety (unified memory: a box that runs out recovers and leaves evidence) ──
    CRASH_SYSCTL = Path("/etc/sysctl.d/60-spark-swapper-crash.conf")
    CRASH_MIN_FREE_KB = 524288
    # what the file sets besides vm.min_free_kbytes (which is the larger of this and what the kernel has)
    CRASH_SETTINGS = {"vm.watermark_scale_factor": "20", "kernel.hung_task_timeout_secs": "300",
                      "kernel.hung_task_panic": "1", "kernel.panic": "180"}
    MIN_FREE_PROC = Path("/proc/sys/vm/min_free_kbytes")
    SOFTLOCKUP_PROC = Path("/proc/sys/kernel/softlockup_panic")
    CHRONY_CONF = Path("/etc/chrony/chrony.conf")
    CHRONY_SOURCES = Path("/etc/chrony/sources.d/spark-swapper.sources")
    TIMESYNCD_CONF = Path("/etc/systemd/timesyncd.conf")

    def crash_sysctl_text(self) -> str:
        """The sysctl file Crash safety writes: vm.min_free_kbytes never lower than the kernel has now."""
        try:
            current = int(self.MIN_FREE_PROC.read_text().strip())
        except (OSError, ValueError):
            current = 0
        return (
            "# Spark Swapper's crash safety (Provisioning > Crash safety). To undo: delete this file, run sysctl "
            "--system.\n"
            "# Reclaim earlier, so a burst of allocations doesn't stall the box in direct reclaim (about 1 GiB less\n"
            "# memory for the models' KV caches and pools):\n"
            f"vm.min_free_kbytes = {max(current, self.CRASH_MIN_FREE_KB)}\n"
            f"vm.watermark_scale_factor = {self.CRASH_SETTINGS['vm.watermark_scale_factor']}\n"
            "# A task stuck in the kernel for 5 minutes becomes a panic, with the journal and pstore kept, and the box\n"
            "# reboots 3 minutes later instead of waiting for someone to hold the power button. The delay lets the SoC\n"
            "# cool first: a warm reboot right after a heavy GPU load can latch the GB10's GPU near 611 MHz. A soft\n"
            "# lockup (20 s, e.g. tearing down ~110 GiB of GPU memory) is left a warning: no softlockup_panic.\n"
            f"kernel.hung_task_timeout_secs = {self.CRASH_SETTINGS['kernel.hung_task_timeout_secs']}\n"
            f"kernel.hung_task_panic = {self.CRASH_SETTINGS['kernel.hung_task_panic']}\n"
            f"kernel.panic = {self.CRASH_SETTINGS['kernel.panic']}\n")

    @staticmethod
    def sysctl_settings(text: str) -> dict:
        """{"name": "value"} of a sysctl.d file's settings (the last one wins; comments and "-" prefixes left out)."""
        out = {}
        for raw in (text or "").splitlines():
            line = raw.strip()
            if not line or line[0] in "#;":
                continue
            k, eq, v = line.partition("=")
            if eq:
                out[k.strip().lstrip("-").replace("/", ".")] = v.strip()
        return out

    def _crash_sysctl_ok(self, text: str) -> bool:
        have = self.sysctl_settings(text)
        try:
            min_free = int(have.get("vm.min_free_kbytes", ""))
        except ValueError:
            return False
        return min_free >= self.CRASH_MIN_FREE_KB and have.get("kernel.softlockup_panic", "0") == "0" and \
            all(have.get(k) == v for k, v in self.CRASH_SETTINGS.items())

    def timesyncd_servers(self) -> list[str]:
        """The NTP= and FallbackNTP= servers systemd-timesyncd is set up with (timesyncd.conf, then
        timesyncd.conf.d/*.conf in order; an empty assignment resets the list), NTP= first, each once."""
        files = [self.TIMESYNCD_CONF]
        d = self.TIMESYNCD_CONF.with_name("timesyncd.conf.d")
        if d.is_dir():
            files += sorted(d.glob("*.conf"))
        lists: dict[str, list[str]] = {"NTP": [], "FallbackNTP": []}
        for f in files:
            try:
                text = f.read_text(errors="replace")
            except OSError:
                continue
            section = None
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line[0] in "#;":
                    continue
                if line.startswith("[") and line.endswith("]"):
                    section = line[1:-1].strip()
                    continue
                k, eq, v = line.partition("=")
                if eq and section == "Time" and k.strip() in lists:
                    vals = v.split()
                    if not vals:
                        lists[k.strip()] = []
                    else:
                        lists[k.strip()] += vals
        out = []
        for name in (*lists["NTP"], *lists["FallbackNTP"]):
            if re.fullmatch(r"[A-Za-z0-9._:\-]+", name) and name not in out:
                out.append(name)
        return out

    def _carry_ntp_servers(self, job: Job):
        """Before chrony replaces systemd-timesyncd: its NTP servers (a site's own, where public NTP is blocked)
        become chrony's, in CHRONY_SOURCES (Ubuntu's chrony reads /etc/chrony/sources.d)."""
        servers = self.timesyncd_servers()
        job.say("chrony replaces systemd-timesyncd (apt removes it).")
        if not servers:
            job.say("systemd-timesyncd had no NTP servers of its own set; chrony uses its default pool.")
            return
        self.CHRONY_SOURCES.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.CHRONY_SOURCES.with_name(self.CHRONY_SOURCES.name + ".tmp")
        tmp.write_text("# Written by Spark Swapper (Provisioning > Crash safety): systemd-timesyncd's NTP servers, "
                       "kept for chrony.\n" + "".join(f"server {s} iburst\n" for s in servers))
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.CHRONY_SOURCES)
        job.say(f"kept systemd-timesyncd's NTP servers for chrony in {self.CHRONY_SOURCES}: {', '.join(servers)}")

    def _state_crashsafety(self) -> dict:
        """What of the crash safety settings this host has: {"present", "detail", "sysctl", "journal", "chrony"}."""
        import crashlog
        try:
            sysctl = self._crash_sysctl_ok(self.CRASH_SYSCTL.read_text())
        except OSError:
            sysctl = False
        jc = crashlog.journald_config()
        journal = bool(jc.get("persistent")) and (jc.get("sync_s") or 300) <= 30
        rtc = crashlog.chrony_rtcsync()
        chrony = rtc is False
        missing = [w for w, ok in (("the memory and panic settings", sysctl),
                                   ("a journal kept on disk and synced every 15 s", journal),
                                   ("chrony without rtcsync" if rtc is None else "rtcsync turned off in chrony",
                                    chrony)) if not ok]
        return {"present": not missing, "sysctl": sysctl, "journal": journal, "chrony": chrony,
                "detail": "set up" if not missing else "missing " + ", ".join(missing)}

    def _do_crashsafety(self, job: Job):
        import crashlog
        st = self._state_crashsafety()
        if st["present"]:
            job.say("Crash safety is already set up.")
            return
        if not st["sysctl"]:
            try:
                had = self.sysctl_settings(self.CRASH_SYSCTL.read_text())
            except OSError:
                had = {}
            self.CRASH_SYSCTL.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.CRASH_SYSCTL.with_name(self.CRASH_SYSCTL.name + ".tmp")
            tmp.write_text(self.crash_sysctl_text())
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.CRASH_SYSCTL)
            rc, out = sh(["sysctl", "-p", str(self.CRASH_SYSCTL)], timeout=30)
            job.say(out.strip()[-600:] or f"wrote {self.CRASH_SYSCTL}")
            if rc != 0:
                raise InstallFailed(f"sysctl couldn't apply {self.CRASH_SYSCTL} (exit {rc}).")
            # an earlier version of this file turned soft lockups into panics: take that back now, not at a reboot
            try:
                live = self.SOFTLOCKUP_PROC.read_text().strip()
            except OSError:
                live = ""
            if had.get("kernel.softlockup_panic") == "1" and live == "1":
                rc, out = sh(["sysctl", "-w", "kernel.softlockup_panic=0"], timeout=30)
                job.say(out.strip()[-300:] or "kernel.softlockup_panic = 0")
        if not st["journal"]:
            ok, said = crashlog.fix_journald()
            job.say(said)
            if not ok:
                raise InstallFailed("Couldn't set up the journal (see the log above).")
        if not st["chrony"]:
            if _host_apk() != "apt":
                raise InstallFailed("chrony is installed with apt; this host has no apt. Install chrony and comment "
                                    f"out rtcsync in {self.CHRONY_CONF} by hand.")
            if not self.CHRONY_CONF.is_file():
                # replaces systemd-timesyncd, which has the kernel write the hardware clock every 11 minutes
                self._carry_ntp_servers(job)
                self._apt(job, "chrony")
            try:
                text = self.CHRONY_CONF.read_text()
            except OSError as e:
                raise InstallFailed(f"chrony installed, but {self.CHRONY_CONF} can't be read: {e}") from e
            new = re.sub(r"(?m)^([ \t]*)rtcsync\b", r"\1# rtcsync", text)
            if new != text:
                self.CHRONY_CONF.write_text(new)
                job.say(f"commented out rtcsync in {self.CHRONY_CONF}")
            rc, out = sh(["systemctl", "restart", "chrony"], timeout=60)
            if rc != 0:
                raise InstallFailed(f"chrony didn't restart: {out.strip()[-300:]}")
        st = self._state_crashsafety()
        if not st["present"]:
            raise InstallFailed(f"Crash safety is still {st['detail']}.")
        job.say("✓ Crash safety is set up. The memory settings apply now; nothing needs a reboot.")

    # ── DeepSeek 1214's dedicated single-Spark host ──
    DSV41_ROOT = Path("/")

    def _state_dsv41_host(self) -> dict:
        return dsv41.host_state(self.DSV41_ROOT)

    def _download_dsv41_attic(self, job: Job) -> tuple[Path, Path]:
        """Keep a root-only, checksum-verified copy for now or the staged next-boot install."""
        dest = self.DSV41_ROOT / "var/lib/spark-swapper/dsv41-host" / ATTIC_VERSION
        dest.mkdir(parents=True, exist_ok=True)
        if self.DSV41_ROOT == Path("/"):
            dest.chmod(0o700)
        installer = dest / "install.sh"
        tarball = dest / ATTIC_TARBALL
        fetch.download(f"{ATTIC_URL}/install.sh", installer, sha256=ATTIC_INSTALL_SHA256,
                       say=job.say, label=f"spark-attic {ATTIC_VERSION} installer")
        fetch.download(f"{ATTIC_URL}/{ATTIC_TARBALL}", tarball, sha256=ATTIC_TARBALL_SHA256,
                       say=job.say, label=f"spark-attic {ATTIC_VERSION} release")
        return installer, tarball

    def _check_dsv41_attic(self, job: Job, installer: Path, tarball: Path) -> tuple[int, str]:
        """Run spark-attic's own read-only hardware/display probe before installing it."""
        job.say("Checking spark-attic's hardware, driver and display requirements before installing…")
        rc, out = sh(["bash", str(installer), "--check", "--from", str(tarball), "--plain"], timeout=180)
        if out.strip():
            job.say(out)
        return rc, out

    def _install_dsv41_attic(self, job: Job, installer: Path, tarball: Path):
        job.say(f"Installing and validating spark-attic {ATTIC_VERSION} (its own driver and display checks run first)…")
        rc = self._stream(job, ["bash", str(installer), "--from", str(tarball), "--plain"], timeout=1800)
        if rc != 0:
            raise InstallFailed(f"spark-attic {ATTIC_VERSION} didn't install (exit {rc}); its log above says why.")

    def _stage_dsv41_attic_boot(self, job: Job, installer: Path, tarball: Path):
        """Finish attic only after the headless/kho=off reboot; a display makes its installer refuse safely."""
        unit = self.DSV41_ROOT / dsv41.BOOT_UNIT
        unit.parent.mkdir(parents=True, exist_ok=True)
        bash = shutil.which("bash") or "/bin/bash"
        systemctl = shutil.which("systemctl") or "/bin/systemctl"
        unit.write_text(
            "[Unit]\n"
            "Description=Finish Spark Swapper's DeepSeek 1214 spark-attic setup\n"
            "After=local-fs.target systemd-udevd.service nvidia-persistenced.service\n"
            "Wants=nvidia-persistenced.service\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"ExecStart={bash} {installer} --from {tarball} --plain\n"
            f"ExecStartPost={systemctl} disable spark-swapper-dsv41-attic.service\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n")
        unit.chmod(0o644)
        if self.DSV41_ROOT == Path("/"):
            for args in (["daemon-reload"], ["enable", "spark-swapper-dsv41-attic.service"]):
                rc, out = sh(["systemctl", *args], timeout=30)
                if rc != 0:
                    raise InstallFailed(f"Couldn't stage spark-attic for the next boot: {out.strip()[-300:]}")
        job.say("spark-attic will install and validate itself automatically on the headless next boot.")

    def _do_dsv41_host(self, job: Job):
        if self.DSV41_ROOT == Path("/") and not _is_root():
            raise InstallFailed("DeepSeek's host setup needs root.")
        initial = self._state_dsv41_host()
        if initial["present"]:
            job.say("DeepSeek's headless host, spark-attic and memory tuning are already ready.")
            return

        # The three runtime sysctls apply immediately; the same file restores them on every boot.
        sysctl_file = self.DSV41_ROOT / dsv41.SYSCTL_FILE
        sysctl_file.parent.mkdir(parents=True, exist_ok=True)
        sysctl_file.write_text(dsv41.sysctl_text())
        sysctl_file.chmod(0o644)
        rc, out = sh(["sysctl", "-p", str(sysctl_file)], timeout=30)
        job.say(out.strip()[-600:] or f"Wrote {sysctl_file}")
        if rc != 0:
            raise InstallFailed(f"Couldn't apply DeepSeek's GB10 memory tuning (exit {rc}).")

        # A default target does not stop an already-running desktop. Never kill the user's session here:
        # stage the change, and let the explicit reboot cross that boundary.
        rc, out = sh(["systemctl", "set-default", "multi-user.target"], timeout=30)
        if rc != 0:
            raise InstallFailed(f"Couldn't select headless boot: {out.strip()[-300:]}")
        job.say("Headless multi-user.target is the default for the next boot.")

        grub = self.DSV41_ROOT / dsv41.GRUB_FILE
        if not grub.exists():
            raise InstallFailed(f"{grub} is missing. Add kho=off to the kernel command line, then reboot.")
        before = grub.read_text()
        after = dsv41.grub_with_kho_off(before)
        if after != before:
            backup = grub.with_name("grub.spark-swapper-dsv41.bak")
            if not backup.exists():
                backup.write_text(before)
                job.say(f"Saved the original GRUB settings as {backup}.")
            grub.write_text(after)
            cmd = ["update-grub"] if shutil.which("update-grub") else ["grub-mkconfig", "-o", "/boot/grub/grub.cfg"]
            if self.DSV41_ROOT == Path("/"):
                rc = self._stream(job, cmd, timeout=300)
                if rc != 0:
                    grub.write_text(before)
                    raise InstallFailed(f"{cmd[0]} failed (exit {rc}); the original GRUB settings were put back.")
            job.say("Added kho=off to the kernel command line for the next boot.")

        installer, tarball = self._download_dsv41_attic(job)
        now = self._state_dsv41_host()
        if now["headless"] and now["kho_off"] and not now["attic"]:
            # systemd's target state does not prove that Xorg/Wayland/a console display is
            # gone. atticd's own probe is the authority here (the 2027.1.1 install failure).
            rc, out = self._check_dsv41_attic(job, installer, tarball)
            if rc != 0 and "a display is in use" in out.lower():
                job.say("A display is still active despite the headless boot target — staging attic for the reboot.")
                self._stage_dsv41_attic_boot(job, installer, tarball)
            elif rc != 0:
                raise InstallFailed(f"spark-attic's preflight failed (exit {rc}); its log above says why.")
            else:
                self._install_dsv41_attic(job, installer, tarball)
        elif not now["attic"]:
            self._stage_dsv41_attic_boot(job, installer, tarball)

        final = self._state_dsv41_host()
        if final["present"]:
            job.say("✓ DeepSeek's host is ready; no reboot is needed.")
            return
        if final["pending_reboot"] or self._state_dsv41_host()["pending_reboot"]:
            job.note = ("Reboot the Spark once to finish DeepSeek's host setup. The desktop will stay disabled, "
                        "kho=off will apply, and spark-attic will install automatically. Then press Switch to this "
                        "on the DeepSeek V4.1 Flash 1214 card — no host commands are needed.")
            job.say(job.note)
            return
        raise InstallFailed(f"DeepSeek's host setup is incomplete: {final['detail']}.")

    # ── infrastructure ──
    def _do_git(self, job: Job):
        job.say("Checking for git…")
        rc, out = sh(["git", "--version"], timeout=10)
        if rc == 0:
            job.say(f"git already present: {out}")
            return
        pm = _host_apk()
        if not _is_root():
            raise InstallFailed("Installing git needs root. Run the host install script, or `sudo apt install git`.")
        if pm == "apt":
            self._apt(job, "git")
        else:
            rc, out = sh(["apk", "add", "git"], timeout=600)
            job.say(out[-800:])
            if rc != 0:
                raise InstallFailed(f"git install failed (exit {rc}).")
        rc, out = sh(["git", "--version"], timeout=10)
        if rc != 0:
            raise InstallFailed("git still missing after install.")
        job.say(f"Done: {out}")

    def _do_docker(self, job: Job):
        job.say("Checking for docker…")
        rc, _ = sh(["which", "docker"], timeout=5)
        if rc == 0:
            job.say("docker already installed.")
            job.say("Verifying daemon…")
            rc, out = sh(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=30)
            if rc == 0:
                job.say(f"docker daemon is running (server {out}).")
                self.engine.ensure_docker_group(job)
                job.say("Verify GPU passthrough: `docker run --rm --gpus all nvidia/cuda nvidia-smi`")
                return
            job.say(f"daemon not answering ({out[-200:]}). Restarting…")
            rc, out = sh(["systemctl", "restart", "docker"], timeout=60)
            job.say(out[-200:])
            return
        if not _is_root():
            raise InstallFailed("Installing docker needs root. Use `sudo get.docker.com -o install.sh` (see README).")
        job.say("Downloading and running Docker's official install script (this takes a few minutes)…")
        rc = self._stream(job, ["bash", "-c", "curl -fsSL https://get.docker.com | sh"], timeout=1800)
        if rc != 0:
            raise InstallFailed(f"docker install failed (exit {rc}).")
        if self.platform == hardware.NVIDIA_GB10:
            job.say("Installing nvidia-container-toolkit (GPU passthrough)…")
            rc = self._stream(job, ["bash", "-c",
                              "curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg && "
                              "curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list.template | "
                              "sed -e s#\\$\\(ARCH\\)#$(dpkg --print-architecture)#g -e s#\\$\\(DISTRO\\)#$(lsb_release -cs)#g > /etc/apt/sources.list.d/nvidia-container-toolkit.list && "
                              "apt-get update -y && apt-get install -y nvidia-container-toolkit"], timeout=1200)
            if rc != 0:
                job.say("nvidia-container-toolkit install failed (you can finish manually — see README).")
            sh(["bash", "-c", "nvidia-ctk runtime configure --runtime=docker && systemctl restart docker"], timeout=120)
        self.engine.ensure_docker_group(job)
        job.say("Done. Test: `docker run --rm --gpus all nvidia/cuda nvidia-smi`")

    def _do_sglang_recipe(self, job: Job):
        self._clone_recipe(job, "sglang_recipe", "Qwen3.8-27B-SGLang-DGX-Spark")

    def _do_flash_recipe(self, job: Job):
        self._clone_recipe(job, "flash_recipe", "Qwen3.8-Flash-Next-Single-DGX-Spark", download=True)

    def _clone_recipe(self, job: Job, which: str, repo_name: str, download: bool = False):
        rc, _ = sh(["git", "--version"], timeout=10)
        if rc != 0:
            raise InstallFailed("git is missing — install git first (there's a button for that).")
        rec = self.recipes.get(which, {})
        url = rec.get("url", f"https://github.com/MiaAI-Lab/{repo_name}.git")
        d = Path(rec.get("dir") or f"/opt/{repo_name}")
        job.say(f"Target directory: {d}")
        if d.is_dir() and (d / ".git").is_dir():
            job.say("Recipe already cloned — updating…")
            rc, out = sh(["git", "-C", str(d), "pull", "--ff-only"], timeout=120)
            job.say(out[-300:])
            if rc != 0:
                job.say(f"(pull failed, leaving as-is: {out[-200:]})")
        else:
            job.say(f"Cloning {url} …")
            d.parent.mkdir(parents=True, exist_ok=True)
            rc, out = sh(["git", "clone", url, str(d)], timeout=600)
            job.say(out[-300:])
            if rc != 0:
                raise InstallFailed(f"clone failed: {out[-300:]}")
        # ensure .env
        if (d / ".env.sample").exists() and not (d / ".env").exists():
            job.say("Creating .env from .env.sample…")
            shutil.copyfile(d / ".env.sample", d / ".env")
        if download and (d / "download.sh").is_file():
            job.say("Checkpoint present? Checking…")
            if not self._checkpoint_present(d, which):
                job.say("Checkpoint not found — install the model from the Models tab to download it "
                        "(~99 GiB), or run the recipe's download.sh yourself.")
        else:
            job.say("Recipe is ready. Use the model card's 'Switch to this' to start it.")

    def _checkpoint_present(self, d: Path, which: str) -> bool:
        import pwd
        homes = ["/root", self.cfg.get("openclaw", {}).get("home", ""),
                 pwd.getpwuid(os.getuid()).pw_dir, str(Path.home())]
        if which == "flash_recipe":
            for home in homes:
                if home and (Path(home) / ".cache/huggingface/hub" / "models--Mia-AiLab--Qwen3.8-Flash-Next-NVFP4").is_dir():
                    return True
            # or a local file the download.sh would have created
            if (d / "Qwen3.8-Flash-Next-NVFP4").is_dir():
                return True
        else:
            for home in homes:
                if home and (Path(home) / ".cache/huggingface/hub").is_dir():
                    return True
        return False

    def _do_openclaw(self, job: Job):
        oc = self.cfg.get("openclaw", {})
        binpath = oc.get("bin")
        if binpath and Path(binpath).exists():
            job.say(f"OpenClaw already present at {binpath}.")
            return
        job.say("OpenClaw installs as an npm package. Checking for node/npm…")
        rc, out = sh(["node", "--version"], timeout=10)
        if rc != 0:
            job.say("node not found. Installing Node.js 22 LTS via NodeSource…")
            rc = self._stream(job, ["bash", "-c", "curl -fsSL https://deb.nodesource.com/setup_22.x | bash -"], timeout=600)
            self._apt(job, "nodejs")
        job.say("Installing openclaw globally (npm install -g openclaw)…")
        rc = self._stream(job, ["bash", "-c", "npm install -g openclaw"], timeout=1800)
        if rc != 0:
            raise InstallFailed(f"openclaw install failed (exit {rc}).")
        job.say("Done. Run `openclaw onboard` as your user to configure it; the Swapper detects it on the next check "
                "and points it at whichever model is serving.")

    def _do_ssl(self, job: Job):
        import app as _app
        conf_dir = Path(os.environ.get("SWAPPER_CONF", "/etc/spark-swapper"))
        cert, key = conf_dir / "tls.crt", conf_dir / "tls.key"
        if cert.exists():
            job.say(f"This page's certificate is at {cert} (download it from the Connect tab).")
        else:
            job.say("Generating a fresh self-signed certificate (10 years)…")
            _app._gen_cert()
            job.say(f"Wrote {cert}.")
        ng = int(self.cfg.get("nginx_port", 11443))
        if hardware.in_container():
            job.say(f"Spark Swapper runs in a container, so it can't set up nginx on the host. On the host, "
                    f"serve :{ng} with nginx using {cert} — see the README.")
            return
        if not _is_root():
            raise InstallFailed("Setting up nginx needs root.")
        # Another nginx site on the model API's port (an OpenClaw setup's own front, say) answers instead of ours,
        # with its own certificate, and apps pinning this box's certificate are turned away. Ours serves the OpenClaw
        # gateway at / as well, so it takes the port; the other site is kept in the config folder.
        others = self._other_fronts(ng)
        if others:
            backup_dir = conf_dir / "set-aside-nginx-sites"
            for site in others:
                kept = self._set_aside(site, backup_dir)
                job.say(f"{site} also listened on :{ng}; set it aside (a copy is at {kept}).")
        holder = self._port_holder(ng)
        if holder and holder != "nginx":
            raise InstallFailed(f"{holder} holds :{ng}, the model API's port. Stop it or move it to another port, "
                                "then run this again.")
        fresh = False
        if not shutil.which("nginx"):
            job.say("Installing nginx (a small web server)…")
            self._apt(job, "nginx")
            fresh = True
        FRONT_CONF.parent.mkdir(parents=True, exist_ok=True)
        job.say(f"Writing {FRONT_CONF} (requires the API key on /v1/)…")
        previous = FRONT_CONF.read_bytes() if FRONT_CONF.exists() else None
        text = nginx_front_conf(self.cfg, str(cert), str(key))   # validates the key first
        tmp = FRONT_CONF.with_name(FRONT_CONF.name + ".new")      # not *.conf: nginx ignores it
        tmp.write_text(text)
        tmp.chmod(0o600)
        tmp.replace(FRONT_CONF)
        default_site = Path("/etc/nginx/sites-enabled/default")
        if fresh and default_site.is_symlink():
            default_site.unlink()
        rc, out = sh(["nginx", "-t"], timeout=30)
        job.say(out)
        if rc != 0:
            # Never leave a config that stops nginx from (re)starting.
            if previous is None:
                FRONT_CONF.unlink(missing_ok=True)
            else:
                FRONT_CONF.write_bytes(previous)
            raise InstallFailed("nginx rejected the new configuration (see above); the previous one was put back.")
        sh(["systemctl", "enable", "nginx"], timeout=30)
        rc, out = sh(["systemctl", "restart", "nginx"], timeout=60)
        if rc != 0:
            raise InstallFailed(f"nginx didn't restart: {out[-300:]}")
        rc, out = sh(["bash", "-c", "command -v ufw >/dev/null && ufw status | grep -q 'Status: active' "
                                    f"&& ufw allow {ng}/tcp"], timeout=30)
        if rc == 0:
            job.say(f"Firewall: allowed {ng}/tcp.")
        time.sleep(1)
        anon = self.engine_http_status(f"https://127.0.0.1:{ng}/v1/models", None)
        keyed = self.engine_http_status(f"https://127.0.0.1:{ng}/v1/models", self.engine.key)
        job.say(f"Check: without the key → {anon}; with the key → {keyed}"
                + (" (no model is serving right now)" if keyed in (502, 503, 504) else ""))
        if self.engine.key and anon != 401:
            raise InstallFailed(f"The front answered {anon} without the API key; expected 401.")
        from engine import served_fingerprint, cert_fingerprint
        served, mine = served_fingerprint(ng), cert_fingerprint(cert)
        if served and mine and served != mine:
            raise InstallFailed(f"Something else still answers :{ng} with another certificate"
                                + (f" ({holder})" if (holder := self._port_holder(ng)) else "") + ".")
        job.say(f"Done: https://<this box>:{ng}/v1 serves the model API and requires the API key.")

    @staticmethod
    def engine_http_status(url: str, key: str | None):
        from engine import http_status
        return http_status(url, key)

    def _do_vulkan(self, job: Job):
        if winplat.IS_WINDOWS:
            st = winplat.vulkan_state()
            job.say(f"AMD graphics driver: {st['detail']}")
            if not st["present"]:
                raise InstallFailed("Spark Swapper can't install graphics drivers on Windows. Install AMD Software: "
                                    "Adrenalin Edition from amd.com/support (it brings the Vulkan driver), restart "
                                    "Windows, then check again.")
            return
        job.say("Installing Mesa's Vulkan driver (RADV), the Vulkan loader and vulkaninfo…")
        self._apt(job, "mesa-vulkan-drivers", "libvulkan1", "vulkan-tools")
        st = self._state_vulkan()
        job.say(f"Vulkan: {st['detail']}")
        if not st["present"]:
            raise InstallFailed("The drivers installed, but Vulkan doesn't list the Radeon GPU. A reboot "
                                "(or a newer kernel/Mesa) may be needed.")

    def _do_llamacpp(self, job: Job):
        backend = self.cfg.get("llamacpp_backend", "vulkan")
        repo = self.cfg.get("llamacpp_repo", LLAMACPP_REPO)
        arch = fetch.machine()
        job.say(f"Looking up the latest llama.cpp build from github.com/{repo}…")
        rel = fetch.gh_latest_release(repo)
        tag = rel.get("tag_name") or "?"
        assets = {a["name"]: a for a in rel.get("assets") or []}
        suffix = (f"-windows-{arch}-{backend}.zip" if winplat.IS_WINDOWS else f"-linux-{arch}-{backend}.tar.gz")
        name = next((n for n in assets if n.startswith("app-") and n.endswith(suffix)), None)
        if not name:
            raise InstallFailed(f"Release {tag} has no {suffix} build.")
        sums_asset = assets.get("llama-prebuilt-sha256.json")
        if not sums_asset:
            raise InstallFailed(f"Release {tag} publishes no checksums, so it won't be installed.")
        sums = fetch.get_json(sums_asset["browser_download_url"])
        sha = (((sums or {}).get("artifacts") or {}).get(name) or {}).get("sha256")
        if not sha:
            raise InstallFailed(f"No checksum for {name} in {tag}'s checksum list.")
        current = self.engine.load_state().get("llamacpp") or {}
        if current.get("tag") == tag and self.engine.llama_server():
            job.say(f"llama.cpp {tag} is already installed — that's the latest.")
            return
        downloads = self.engine.state_dir / "downloads"
        archive = downloads / name
        fetch.download(assets[name]["browser_download_url"], archive, size=assets[name].get("size"),
                       sha256=sha, say=job.say, label=name)
        dest = self.engine.runtime_dir / "llama.cpp" / tag
        if dest.exists():
            shutil.rmtree(dest)
        job.say(f"Unpacking into {dest}…")
        fetch.safe_extract(archive, dest)
        world_readable(self.engine.runtime_dir)
        server = "llama-server.exe" if winplat.IS_WINDOWS else "llama-server"
        exe = next((p for p in dest.rglob(server) if p.is_file()), None)
        if not exe:
            raise InstallFailed(f"The archive has no {server}.")
        if not winplat.IS_WINDOWS:
            for p in exe.parent.iterdir():
                if p.is_file() and (p.name.startswith("llama-") or p.suffix == ""):
                    p.chmod(0o755)
        rc, out = sh([str(exe), "--version"], timeout=60, env={**os.environ, "LD_LIBRARY_PATH": str(exe.parent)})
        job.say(out[-600:])
        if rc != 0:
            raise InstallFailed("llama-server won't start" + (" — install the AMD GPU drivers (Vulkan) first."
                                                              if "vulkan" in out.lower() else "."))
        self.engine._mtp_cache.clear()   # a new build: what its --help lists is asked again (MTP, DFlash2, ...)
        mtp = self.engine.mtp_supported(exe)
        job.say("MTP drafts: supported." if mtp else
                "Warning: this build has no MTP drafts (--spec-type draft-mtp); models will run at about half speed.")
        self.engine.save_state(llamacpp={"tag": tag, "bin": str(exe), "backend": backend, "mtp": mtp,
                                         "installed_at": time.time()})
        archive.unlink(missing_ok=True)
        # Keep this build and the one before it.
        builds = sorted((p for p in dest.parent.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)
        for old in builds[:-2]:
            shutil.rmtree(old, ignore_errors=True)
        job.say(f"Done: llama.cpp {tag}. Running models pick it up the next time they start.")

    def _do_sdcpp(self, job: Job):
        """stable-diffusion.cpp's sd-server: the pinned release's Vulkan build for this OS (SDCPP_ASSETS), checked
        against its sha256, unpacked into a folder of its own and tried once (--help)."""
        arch = fetch.machine()
        if arch != "x64":
            raise InstallFailed(f"stable-diffusion.cpp publishes its Vulkan build for x64 only, not {arch}.")
        name, size, sha = SDCPP_ASSETS["windows" if winplat.IS_WINDOWS else "linux"]
        current = self.engine.load_state().get("sdcpp") or {}
        if current.get("tag") == SDCPP_TAG and Path(current.get("bin") or "/nonexistent").is_file():
            job.say(f"stable-diffusion.cpp {SDCPP_TAG} is already installed.")
            return
        archive = self.engine.state_dir / "downloads" / name
        job.say(f"Downloading stable-diffusion.cpp {SDCPP_TAG} from github.com/{SDCPP_REPO}…")
        fetch.download(f"https://github.com/{SDCPP_REPO}/releases/download/{SDCPP_TAG}/{name}", archive, size=size,
                       sha256=sha, say=job.say, label=name)
        dest = self.engine.runtime_dir / "sd.cpp" / SDCPP_TAG
        if dest.exists():
            shutil.rmtree(dest)
        job.say(f"Unpacking into {dest}…")
        fetch.safe_extract(archive, dest)
        world_readable(self.engine.runtime_dir)
        server = "sd-server.exe" if winplat.IS_WINDOWS else "sd-server"
        exe = next((p for p in dest.rglob(server) if p.is_file()), None)
        if not exe:
            raise InstallFailed(f"The archive has no {server}.")
        if not winplat.IS_WINDOWS:          # a zip keeps no execute bits
            for p in exe.parent.iterdir():
                if p.is_file() and (p.suffix == "" or ".so" in p.name):
                    p.chmod(0o755)
        rc, out = sh([str(exe), "--help"], timeout=60, env={**os.environ, "LD_LIBRARY_PATH": str(exe.parent)})
        job.say(out[-600:])
        if rc != 0 and "--listen-port" not in out:
            hint = "."
            if "GLIBC" in out:
                hint = (": its Linux build is made on Ubuntu 26.04 and needs a C library (glibc) at least that new. "
                        "Upgrade the system, then install it again.")
            elif "vulkan" in out.lower():
                hint = " — install the AMD GPU drivers (Vulkan) first."
            raise InstallFailed("sd-server won't start" + hint)
        self.engine.save_state(sdcpp={"tag": SDCPP_TAG, "bin": str(exe), "backend": "vulkan",
                                      "installed_at": time.time()})
        archive.unlink(missing_ok=True)
        # Keep this build and the one before it.
        builds = sorted((p for p in dest.parent.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)
        for old in builds[:-2]:
            shutil.rmtree(old, ignore_errors=True)
        job.say(f"Done: stable-diffusion.cpp {SDCPP_TAG}. Picture and video models use it the next time they start.")

    def _do_gpumem(self, job: Job):
        if winplat.IS_WINDOWS:
            st = self._state_gpumem()
            job.say(st["detail"])
            raise InstallFailed(
                "On Windows the GPU's memory is set in AMD Software: Adrenalin Edition, not here: open it, go to "
                "Performance › Tuning › Variable Graphics Memory, pick the most it offers (96 GB on a 128 GB Strix "
                "Halo; 64 GB is enough for Qwen4 35B-A3B), restart Windows, then check again. Some PCs set it in the "
                "firmware instead (UMA Frame Buffer Size).")
        if not _is_root():
            raise InstallFailed("Changing the boot settings needs root.")
        total = meminfo()["total"]
        target = float(self.cfg.get("gpu_memory_gib") or 108)
        target = max(16.0, min(target, total - 12))
        pages = int(target * 262144)  # 4 KiB pages
        grub = Path("/etc/default/grub")
        if not grub.exists():
            raise InstallFailed(
                "This system doesn't boot with GRUB, so the setting can't be added automatically. Add "
                f"`ttm.pages_limit={pages} ttm.page_pool_size={pages}` to the kernel command line, then reboot.")
        before = grub.read_text()
        after = grub_with_gpu_limit(before, pages)
        backup = grub.with_name("grub.spark-swapper.bak")
        if not backup.exists():
            backup.write_text(before)
            job.say(f"Saved the original as {backup}.")
        grub.write_text(after)
        job.say(f"Set ttm.pages_limit={pages} (≈{target:.0f} GiB the GPU may use) in {grub}.")
        cmd = ["update-grub"] if shutil.which("update-grub") else ["grub-mkconfig", "-o", "/boot/grub/grub.cfg"]
        rc = self._stream(job, cmd, timeout=300)
        if rc != 0:
            grub.write_text(before)
            raise InstallFailed(f"{cmd[0]} failed (exit {rc}); the original settings were put back.")
        job.note = "Reboot the box to apply the new GPU memory limit. Models resume on their own after the reboot."
        job.say(job.note)

    # ── models ──
    def _do_model(self, job: Job, key: str, allow_infra: bool = True):
        key, _, variant = key.partition("@")
        m = self.engine.variant_model(key, variant) if variant else self.engine.models.get(key)
        if not m or not m.get("install"):
            raise InstallFailed("That model has no install steps.")
        if variant:
            m = {**m, "title": f"{m['title']} ({self.engine.variant_label(m, variant)})"}
        inst = m["install"]
        job.say(f"Installing {m['title']} — {inst.get('time', '')}".rstrip(" —"))
        if DEMO:
            # Demo mode must never turn a button into a real clone, download, build,
            # readiness probe or host mutation. The sample card stays uninstalled.
            for step in job.steps:
                job.step(step["key"], "done")
            job.say("Demo mode: no downloads, builds or host changes; nothing was installed.")
            return
        job.step("requires", "running")
        for req in inst.get("requires", []):
            if req not in INFRA:
                continue
            state = self.check(req)
            label = INFRA[req][0]
            if state.get("present"):
                job.say(f"✓ {label}: {state.get('detail', 'present')}")
                continue
            if req == "gpumem":
                job.say(f"⚠ {label}: {state.get('detail')} The download goes ahead; the model won't start "
                        "until the limit is raised (Provisioning tab) and the box rebooted.")
                continue
            if not allow_infra:
                raise InstallFailed(f"{m['title']} needs {label}, which isn't installed. An admin can install it "
                                    "on the Provisioning tab (signed in to the page), then install this model.")
            job.say(f"{label} is missing — installing it first.")
            getattr(self, f"_do_{req}")(job)
        job.step("requires", "done")

        job.step("fetch", "running")
        if m.get("run_as") == "user" or any(s.get("as") == "user" for s in inst.get("steps", [])):
            if "docker" in inst.get("requires", []):
                self.engine.ensure_docker_group(job)
        for step in inst.get("steps", []):
            getattr(self, f"_step_{step['do']}")(job, m, step)
        job.step("fetch", "done")

        job.step("check", "running")
        self.engine.forget_install_cache()
        if variant:
            if not self.engine.variant_installed(key, variant):
                bad = [why for ok, why in (self.engine._ready(m, c) for c in inst.get("ready", [])) if not ok]
                raise InstallFailed(f"{m['title']} still isn't ready: {'; '.join(bad)}.")
            job.step("check", "done")
            job.say(f"✓ {m['title']} is installed. Choose it in Options… on the card.")
            return
        st = self.engine.install_state(key, fresh=True)
        if not st["installed"]:
            raise InstallFailed(f"{m['title']} still isn't ready: {st['detail']}.")
        job.step("check", "done")
        job.say(f"✓ {m['title']} is installed. Press “Switch to this” on its card to start it.")

    def _who(self, m: dict, step: dict) -> str:
        return step.get("as") or m.get("run_as") or "root"

    def _git_origin(self, job: Job, who: str, d: Path, url: str):
        """A checkout cloned from another repository than the catalog now names (a card moved to a fork, such as
        GLM-5.3-Flash's to Spark Swapper's) fetches from the new one: its origin is pointed there first."""
        argv, env = self.engine.run_cmd({"as": who}, ["git", "-C", str(d), "remote", "get-url", "origin"])
        rc, out = sh(argv, timeout=30, env=env)
        have = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else ""
        if have.rstrip("/").removesuffix(".git") == url.rstrip("/").removesuffix(".git"):
            return
        job.say(f"The recipe now comes from {url} (was {have or 'unset'}): pointing the checkout there")
        argv, env = self.engine.run_cmd({"as": who}, ["git", "-C", str(d), "remote",
                                                      "set-url" if have else "add", "origin", url])
        if sh(argv, timeout=30, env=env)[0] != 0:
            raise InstallFailed(f"Couldn't point {d} at {url}.")

    def _step_git(self, job: Job, m: dict, step: dict):
        d = Path(step["dir"])
        who = self._who(m, step)
        branch, ref = step.get("branch"), step.get("ref")
        if branch and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,100}", branch):
            raise InstallFailed(f"Bad branch name in the catalog: {branch!r}")
        if ref and not re.fullmatch(r"[0-9a-f]{7,40}", ref):
            raise InstallFailed(f"Bad commit in the catalog: {ref!r}")
        if ref:
            # pinned to a commit (an older build kept for what the newest can't do): fetch it, check it out, and
            # nothing moves until the catalog's pin does
            if not (d / ".git").is_dir():
                if d.exists() and any(d.iterdir()):
                    raise InstallFailed(f"{d} exists and isn't a git checkout; move it aside and try again.")
                job.say(f"Cloning {step['url']}{f' ({branch})' if branch else ''} → {d}")
                argv, env = self.engine.run_cmd({"as": who}, ["git", "clone", "--depth", "50",
                                                              *(["--branch", branch] if branch else []),
                                                              step["url"], str(d)])
                if self._stream(job, argv, env=env, timeout=900) != 0:
                    raise InstallFailed("git clone failed.")
            else:
                self._git_origin(job, who, d, step["url"])
                argv, env = self.engine.run_cmd({"as": who}, ["git", "-C", str(d), "fetch", "--depth", "50", "origin",
                                                              branch or ref])
                if self._stream(job, argv, env=env, timeout=600) != 0:
                    job.say("(couldn't fetch; checking out the pinned commit from what is here)")
            # the pin may be older than the 50 newest commits a shallow clone or fetch brings: fetch it by name then
            # (GitHub serves a full commit SHA), so a first install still works once the recipe has moved on
            argv, env = self.engine.run_cmd({"as": who}, ["git", "-C", str(d), "cat-file", "-e", f"{ref}^{{commit}}"])
            if sh(argv, timeout=30, env=env)[0] != 0:
                argv, env = self.engine.run_cmd({"as": who}, ["git", "-C", str(d), "fetch", "--depth", "1", "origin", ref])
                if self._stream(job, argv, env=env, timeout=600) != 0:
                    job.say(f"(couldn't fetch {ref[:12]} by name)")
            argv, env = self.engine.run_cmd({"as": who}, ["git", "-C", str(d), "checkout", "--detach", ref])
            if self._stream(job, argv, env=env, timeout=120) != 0:
                raise InstallFailed(f"Couldn't check out {ref[:12]} in {d}.")
            return
        if (d / ".git").is_dir():
            self._git_origin(job, who, d, step["url"])
            job.say(f"Updating {d}…")
            argv, env = self.engine.run_cmd({"as": who}, ["git", "-C", str(d), "pull", "--ff-only"])
            rc = self._stream(job, argv, env=env, timeout=600)
            if rc != 0:
                job.say("(couldn't fast-forward; keeping the checkout as it is)")
            return
        if d.exists() and any(d.iterdir()):
            raise InstallFailed(f"{d} exists and isn't a git checkout; move it aside and try again.")
        job.say(f"Cloning {step['url']} → {d}")
        argv, env = self.engine.run_cmd({"as": who}, ["git", "clone", "--depth", "1", step["url"], str(d)])
        rc = self._stream(job, argv, env=env, timeout=900)
        if rc != 0:
            raise InstallFailed(f"git clone failed (exit {rc}).")

    def _step_env_file(self, job: Job, m: dict, step: dict):
        d = Path(step["dir"])
        if (d / ".env.sample").exists() and not (d / ".env").exists():
            shutil.copyfile(d / ".env.sample", d / ".env")
            job.say("Created .env from .env.sample.")

    def _step_run(self, job: Job, m: dict, step: dict):
        who = self._who(m, step)
        env = dict(step.get("env") or {})
        if step.get("model_env"):
            # the card's own settings (its window, switches such as ABLIT=1): what the recipe prepares must be what
            # its start script will ask for, or the first start prepares again
            env = {**{k: str(v) for k, v in (m.get("env") or {}).items()}, **env}
            if self.engine.needs_hf_token(m) and self.engine.hf_token():
                env["HF_TOKEN"] = self.engine.hf_token()
        argv, env = self.engine.run_cmd({"as": who}, step["cmd"], env or None)
        job.say(f"$ {' '.join(step['cmd'])}   (in {step.get('cwd', '.')}, as {self.engine.user if who == 'user' else 'root'})")
        rc = self._stream(job, argv, cwd=step.get("cwd"), env=env, timeout=step.get("timeout", 7200))
        if rc != 0:
            raise InstallFailed(f"{' '.join(step['cmd'])} failed (exit {rc}). The log above says why.")

    def _step_docker_pull(self, job: Job, m: dict, step: dict):
        who = self._who(m, step) if step.get("as") else "root"
        argv, env = self.engine.run_cmd({"as": who}, ["docker", "pull", step["image"]])
        job.say(f"$ docker pull {step['image']}")
        rc = self._stream(job, argv, env=env, timeout=step.get("timeout", 7200))
        if rc != 0:
            raise InstallFailed(f"docker pull {step['image']} failed (exit {rc}).")

    def _step_hf_docker(self, job: Job, m: dict, step: dict):
        cache = Path(step["cache"])
        cache.mkdir(parents=True, exist_ok=True)
        code = ("from huggingface_hub import snapshot_download; "
                f"print(snapshot_download({step['repo']!r}))")
        job.say(f"Downloading {step['repo']} into {cache} (inside {step['image']})…")
        rc = self._stream(job, ["docker", "run", "--rm", "-v", f"{cache}:/root/.cache/huggingface",
                                "--entrypoint", "python3", step["image"], "-c", code],
                          timeout=step.get("timeout", 10800))
        if rc != 0:
            raise InstallFailed(f"Downloading {step['repo']} failed (exit {rc}).")

    def _step_mkdirs(self, job: Job, m: dict, step: dict):
        """Create cache folders as the box user, so docker doesn't create them as root when a
        container mounts them."""
        owner = self.engine.box_owner()
        for p in step.get("paths", []):
            fetch.mkdirs(Path(p), owner)

    def _step_hf_snapshot(self, job: Job, m: dict, step: dict):
        """Download a whole Hugging Face repo into the box user's HF cache (where recipes,
        vLLM and `hf download` all look), unless some cache already holds it. A step with
        "include" (patterns) fetches only the files that match: one quantization of a GGUF repo."""
        repo, revision, include = step["repo"], step.get("revision"), step.get("include") or None
        have = self.engine.hf_status(repo, revision, include=include)
        for old in [] if have["complete"] else step.get("carry_from") or []:
            # the pin moved to a new commit with the same files (a rewritten history): link what is already here
            try:
                n = fetch.hf_carry_snapshot(self.engine.hf_hub(), repo, old, revision, include, self.engine.box_owner())
            except (OSError, fetch.FetchError) as e:
                job.say(f"Couldn't link the files downloaded at {old[:8]} into {revision[:8]}: {e}")
                continue
            if n:
                job.say(f"{repo} moved from commit {old[:8]} to {revision[:8]} with the same files: linked the {n} "
                        "already downloaded.")
                have = self.engine.hf_status(repo, revision, include=include)
                break
        what = f"{repo} ({', '.join(include)})" if include else repo
        if have["complete"]:
            job.say(f"{what} is already downloaded ({have.get('hub')}) — nothing to fetch.")
            return
        if have["present"]:
            job.say(f"{have['detail']}; fetching what's missing.")
        job.say(f"Asking Hugging Face about {repo}…")
        fetch.hf_snapshot(repo, self.engine.hf_hub(), revision=revision, token=self.engine.hf_token(),
                          say=job.say, exclude=tuple(step.get("exclude") or fetch.DEFAULT_EXCLUDE),
                          owner=self.engine.box_owner(), include=include)

    def _step_docker_build(self, job: Job, m: dict, step: dict):
        """Build an image from a Dockerfile held in the catalog entry (a list of lines). The image
        carries a label with a hash of what it was built from, so an updated recipe rebuilds it
        and an unchanged one is left alone."""
        if step.get("build"):
            recipe = (self.engine.cfg.get("builds") or {}).get(step["build"])
            if not recipe:
                raise InstallFailed(f"The catalog has no build recipe called {step['build']!r}.")
            step = {**recipe, **{k: v for k, v in step.items() if k != "build"}}
        image = step["image"]
        text = "\n".join(step["dockerfile"]) + "\n"
        args = {k: str(v) for k, v in (step.get("args") or {}).items()}
        want = hashlib.sha256((text + json.dumps(args, sort_keys=True)).encode()).hexdigest()[:12]
        rc, have = sh(["docker", "image", "inspect", "-f", '{{index .Config.Labels "swapper.build"}}', image], timeout=30)
        if rc == 0 and have.strip() == want:
            job.say(f"{image} is already built from this recipe.")
            return
        free = shutil.disk_usage("/var/lib/docker" if Path("/var/lib/docker").exists() else "/").free
        need = int(step.get("free_gb", 30)) * 1024**3
        if free < need:
            raise InstallFailed(f"Building {image} needs about {fetch.human(need)} free for the build; "
                                f"{fetch.human(free)} is free. Delete a model you no longer use from the Storage tab.")
        mem_need = float(step.get("mem_gb", 0))
        avail = meminfo()["available"]
        if mem_need and avail < mem_need:
            raise InstallFailed(f"Building {image} compiles CUDA kernels and needs about {mem_need:.0f} GiB of free memory; "
                                f"{avail:.0f} GiB is free (the memory is shared with the model that's serving, and running "
                                "out freezes the box). Switch to a smaller model first, then install this one.")
        ctx = self.engine.state_dir / "build" / want
        ctx.mkdir(parents=True, exist_ok=True)
        (ctx / "Dockerfile").write_text(text)
        argv = ["docker", "build", "--tag", image, "--label", f"swapper.build={want}", "--file", str(ctx / "Dockerfile")]
        for k, v in args.items():
            argv += ["--build-arg", f"{k}={v}"]
        argv.append(str(ctx))
        job.say(f"$ docker build -t {image}   ({len(text.splitlines())}-line Dockerfile from the catalog; this can take a while)")
        rc = self._stream(job, argv, timeout=step.get("timeout", 14400))
        shutil.rmtree(ctx, ignore_errors=True)
        if rc != 0:
            raise InstallFailed(f"docker build {image} failed (exit {rc}). The log above says why.")

    def _step_hf_files(self, job: Job, m: dict, step: dict):
        files = m.get("files") or []
        todo = [f for f in files if not self.engine.file_verified(f["repo"], f["path"])]
        if not todo:
            job.say("All files are already downloaded and verified.")
            return
        token = self.engine.hf_token()
        listings: dict[tuple, dict] = {}
        for f in todo:
            k = (f["repo"], f.get("revision"))
            if k not in listings:
                job.say(f"Asking Hugging Face about {f['repo']}…")
                listings[k] = fetch.hf_listing(f["repo"], f.get("revision"), token)
        need = 0
        for f in todo:
            meta = listings[(f["repo"], f.get("revision"))].get(f["path"])
            if not meta:
                raise InstallFailed(f"{f['repo']} has no file {f['path']} any more.")
            part = self.engine.local_file(f["repo"], f["path"]).with_name(Path(f["path"]).name + ".part")
            need += (meta.get("size") or 0) - (part.stat().st_size if part.exists() else 0)
        self.engine.models_dir.mkdir(parents=True, exist_ok=True)
        world_readable(self.engine.runtime_dir)
        free = shutil.disk_usage(self.engine.models_dir).free
        job.say(f"To download: {fetch.human(need)}; free on {self.engine.models_dir}: {fetch.human(free)}.")
        if need > free - 5 * 1024**3:
            raise InstallFailed(f"Not enough disk space: {fetch.human(need)} needed, {fetch.human(free)} free.")
        for f in todo:
            meta = listings[(f["repo"], f.get("revision"))][f["path"]]
            dest = self.engine.local_file(f["repo"], f["path"])
            fetch.download(fetch.hf_url(f["repo"], f["path"], f.get("revision") or "main"), dest, size=meta.get("size"),
                           sha256=meta.get("sha256"), say=job.say, label=Path(f["path"]).name,
                           headers=fetch.hf_headers(token))
            marker = dest.with_name(dest.name + ".ok")
            marker.write_text(json.dumps({"size": dest.stat().st_size, "sha256": meta.get("sha256"),
                                          "repo": f["repo"], "path": f["path"], "at": time.time()}))
            for p in (dest, marker):
                p.chmod(0o644)
            world_readable(self.engine.runtime_dir)
