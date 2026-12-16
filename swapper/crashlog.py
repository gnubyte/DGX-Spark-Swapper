"""Crash evidence: what the box looked like in its last minutes, whether the boot before this one ended cleanly, what
looks wrong now, and a redacted bundle of all of it to hand to whoever debugs a hard crash.

A DGX Spark that goes down hard (unified memory exhausted by CUDA, a thermal or power-off by the embedded controller, a
GB10 firmware fault) leaves almost nothing: the journal syncs every 5 minutes by default and sysstat samples every 10,
so the minutes that matter never reach the disk. This module keeps them:

- probes (pure functions of a root path, so tests point them at a fake tree): memory pressure (PSI), vmstat's
  reclaim and OOM counters, thermal zones, the GB10's two ACPI fans, the GPU's clocks and power from nvidia-smi, and
  the boot id.
- MemRing (state_dir/memring): one compact JSON line per memory sample in hourly files, fsync'd every 10 s, and on
  every sample while memory is short, under pressure or hot; 48 hours kept. Every point carries its boot id.
- Boots (state_dir/boots.json): which boot this is, what served, the last sample's time and whether the host shut
  down cleanly; previous_boot() judges the boot before this one from that record, the ring and the previous boot's
  journal, and keeps the verdict in state_dir/crashes/<boot id>.json.
- health(): findings for the page (a GPU stuck at its fail-safe clock, a journal that loses the last minutes, thin
  memory headroom, heat, an unclean end of the last boot).
- build_bundle(): a .tar.gz of the logs, the ring, the verdicts and the host's settings, every byte through redact()
  and nothing on the DENY list ever in it. A recipe is the box user's: no link in it is followed (but logs/current,
  into its logs/), no FIFO opened, nothing outside it read and no git run as root in it; the build is held to
  BUILD_TIMEOUT_S, and big texts are streamed and redacted in pieces (the low-memory guard's thread keeps running).

Wiring (memwatch, the engine, the routes and the page) lives elsewhere: memwatch calls CrashLog.on_sample(point,
serving) after each sample, the app calls note_boot() at start and mark_clean() when the host shuts down. Nothing here
raises into a caller: a reading or a command that fails is left out (and the bundle's manifest says so). Commands go
through an injectable runner, runner(cmd, timeout, env=None) -> (rc, output), never longer than CMD_TIMEOUT_MAX; the
demo (engine.DEMO) runs none and makes its content up.
"""
from __future__ import annotations

import calendar
import errno
import hashlib
import io
import json
import os
import re
import stat
import tarfile
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

import engine as engine_mod

GIB = 2 ** 30
MIB = 2 ** 20

# ── the ring ──
SEGMENT_FMT = "mem-%Y%m%dT%H.jsonl"       # UTC hours: no DST hour that happens twice
KEEP_HOURS = 48
SYNC_EVERY_S = 10.0
URGENT_AVAIL_GIB = 12.0                   # below this, every sample is fsync'd: these are the minutes before a crash
URGENT_PSI = 5.0                          # PSI memory "some" avg10, percent
URGENT_TEMP_C = 90.0
GPU_EVERY_S = 30.0                        # nvidia-smi at most this often (it forks; clocks and power move slowly)

# ── boots ──
TOUCH_EVERY_S = 30.0                      # boots.json is rewritten at most this often (the ring has the exact last)
TAIL_S = 15 * 60                          # the ring points a verdict keeps: the last 15 minutes
MAX_BOOTS = 30
MAX_HITS = 200
KERNEL_HITS = re.compile(r"Out of memory|oom-kill|Killed process|invoked oom-killer|NVRM|Xid|thermal|"
                         r"critical temperature|hung_task|soft lockup|Kernel panic|Call trace", re.I)
SHUTDOWN = re.compile(r"systemd-shutdown|Reached target.*(Shutdown|Power-Off|Reboot)|reboot: (Power down|Restarting)")
# the kernel's OOM killer, not NVRM's "Out of memory [NV_ERR_NO_MEMORY]" (a GPU allocation that failed: _GPU)
_OOM = re.compile(r"invoked oom-killer|oom-kill|Killed process|Out of memory: Kill", re.I)
_GPU = re.compile(r"NVRM|Xid")
# a panic, lockup or hang; not a bare Call trace, which a harmless WARN prints too
_PANIC = re.compile(r"Kernel panic|soft lockup|hard LOCKUP|hung_task|blocked for more than", re.I)
_HOT = re.compile(r"critical temperature|thermal.*(shutdown|critical)", re.I)
_NO_JOURNAL = re.compile(r"-- No entries --|No journal boot entry|no persistent journal|"
                         r"Failed to (look up|determine) boot|"
                         r"Data from the specified boot .* not available", re.I)
_BOOT_ROW = re.compile(r"^\s*(-?\d+)\s+([0-9a-f]{32})\b", re.M)

# ── commands and the bundle ──
CMD_TIMEOUT = 15
CMD_TIMEOUT_MAX = 20
BUNDLE_CAP = 200 * MIB                    # all files together, before compression
FILE_CAP = 8 * MIB                        # one file, unless its section says otherwise (logs keep their tail)
LOG_CAP = 16 * MIB
SMALL_CAP = 256 * 1024                    # .state files, configs, sysfs
ARCHIVE_CAP = 40 * MIB                    # one recipe log archive, repacked
START_LOGS = 10
RECIPE_ARCHIVES = 3
KEEP_EXPORTS = 3
WALK_MAX = 2000                           # entries a walk of a recipe's logs/current or .state looks at, at most
BUILD_TIMEOUT_S = 300.0                   # a bundle's whole build: past it, what's left is skipped (the export lock)
REDACT_CHUNK = 256 * 1024                 # redact() works through big texts in pieces this size, cut at lines
SPOOL_MEM = 8 * MIB                       # a streamed file spills to a temporary file past this
SYSCTL_VM = ("min_free_kbytes", "overcommit_memory", "swappiness", "watermark_scale_factor", "panic_on_oom",
             "overcommit_ratio", "watermark_boost_factor")
USER_UNITS = ("openclaw-gateway", "qwen-image")

# Files that never enter a bundle, whatever asks for them (checked by name on every file and on the finished tar).
DENY_NAMES = frozenset({"secret.key", "users.json", "tokens.json", "tls.key", ".env", "local.sh", ".netrc",
                        "token", "id_rsa", "id_ed25519", "credentials", "credentials.json"})
DENY_SUFFIXES = (".key", ".pem", ".p12", ".pfx")

# ── redaction ──
# a name that holds a secret: ends in key, token, secret, password (TENSORFOLD_API_KEY, hf_token, ngc_api_key, and
# camelCase: apiKey, botToken, authToken, accessToken, secretKey) but not max_tokens, maxTokens or tokenizer, whose
# values are evidence, nor a bare "key" (every card's id in the merged config)
_CAMEL = r"[a-z0-9](?:Key|Keys|Token|Secret|Password|Passwd|Passphrase)"
_SECRET_NAME = re.compile(r"(?i:[_.\-](?:api[_-]?)?(?:key|keys)|(?:^|[_.\-])(?:apikey|token|secret|password|"
                          r"passwd|passphrase|credentials?))$|" + _CAMEL + "$")
# an argv flag whose next item is its secret value: --api-key, --token, -password, --hf-token
_SECRET_FLAG = re.compile(r"(?i)^--?[\w-]*(?:key|token|secret|password)$")
_SECRETISH = engine_mod._SECRETISH       # the engine's rule for env names (shown_env): KEY|TOKEN|SECRET|PASSWORD anywhere
_GUARD = r"(?!\[REDACTED)"
_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S),
     "[REDACTED:private-key]"),
    (re.compile(r"(?i)(\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)" + _GUARD + r"[^\s\"',;]+"),
     r"\1[REDACTED]"),
    (re.compile(r"(?i)(\bbearer\s+)" + _GUARD + r"[A-Za-z0-9._~+/=\-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"\bhf_[A-Za-z0-9]{16,}"), "[REDACTED:hf]"),
    (re.compile(r"\bnvapi-[A-Za-z0-9_\-]{16,}"), "[REDACTED:nvapi]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "[REDACTED:sk]"),
    (re.compile(r"\bsst_[0-9a-f]{8}_[A-Za-z0-9_\-]{20,}"), "[REDACTED:app-token]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^/\s:@\"']+:[^/\s@\"']+@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)(--(?:[a-z0-9]+-)*(?:api-key|key|token|secret|password|passwd)(?:=|[ \t]+))" + _GUARD +
                r"(?!--)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"\bbot\d{6,}:[A-Za-z0-9_\-]{30,}"), "bot[REDACTED:telegram]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"), "[REDACTED:google]"),
    (re.compile(r"\b((?i:(?:[a-z0-9]+[_.\-])+(?:key|keys)|(?:[a-z0-9]+[_.\-])*(?:apikey|token|secret|password|"
                r"passwd|passphrase))|[A-Za-z0-9]*" + _CAMEL + r")\b"
                r"([\"']?[ \t]*[=:][ \t]*[\"']?)" + _GUARD + r"([^\s\"',;&}\]]{4,})"), r"\1\2[REDACTED]"),
]
_NOT_SECRET = {"true", "false", "none", "null", "yes", "no", "on", "off", "auto"}


# ─────────────────────────────── runners ────────────────────────────────

def default_runner(cmd: list[str], timeout: float = CMD_TIMEOUT, env: dict | None = None) -> tuple[int, str]:
    """engine.sh with the timeout held to CMD_TIMEOUT_MAX: (rc, output); 124 on a timeout, 127 when it's missing."""
    return engine_mod.sh(cmd, timeout=min(float(timeout), CMD_TIMEOUT_MAX), env=env)


def _runner(runner):
    if runner is not None:
        return runner
    return demo_runner if engine_mod.DEMO else default_runner


def _run(runner, cmd: list[str], timeout: float = CMD_TIMEOUT, env: dict | None = None) -> tuple[int, str]:
    """A command through `runner` that never raises."""
    try:
        if env is not None:
            rc, out = runner(cmd, min(float(timeout), CMD_TIMEOUT_MAX), env=env)
        else:
            rc, out = runner(cmd, min(float(timeout), CMD_TIMEOUT_MAX))
        return int(rc), out if isinstance(out, str) else str(out or "")
    except Exception as e:  # noqa: BLE001 — a broken runner is a failed command
        return 127, f"{type(e).__name__}: {e}"


# ─────────────────────────────── probes ─────────────────────────────────

def _p(root, rel: str) -> Path:
    return Path(root) / rel.lstrip("/")


def _read(path: Path, limit: int | None = None) -> str | None:
    try:
        with open(path, "rb") as fh:
            data = fh.read(limit) if limit else fh.read()
        return data.decode("utf-8", "replace")
    except OSError:
        return None


_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)      # 0 on Windows, where a link is checked with is_symlink() instead
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def open_regular(path, follow: bool = False):
    """A binary file object on the regular file at `path`, or OSError: never through a symbolic link at its last part
    (unless `follow`), and never a FIFO, socket or device (opened without blocking, then refused), so a file the box
    user planted in a recipe can't hang the caller or point it at a root-only file."""
    path = str(path)
    if not follow and not _O_NOFOLLOW and os.path.islink(path):
        raise OSError(errno.ELOOP, "a symbolic link", path)
    fd = os.open(path, os.O_RDONLY | _O_NONBLOCK | (0 if follow else _O_NOFOLLOW) | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", path)
        if _O_NONBLOCK and hasattr(os, "set_blocking"):
            os.set_blocking(fd, True)
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_regular(path, limit: int | None = None, follow: bool = False) -> str | None:
    """open_regular's text (the first `limit` bytes), or None."""
    try:
        with open_regular(path, follow) as fh:
            data = fh.read(limit) if limit else fh.read()
        return data.decode("utf-8", "replace")
    except OSError:
        return None


def psi(root="/") -> dict:
    """/proc/pressure/memory: {"some": {"avg10", "avg60", "avg300", "total"}, "full": {…}}; {} without PSI."""
    text = _read(_p(root, "proc/pressure/memory"))
    out: dict = {}
    for line in (text or "").splitlines():
        bits = line.split()
        if not bits or bits[0] not in ("some", "full"):
            continue
        row = {}
        for b in bits[1:]:
            k, _, v = b.partition("=")
            try:
                row[k] = int(v) if k == "total" else float(v)
            except ValueError:
                continue
        out[bits[0]] = row
    return out


def vmstat_fields(root="/") -> dict:
    """The counters of /proc/vmstat that tell memory trouble: oom_kill, allocstall_* (and their sum, allocstall),
    pgscan_direct, workingset_refault_anon, compact_fail."""
    text = _read(_p(root, "proc/vmstat"))
    out: dict = {}
    for line in (text or "").splitlines():
        k, _, v = line.partition(" ")
        if (k in ("oom_kill", "pgscan_direct", "workingset_refault_anon", "compact_fail") or k.startswith("allocstall")) \
                and v.strip().isdigit():
            out[k] = int(v)
    stalls = [v for k, v in out.items() if k.startswith("allocstall_")]
    if stalls:
        out["allocstall"] = sum(stalls)
    return out


def _zones(root):
    base = _p(root, "sys/class/thermal")
    try:
        found = [d for d in base.glob("thermal_zone*") if d.is_dir()]
    except OSError:
        return []
    return sorted(found, key=lambda d: int(re.sub(r"\D", "", d.name) or 0))


def thermal(root="/") -> list[dict]:
    """[{"zone", "type", "temp_c"}] from /sys/class/thermal/thermal_zone*; zones that can't be read are left out."""
    out = []
    for d in _zones(root):
        raw = (_read(d / "temp") or "").strip()
        if not re.fullmatch(r"-?\d+", raw):
            continue
        out.append({"zone": d.name, "type": (_read(d / "type") or "").strip() or d.name,
                    "temp_c": round(int(raw) / 1000.0, 1)})
    return out


def thermal_trips(root="/") -> list[dict]:
    """Each zone's trip points: [{"zone", "type", "trips": [{"type", "temp_c"}]}] (for the bundle)."""
    out = []
    for d in _zones(root):
        trips = []
        for f in sorted(d.glob("trip_point_*_temp")):
            raw = (_read(f) or "").strip()
            kind = (_read(d / f.name.replace("_temp", "_type")) or "").strip()
            if re.fullmatch(r"-?\d+", raw):
                trips.append({"type": kind, "temp_c": round(int(raw) / 1000.0, 1)})
        out.append({"zone": d.name, "type": (_read(d / "type") or "").strip(), "trips": trips})
    return out


def hottest(zones: list[dict]) -> dict | None:
    """The zone reading the highest temperature, or None."""
    return max(zones, key=lambda z: z["temp_c"]) if zones else None


def fans(root="/") -> list[dict]:
    """[{"name", "rpm"}] from the ACPI fans (/sys/bus/acpi/devices/PNP0C0B:*/fan_speed_rpm): a GB10 has two."""
    out = []
    try:
        devs = sorted(_p(root, "sys/bus/acpi/devices").glob("PNP0C0B:*"))
    except OSError:
        return []
    for d in devs:
        raw = (_read(d / "fan_speed_rpm") or "").strip()
        if raw.lstrip("-").isdigit():
            out.append({"name": d.name, "rpm": int(raw)})
    return out


def _num(v: str) -> float | None:
    try:
        return float(v.strip())
    except ValueError:
        return None          # [N/A], [Not Supported]


GPU_FIELDS = ("temp_c", "power_w", "power_limit_w", "sm_clock_mhz", "max_sm_clock_mhz", "util_pct")


def gpu_power(runner=None) -> dict:
    """{"temp_c", "power_w", "power_limit_w", "sm_clock_mhz", "max_sm_clock_mhz", "util_pct"} of the first GPU (None
    where nvidia-smi says [N/A]); {} without nvidia-smi."""
    rc, out = _run(_runner(runner), ["nvidia-smi", "--query-gpu=temperature.gpu,power.draw,enforced.power.limit,"
                                     "clocks.sm,clocks.max.sm,utilization.gpu", "--format=csv,noheader,nounits"],
                   timeout=8)
    if rc != 0:
        return {}
    for line in out.splitlines():
        bits = line.split(",")
        if len(bits) >= 5:
            return dict(zip(GPU_FIELDS, [_num(b) for b in bits[:len(GPU_FIELDS)]]))
    return {}


def boot_id(root="/") -> str:
    """This boot's id (/proc/sys/kernel/random/boot_id, dashes and all); "" where there is none (macOS, Windows)."""
    return (_read(_p(root, "proc/sys/kernel/random/boot_id")) or "").strip()


def boot_started(root="/") -> float | None:
    """When this boot started (btime in /proc/stat), or None."""
    m = re.search(r"^btime\s+(\d+)", _read(_p(root, "proc/stat")) or "", re.M)
    return float(m.group(1)) if m else None


def probe(root="/", runner=None, gpu: bool = False) -> dict:
    """What a ring point adds to memwatch's: {"psi": {"some10", "some60", "full10"}, "vm": vmstat_fields(),
    "temp_c": the hottest zone, "temps": {zone: °C}, "fans": [rpm, …], "gpu": gpu_power() when `gpu`}."""
    out: dict = {}
    pr = psi(root)
    if pr:
        out["psi"] = {"some10": (pr.get("some") or {}).get("avg10"), "some60": (pr.get("some") or {}).get("avg60"),
                      "full10": (pr.get("full") or {}).get("avg10")}
    vm = vmstat_fields(root)
    if vm:
        out["vm"] = vm
    zones = thermal(root)
    if zones:
        types = [z["type"] for z in zones]
        out["temps"] = {(z["type"] if types.count(z["type"]) == 1 else f"{z['type']}/{z['zone'][12:]}"): z["temp_c"]
                        for z in zones}
        out["temp_c"] = hottest(zones)["temp_c"]
    fs = fans(root)
    if fs:
        out["fans"] = [f["rpm"] for f in fs]
    if gpu:
        g = gpu_power(runner)
        if g:
            out["gpu"] = g
    return out


def journald_settings(text: str) -> dict:
    """{"Storage", "SyncIntervalSec"} from journald.conf text (the [Journal] section; the last setting wins, as in
    `systemd-analyze cat-config`'s order); a value not set is left out."""
    out: dict = {}
    section = "Journal"
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        k, eq, v = line.partition("=")
        if eq and section == "Journal" and k.strip() in ("Storage", "SyncIntervalSec"):
            out[k.strip()] = v.strip()
    return out


_UNITS = {"us": 1e-6, "usec": 1e-6, "ms": 1e-3, "msec": 1e-3, "s": 1, "sec": 1, "second": 1, "seconds": 1,
          "m": 60, "min": 60, "minute": 60, "minutes": 60, "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600,
          "d": 86400, "day": 86400, "days": 86400, "w": 604800, "week": 604800, "weeks": 604800}


def parse_timespan(text: str | None) -> float | None:
    """A systemd time span ("5min", "30s", "1min 30s", a bare number of seconds) in seconds, or None."""
    t = (text or "").strip()
    if not t:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", t):
        return float(t)
    total, pos = 0.0, 0
    for m in re.finditer(r"\s*(\d+(?:\.\d+)?)\s*([a-z]+)", t.lower()):
        if m.start() != pos or m.group(2) not in _UNITS:
            return None
        total += float(m.group(1)) * _UNITS[m.group(2)]
        pos = m.end()
    return total if pos == len(t.lower().rstrip()) and pos else None


def journald_config(root="/", runner=None) -> dict:
    """journald's effective Storage and SyncIntervalSec (seconds; 300, systemd's default, when not set), whether the
    journal is kept on disk, and where that was read: {"storage", "sync_s", "persistent", "source"}."""
    rc, text = _run(_runner(runner), ["systemd-analyze", "cat-config", "systemd/journald.conf"], timeout=10)
    source = "systemd-analyze cat-config"
    if rc != 0 or "[Journal]" not in text:
        source, parts = "files", []
        for rel in ("etc/systemd/journald.conf", "usr/lib/systemd/journald.conf.d", "run/systemd/journald.conf.d",
                    "etc/systemd/journald.conf.d"):
            p = _p(root, rel)
            files = sorted(p.glob("*.conf")) if p.is_dir() else [p]
            parts += [_read(f) or "" for f in files]
        text = "\n".join(parts)
    s = journald_settings(text)
    storage = (s.get("Storage") or "auto").lower()
    has_dir = _p(root, "var/log/journal").is_dir()
    persistent = storage == "persistent" or (storage == "auto" and has_dir)
    sync = parse_timespan(s.get("SyncIntervalSec"))
    return {"storage": storage, "sync_s": 300.0 if sync is None else sync, "persistent": persistent,
            "journal_dir": has_dir, "source": source}


def chrony_rtcsync(root="/") -> bool | None:
    """Whether chrony is set to copy the system time into the hardware clock (rtcsync); None without chrony's
    config. On a GB10 a write to the hardware clock can latch the embedded controller (see health)."""
    files = [_p(root, "etc/chrony/chrony.conf"), _p(root, "etc/chrony.conf")]
    for d in ("etc/chrony/conf.d", "etc/chrony/sources.d"):
        p = _p(root, d)
        if p.is_dir():
            files += sorted(p.glob("*.conf"))
    seen = False
    for f in files:
        text = _read(f)
        if text is None:
            continue
        seen = True
        if any(line.split("#", 1)[0].split()[:1] == ["rtcsync"] for line in text.splitlines()):
            return True
    return False if seen else None


def shutting_down(runner=None) -> bool:
    """Whether systemd is taking the host down now (`systemctl is-system-running` says "stopping"): the app asks on
    SIGTERM, to tell a host shutdown (mark_clean) from a service restart."""
    if engine_mod.DEMO and runner is None:
        return False
    rc, out = _run(_runner(runner), ["systemctl", "is-system-running"], timeout=5)
    return out.strip().splitlines()[-1:] == ["stopping"] if out.strip() else False


# ─────────────────────────────── redaction ──────────────────────────────

def secret_name(name: str) -> bool:
    """Whether a setting's name says its value is a secret (api_key, HF_TOKEN, TENSORFOLD_API_KEY, apiKey, botToken;
    not max_tokens, maxTokens or a bare key)."""
    return bool(_SECRET_NAME.search(str(name)))


def _plausible(v) -> str | None:
    """A value worth redacting wherever it appears: a string of 4+ characters that isn't a number or a flag word
    (a 4096 in a card's env must not vanish from every log)."""
    if not isinstance(v, str):
        return None
    v = v.strip()
    if len(v) < 4 or v.isdigit() or v.lower() in _NOT_SECRET or v.startswith(("[REDACTED", "{{", "•")):
        return None
    return v


def _put(out: dict, name: str, val: str):
    """Add a secret under `name`; the same name with another value gets a number (no value is ever dropped)."""
    if val in out.values():
        return
    n, key = 1, name
    while key in out:
        n += 1
        key = f"{name}#{n}"
    out[key] = val


def _walk_secrets(obj, path: tuple, out: dict):
    # by secret_name only: the engine's broader rule would hunt a TOKENIZER's "Qwen/Qwen3-…" out of every log
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            if isinstance(v, str):
                if secret_name(ks):
                    val = _plausible(v)
                    if val:
                        name = ".".join(p for p in (*path, ks) if p not in ("models", "env", "site", "state"))
                        _put(out, name or ks, val)
            else:
                _walk_secrets(v, (*path, ks), out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_secrets(v, path, out)


def env_file_secrets(path: Path, prefix: str = "") -> dict:
    """Secret-looking KEY=value assignments in a shell or .env file (a recipe's .env, scripts/local.sh): read so
    their values are redacted from logs; the files themselves are on the DENY list."""
    out: dict = {}
    # followed if it's a link (only its secrets are kept, never its text), but never a FIFO that would hang the export
    for line in (read_regular(Path(path), SMALL_CAP, follow=True) or "").splitlines():
        m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if not m or not secret_name(m.group(1)):
            continue
        val = _plausible(m.group(2).split(" #", 1)[0].strip().strip("'\""))
        if val:
            _put(out, f"{prefix}{m.group(1)}", val)
    return out


def openclaw_secrets(engine) -> dict:
    """OpenClaw's secrets, which its gateway's journal lines can carry: the gateway's auth token and password
    (openclaw.json's gateway.auth, else ~/.openclaw/gateway_token), every models.providers.*.apiKey, and every other
    secret-named value in openclaw.json (a Telegram botToken, say). Read without blocking on a FIFO."""
    out: dict = {}

    def put(name, v):
        val = _plausible(v)
        if val:
            _put(out, name, val)
    home = (((getattr(engine, "cfg", None) or {}).get("openclaw") or {}).get("home"))
    oc = None
    if home:
        text = read_regular(Path(home) / ".openclaw/openclaw.json", 4 * MIB, follow=True)
        try:
            oc = json.loads(text) if text else None
        except ValueError:
            oc = None
        tok = read_regular(Path(home) / ".openclaw/gateway_token", SMALL_CAP, follow=True)
        put("openclaw.gateway_token", (tok or "").strip())
    elif hasattr(engine, "openclaw_config"):
        try:
            oc = engine.openclaw_config()
        except Exception:  # noqa: BLE001 — a fake or half-built engine
            oc = None
    if isinstance(oc, dict):
        auth = (oc.get("gateway") or {}).get("auth") or {}
        if isinstance(auth, dict):
            put("openclaw.gateway.auth.token", auth.get("token"))
            put("openclaw.gateway.auth.password", auth.get("password"))
        providers = (oc.get("models") or {}).get("providers") or {}
        for name, prov in (providers.items() if isinstance(providers, dict) else ()):
            if isinstance(prov, dict):
                put(f"openclaw.providers.{name}.apiKey", prov.get("apiKey"))
        _walk_secrets(oc, ("openclaw",), out)
    return out


def secrets_of(engine, extra: dict | None = None) -> dict:
    """{name: value} of every secret the engine knows, for redact(): the site's api_key, the Hugging Face token, the
    NGC key, every secret-named setting in the config and the saved state, every card env value whose name looks
    secret (TENSORFOLD_API_KEY), and OpenClaw's (openclaw_secrets). `extra` adds more (app tokens: the store keeps
    only their hashes, so the caller passes any it holds; the sst_ pattern catches the rest)."""
    out: dict = {}

    def put(name, v):
        val = _plausible(v)
        if val:
            _put(out, name, val)
    for name, get in (("api_key", lambda: engine.key), ("hf_token", lambda: engine.hf_token()),
                      ("ngc_key", lambda: engine.ngc_key())):
        try:
            put(name, get())
        except Exception:  # noqa: BLE001 — a fake or half-built engine
            pass
    for path, get in ((("site",), lambda: engine.cfg), (("state",), lambda: engine.load_state())):
        try:
            _walk_secrets(get() or {}, path, out)
        except Exception:  # noqa: BLE001
            pass
    try:
        for k, v in openclaw_secrets(engine).items():
            _put(out, k, v)
    except Exception:  # noqa: BLE001
        pass
    for k, v in (extra or {}).items():
        put(str(k), v)
    return out


def _redact_piece(text: str, ordered: list, patterns) -> tuple[str, int]:
    n = 0
    seen = set()
    for name, val in ordered:
        if val in seen or val not in text:
            continue
        seen.add(val)
        n += text.count(val)
        text = text.replace(val, f"[REDACTED:{re.sub(r'[^A-Za-z0-9_.-]', '_', str(name))}]")
    for rx, repl in patterns:
        text, k = rx.subn(repl, text)
        n += k
    return text, n


def _pieces(text: str, size: int = REDACT_CHUNK):
    """`text` in pieces of about `size` characters, each cut after a line's end (a line longer than that whole)."""
    i, end = 0, len(text)
    while i < end:
        j = i + size
        if j >= end:
            yield text[i:]
            return
        nl = text.find("\n", j)
        j = end if nl < 0 else nl + 1
        yield text[i:j]
        i = j


def _redact_n(text: str, secrets: dict | None) -> tuple[str, int]:
    ordered = [(name, str(val)) for name, val in sorted((secrets or {}).items(), key=lambda kv: -len(str(kv[1])))
               if str(val)]
    if len(text) <= REDACT_CHUNK:
        return _redact_piece(text, ordered, _PATTERNS)
    # a big text (a 16 MiB log, the ring) in line-cut pieces: each regex pass is one call that holds the GIL, so the
    # low-memory guard's thread and the sampler run between pieces instead of waiting seconds. A private key spans
    # lines, so that pattern alone runs over the whole text first.
    first_rx, first_repl = _PATTERNS[0]
    text, n = first_rx.subn(first_repl, text)
    out = []
    for piece in _pieces(text):
        red, k = _redact_piece(piece, ordered, _PATTERNS[1:])
        out.append(red)
        n += k
        time.sleep(0)                     # let the other threads in
    return "".join(out), n


def redact(text: str, secrets: dict | None = None) -> str:
    """`text` with each exact secret value replaced by [REDACTED:<name>] (longest first), then the patterns: private
    keys, Authorization headers, Bearer tokens, hf_…, nvapi-…, sk-…, sst_… app tokens, credentials in URLs,
    --api-key style flags and NAME=value / "name": "value" assignments whose name ends in key, token, secret or
    password."""
    return _redact_n(text or "", secrets)[0]


def _env_item(item, secrets):
    if isinstance(item, str) and "=" in item:
        k, _, v = item.partition("=")
        if secret_name(k) or _SECRETISH.search(k):
            return f"{k}=[REDACTED]" if v else item
        return f"{k}={redact(v, secrets)}"
    return redact_json(item, secrets)


def redact_json(obj, secrets: dict | None = None):
    """A JSON value with secrets masked: string values under secret-looking names become [REDACTED], "Env" lists of
    K=V (docker inspect's Config.Env) are masked by name, the item after a secret-named flag in a list (an argv's
    "--api-key", "<value>") becomes [REDACTED], and every other string goes through redact()."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "Env" and isinstance(v, list):
                out[k] = [_env_item(x, secrets) for x in v]
            elif isinstance(v, str) and secret_name(str(k)):
                out[k] = "[REDACTED]" if v else v
            else:
                out[k] = redact_json(v, secrets)
        return out
    if isinstance(obj, list):
        out, mask = [], False
        for v in obj:
            # argv: ["--api-key", "<value>"] — the item after a secret-named flag is its value
            out.append("[REDACTED]" if mask and isinstance(v, str) and v and not v.startswith("-")
                       else redact_json(v, secrets))
            mask = isinstance(v, str) and bool(_SECRET_FLAG.match(v))
        return out
    if isinstance(obj, str):
        return redact(obj, secrets)
    return obj


def strip_secrets(obj):
    """A JSON value with every secret-named key removed (state.json for the bundle)."""
    if isinstance(obj, dict):
        return {k: strip_secrets(v) for k, v in obj.items() if not secret_name(str(k))}
    if isinstance(obj, list):
        return [strip_secrets(v) for v in obj]
    return obj


def denied(path) -> str | None:
    """Why a file must never enter a bundle (the conf dir's secret.key, users.json and tokens.json, TLS keys, a
    recipe's scripts/local.sh, .env files), or None."""
    name = Path(str(path)).name.lower()
    if name in DENY_NAMES or name.startswith(".env") or name.endswith(DENY_SUFFIXES):
        return f"{name} is on the deny list"
    return None


# ─────────────────────────────── the ring ───────────────────────────────

def _urgent(p: dict) -> bool:
    """A sample from the minutes that matter: memory short, under pressure, or hot."""
    try:
        if p.get("available") is not None and float(p["available"]) < URGENT_AVAIL_GIB:
            return True
        some = (p.get("psi") or {}).get("some10")
        if some is not None and float(some) > URGENT_PSI:
            return True
        if p.get("temp_c") is not None and float(p["temp_c"]) >= URGENT_TEMP_C:
            return True
    except (TypeError, ValueError):
        pass
    return False


def _fsync_dir(d: Path):
    try:
        fd = os.open(str(d), os.O_RDONLY)
    except OSError:
        return                  # Windows can't open a directory: its rename is durable enough
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


_LINE_T = re.compile(rb'^\{"t":(-?\d+(?:\.\d+)?)[,}]')


def _line_t(line: bytes) -> float | None:
    """A ring line's time, cheaply when "t" comes first (it does: memwatch's points start with it), else parsed; None
    for a torn or broken line."""
    body = line.rstrip(b"\r\n")
    if not body.endswith(b"}"):
        return None                      # torn mid-write
    m = _LINE_T.match(body)
    if m:
        return float(m.group(1))
    try:
        return float(json.loads(body)["t"])
    except (ValueError, KeyError, TypeError):
        return None


class MemRing:
    """Memory samples on disk (state_dir/memring/mem-YYYYmmddTHH.jsonl, UTC hours), so they outlive a hard crash.

    append() writes one JSON line per point and flushes it (a crash of this process loses nothing); it fsyncs at most
    every SYNC_EVERY_S, and on every point that is urgent (available < 12 GiB, PSI some avg10 > 5, hottest zone >=
    90 °C) or opens a new hour. Hours older than KEEP_HOURS are pruned when a new one starts."""

    def __init__(self, state_dir, boot: str | None = None, fsync=None, keep_hours: float = KEEP_HOURS,
                 sync_every: float = SYNC_EVERY_S):
        self.dir = Path(state_dir) / "memring"
        self.boot = boot
        self.keep_hours = keep_hours
        self.sync_every = sync_every
        self._fsync = fsync or os.fsync
        self._lock = threading.Lock()
        self._seg: Path | None = None          # the hour file written last
        self._synced: float | None = None
        self.syncs = 0

    @staticmethod
    def segment_name(t: float) -> str:
        return time.strftime(SEGMENT_FMT, time.gmtime(t))

    @staticmethod
    def segment_start(path: Path) -> float | None:
        try:
            return float(calendar.timegm(time.strptime(Path(path).name, SEGMENT_FMT)))
        except ValueError:
            return None

    def segments(self) -> list[Path]:
        """The hour files, oldest first."""
        try:
            return sorted(p for p in self.dir.glob("mem-*.jsonl") if self.segment_start(p) is not None)
        except OSError:
            return []

    def append(self, point: dict) -> bool:
        """Write one point (adding "boot_id" when it has none); True when it was fsync'd."""
        p = dict(point)
        if self.boot is not None:
            p.setdefault("boot_id", self.boot)
        t = float(p.get("t") or time.time())
        p["t"] = round(t, 1)
        line = json.dumps(p, separators=(",", ":"), default=str) + "\n"
        seg = self.dir / self.segment_name(t)
        with self._lock:
            try:
                new = seg != self._seg
                lead = self._start(seg) if new else ""
                # opened per point (every 2 s, cheap): no handle to leak, and a pruned or moved file is never held
                with open(seg, "a", encoding="utf-8") as fh:
                    fh.write(lead + line)
                    fh.flush()
                    if new or _urgent(p) or self._synced is None or abs(t - self._synced) >= self.sync_every:
                        self._fsync(fh.fileno())
                        self._synced = t
                        self.syncs += 1
                        synced = True
                    else:
                        synced = False
                if new:
                    self._seg = seg
                    self.prune(t)
                return synced
            except OSError:
                self._seg = None
        return False

    def _start(self, seg: Path) -> str:
        """Before the first write to an hour file: make the directory, and end a torn last line (a crash mid-write)
        so the next point isn't glued to it."""
        self.dir.mkdir(parents=True, exist_ok=True)
        if not seg.exists():
            seg.touch()
            _fsync_dir(self.dir)             # the new file's name survives a power cut too
            return ""
        try:
            with open(seg, "rb") as r:
                r.seek(0, os.SEEK_END)
                if r.tell() == 0:
                    return ""
                r.seek(-1, os.SEEK_END)
                return "" if r.read(1) == b"\n" else "\n"
        except OSError:
            return ""

    def close(self):
        """Nothing stays open between points; kept so callers can say they're done."""
        with self._lock:
            self._seg = None

    def prune(self, now: float | None = None) -> list[str]:
        """Delete the hour files that ended more than keep_hours before `now`; their names."""
        now = time.time() if now is None else now
        gone = []
        for seg in self.segments():
            start = self.segment_start(seg)
            if start is not None and start + 3600 < now - self.keep_hours * 3600 and seg != self._seg:
                try:
                    seg.unlink()
                    gone.append(seg.name)
                except OSError:
                    pass
        return gone

    def read(self, since: float | None = None, until: float | None = None, boot: str | None = None) -> list[dict]:
        """The points with since < t <= until (either may be None), of one boot if `boot`, oldest first, across the
        hour files; a torn or broken line is skipped."""
        out = []
        for seg in self.segments():
            start = self.segment_start(seg)
            if since is not None and start + 3600 <= since:
                continue
            if until is not None and start > until:
                continue
            try:
                text = seg.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    p = json.loads(line)
                    t = float(p["t"])
                except (ValueError, KeyError, TypeError):
                    continue
                if (since is not None and t <= since) or (until is not None and t > until):
                    continue
                if boot is not None and p.get("boot_id") != boot:
                    continue
                out.append(p)
        out.sort(key=lambda p: p["t"])
        return out

    def copy_lines(self, dst, since: float | None = None, until: float | None = None) -> int:
        """Write the raw lines of the points with since < t <= until into the binary file `dst`, oldest hour first,
        without parsing them into points (a 24 h ring is ~40,000 lines: the bundle streams it); a torn or broken line
        is left out. The number of lines written."""
        n = 0
        for seg in self.segments():
            start = self.segment_start(seg)
            if since is not None and start + 3600 <= since:
                continue
            if until is not None and start > until:
                continue
            try:
                fh = open(seg, "rb")
            except OSError:
                continue
            with fh:
                for line in fh:
                    t = _line_t(line)
                    if t is None or (since is not None and t <= since) or (until is not None and t > until):
                        continue
                    dst.write(line if line.endswith(b"\n") else line + b"\n")
                    n += 1
        return n

    def span(self) -> dict:
        """What the ring holds: {"first_t", "last_t", "segments", "bytes"} (the times None when it's empty)."""
        segs = self.segments()
        size, first = 0, None
        for seg in segs:
            try:
                size += seg.stat().st_size
            except OSError:
                pass
        for seg in segs[:2]:
            try:
                with open(seg, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        try:
                            first = float(json.loads(line)["t"])
                            break
                        except (ValueError, KeyError, TypeError):
                            continue
            except OSError:
                continue
            if first is not None:
                break
        last = self.last()
        return {"first_t": first, "last_t": last["t"] if last else None, "segments": len(segs), "bytes": size}

    def last(self, boot: str | None = None) -> dict | None:
        """The newest point (of `boot`), reading back from the newest hour file."""
        for seg in reversed(self.segments()):
            start = self.segment_start(seg)
            pts = self.read(since=start - 0.1, until=start + 3600, boot=boot)
            if pts:
                return pts[-1]
        return None


# ─────────────────────────────── boots ──────────────────────────────────

def _atomic_json(path: Path, obj, sync: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1, default=str)
        fh.flush()
        if sync:
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
    engine_mod.winplat.replace_file(tmp, path)


def _serving(s) -> dict | None:
    if not s:
        return None
    if isinstance(s, str):
        return {"key": s}
    if isinstance(s, dict) and s.get("key"):
        return {k: s[k] for k in ("key", "title", "window") if s.get(k) is not None}
    return None


def _when(t) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(t)))
    except (TypeError, ValueError, OverflowError):
        return "?"


class Boots:
    """The boot record (state_dir/boots.json) and the verdict on the boot before this one.

    note_boot() at the app's start, touch() with every sample (written at most every TOUCH_EVERY_S, or when what
    serves changes), mark_clean() when the host shuts down (not on a service restart)."""

    def __init__(self, state_dir, ring: MemRing | None = None, runner=None, root="/"):
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "boots.json"
        self.crash_dir = self.state_dir / "crashes"
        self.ring = ring
        self.runner = runner
        self.root = root
        self._lock = threading.Lock()
        self._written = 0.0
        self._serving_seen: dict | None = None
        self._verdict: dict | None = None
        self._verdict_for: str | None = None

    @property
    def current(self) -> str:
        return boot_id(self.root) or ("demo-boot" if engine_mod.DEMO else "")

    def load(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
            return d if isinstance(d, dict) and isinstance(d.get("boots"), list) else {"boots": []}
        except (OSError, ValueError):
            return {"boots": []}

    def boots(self) -> list[dict]:
        """Every boot recorded, oldest first."""
        return list(self.load()["boots"])

    def _save(self, d: dict):
        d["boots"] = d["boots"][-MAX_BOOTS:]
        try:
            _atomic_json(self.path, d)
        except OSError:
            pass

    def _mine(self, d: dict, now: float) -> dict:
        cur = self.current
        rec = next((b for b in d["boots"] if b.get("boot_id") == cur), None)
        if rec is None:
            rec = {"boot_id": cur, "started": boot_started(self.root) or now, "noted": now, "last_sample_t": None,
                   "serving": None, "clean": False}
            d["boots"].append(rec)
        return rec

    def note_boot(self, serving=None, now: float | None = None) -> dict:
        """Record this boot (kept as it was when the Swapper only restarted): its id, when it started, what serves."""
        now = time.time() if now is None else now
        with self._lock:
            d = self.load()
            rec = self._mine(d, now)
            if serving is not None:
                rec["serving"] = _serving(serving)
            rec["clean"] = False           # a restart after a stop that marked it clean runs on, not shut down
            rec.pop("clean_at", None)
            rec.pop("stopped_at", None)    # the service runs again in this boot
            self._save(d)
            self._written = now
            self._serving_seen = rec.get("serving")
            return dict(rec)

    def touch(self, t: float | None = None, serving=None, force: bool = False) -> bool:
        """Keep this boot's last sample time and what serves; True when boots.json was written."""
        t = time.time() if t is None else t
        sv = _serving(serving)
        with self._lock:
            if not force and t - self._written < TOUCH_EVERY_S and sv == self._serving_seen:
                return False
            d = self.load()
            rec = self._mine(d, t)
            rec["last_sample_t"] = round(t, 1)
            rec["serving"] = sv
            self._save(d)
            self._written, self._serving_seen = t, sv
            return True

    def mark_stopped(self, now: float | None = None) -> dict:
        """The service is stopping (every SIGTERM: a restart, an update, `systemctl stop`, the host going down). The
        next note_boot() in this boot clears it; one still set when the boot ended says the Swapper wasn't watching
        at its end, so a boot whose journal is lost isn't judged a crash on the Swapper's silence alone."""
        now = time.time() if now is None else now
        with self._lock:
            d = self.load()
            rec = self._mine(d, now)
            rec["stopped_at"] = round(now, 1)
            rec["last_sample_t"] = max(rec.get("last_sample_t") or 0, round(now, 1))
            self._save(d)
            return dict(rec)

    def mark_clean(self, now: float | None = None) -> dict:
        """This boot ends with a host shutdown (the app calls it when systemd stops the host)."""
        now = time.time() if now is None else now
        with self._lock:
            d = self.load()
            rec = self._mine(d, now)
            rec["clean"], rec["clean_at"] = True, round(now, 1)
            rec["last_sample_t"] = max(rec.get("last_sample_t") or 0, round(now, 1))
            self._save(d)
            return dict(rec)

    # ── the boot before this one ──
    def previous_boot(self, fresh: bool = False) -> dict | None:
        """The verdict on the boot before this one, or None when there is none to judge:

        {"boot_id", "started", "last_sample_t", "serving", "clean" (marked by a host shutdown), "unclean" (not marked
        clean and no shutdown in its journal; None when that can't be told: its journal can't be read and the service
        had been stopped before the boot ended, "stopped_at"), "reason", "ring_tail" (its last TAIL_S of ring points), "kernel_hits",
        "journal_tail" (its last 50 journal lines), "reached_shutdown" (None when its journal can't be read),
        "journal" (whether it could), "pstore" (crash dumps the firmware kept), "recorded" (whether boots.json knew
        it), "judged_at"}. Kept in crashes/<boot id>.json and reused: the boot is over, its evidence doesn't change."""
        if engine_mod.DEMO and self.runner is None:
            return demo_previous_boot()
        cur = self.current
        recs = [b for b in self.boots() if b.get("boot_id") and b.get("boot_id") != cur]
        rec = recs[-1] if recs else None
        if rec is not None and not fresh:
            if self._verdict_for == rec["boot_id"] and self._verdict:
                return self._verdict
            saved = self._saved(rec["boot_id"])
            if saved:
                self._verdict, self._verdict_for = saved, rec["boot_id"]
                return saved
        run = _runner(self.runner)
        if rec is None:
            rc, out = _run(run, ["journalctl", "--list-boots", "--no-pager"], timeout=10)
            prev = next((m.group(2) for m in _BOOT_ROW.finditer(out) if m.group(1) == "-1"), None) if rc == 0 else None
            if not prev:
                return None
            prev_dashed = _dashed(prev)
            if prev_dashed == cur:
                return None
            rec = {"boot_id": prev_dashed, "recorded": False}
            if not fresh:
                saved = self._saved(rec["boot_id"])
                if saved:
                    return saved
        verdict, final = self._judge(rec, run)
        if final:
            try:
                _atomic_json(self.crash_dir / f"{_safe(rec['boot_id'])}.json", verdict)
            except OSError:
                pass
        self._verdict, self._verdict_for = verdict, rec["boot_id"]
        return verdict

    def _saved(self, bid: str) -> dict | None:
        try:
            return json.loads((self.crash_dir / f"{_safe(bid)}.json").read_text())
        except (OSError, ValueError):
            return None

    def _judge(self, rec: dict, run) -> tuple[dict, bool]:
        bid = rec["boot_id"]
        sel = bid.replace("-", "")
        rc_k, klog = _run(run, ["journalctl", "-k", "-b", sel, "-o", "short-iso", "--no-pager"], timeout=CMD_TIMEOUT_MAX)
        rc_j, jlog = _run(run, ["journalctl", "-b", sel, "-n", "400", "-o", "short-iso", "--no-pager"])
        timed_out = 124 in (rc_k, rc_j)
        journal = rc_j == 0 and bool(jlog.strip()) and not _NO_JOURNAL.search(jlog[:400])
        hits = [ln for ln in klog.splitlines() if KERNEL_HITS.search(ln)][-MAX_HITS:] if rc_k == 0 else []
        lines = jlog.splitlines() if journal else []
        reached = bool(SHUTDOWN.search("\n".join(lines))) if journal else None
        last_t = rec.get("last_sample_t")
        tail = []
        if self.ring is not None:
            if last_t:
                tail = self.ring.read(since=float(last_t) - TAIL_S - 60, boot=bid)
            if not tail:
                last = self.ring.last(boot=bid)
                if last:
                    tail = self.ring.read(since=float(last["t"]) - TAIL_S, until=float(last["t"]), boot=bid)
            if tail:
                end = tail[-1]["t"]
                tail = [p for p in tail if p["t"] >= end - TAIL_S]
                last_t = max(float(last_t or 0), end)
        clean = bool(rec.get("clean"))
        stopped = rec.get("stopped_at")
        if clean or reached is True:
            unclean = False
        elif reached is None and stopped is not None:
            unclean = None                 # no journal, and the Swapper was stopped before the end: can't be judged
        else:
            unclean = True
        v = {"boot_id": bid, "started": rec.get("started"), "last_sample_t": last_t, "serving": rec.get("serving"),
             "clean": clean, "unclean": unclean, "reached_shutdown": reached, "journal": journal,
             "stopped_at": stopped,
             "recorded": rec.get("recorded", True), "kernel_hits": hits, "journal_tail": lines[-50:],
             "pstore": pstore_files(self.root, rec.get("started")), "ring_tail": tail, "judged_at": round(time.time(), 1)}
        v["reason"] = _reason(v)
        return v, not timed_out


def _dashed(hex32: str) -> str:
    h = hex32.replace("-", "")
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}" if len(h) == 32 else hex32


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(name))[:80] or "unknown"


def pstore_files(root="/", since: float | None = None) -> list[dict]:
    """What the firmware kept of a crashed kernel: [{"path", "bytes", "t"}] in /sys/fs/pstore and
    /var/lib/systemd/pstore (which keeps every past crash's: `since` leaves out the ones older than a boot)."""
    out = []
    for rel in ("sys/fs/pstore", "var/lib/systemd/pstore"):
        base = _p(root, rel)
        try:
            for f in sorted(base.rglob("*")):
                if f.is_file():
                    st = f.stat()
                    if since is not None and st.st_mtime < since:
                        continue
                    out.append({"path": "/" + str(f.relative_to(Path(root))).replace(os.sep, "/"),
                                "bytes": st.st_size, "t": round(st.st_mtime, 1)})
        except OSError:
            continue
    return out[:200]


def _quote(line: str) -> str:
    return f"\u201c{line.strip()[:200]}\u201d."


def _reason(v: dict) -> str:
    """One paragraph on how a boot ended, from what its record, journal and ring show."""
    if v["clean"]:
        return "It shut down cleanly (the Swapper saw the host shut down)."
    if v["reached_shutdown"]:
        return "It shut down: the journal shows the shutdown."
    if v.get("unclean") is None and v.get("stopped_at"):
        return (f"Can't tell how it ended: its journal can't be read (it isn't kept on disk), and the Swapper was "
                f"stopped at {_when(v['stopped_at'])}, before the boot ended (a `systemctl stop`, an update or a "
                "shutdown), so it wasn't watching. Not counted as a crash.")
    hits = v.get("kernel_hits") or []
    end = f" at {_when(v['last_sample_t'])}" if v.get("last_sample_t") else ""
    what = (v.get("serving") or {}).get("title") or (v.get("serving") or {}).get("key")
    serving = f", while {what} served" if what else ""
    bits = [f"It ended{end} with no shutdown{serving}."]
    panic = [h for h in hits if _PANIC.search(h)]
    oom = [h for h in hits if _OOM.search(h) and "NVRM" not in h]
    hot = [h for h in hits if _HOT.search(h)]
    gpu = [h for h in hits if _GPU.search(h)]
    if panic:
        bits.append(f"The kernel logged a panic, lockup or hang: {_quote(panic[-1])}")
    if oom:
        bits.append(f"The kernel ran out of memory and killed a process: {_quote(oom[-1])}")
    if hot:
        bits.append(f"The kernel logged a critical temperature: {_quote(hot[-1])}")
    if gpu:
        bits.append(f"The GPU driver logged {len(gpu)} message(s), the last: {_quote(gpu[-1])}")
    if v.get("pstore"):
        bits.append(f"The firmware kept {len(v['pstore'])} crash record(s) in pstore.")
    if not (panic or oom or hot or v.get("pstore")):
        if v.get("journal"):
            bits.append("Nothing in the kernel's log explains the end (no OOM kill, critical temperature or panic): a "
                        "hard power-off (power, or a thermal trip the embedded controller acts on without a log "
                        "line), a hang, or a firmware fault.")
        else:
            bits.append("Its journal can't be read (it isn't kept on disk), so the kernel's last words are lost.")
    tail = v.get("ring_tail") or []
    if tail:
        p = tail[-1]
        low = min((q.get("available") for q in tail if q.get("available") is not None), default=None)
        desc = [f"the last sample ({_when(p['t'])}) had {p.get('available', '?')} GiB available"]
        if low is not None:
            desc.append(f"{low} GiB at the lowest in its last 15 minutes")
        if (p.get("psi") or {}).get("some10") is not None:
            desc.append(f"memory pressure {p['psi']['some10']}%")
        if p.get("temp_c") is not None:
            desc.append(f"the hottest sensor at {p['temp_c']} °C")
        if p.get("fans"):
            desc.append("fans " + "/".join(str(r) for r in p["fans"]) + " RPM")
        bits.append("In the Swapper's samples: " + ", ".join(desc) + ".")
    return " ".join(bits)


# ─────────────────────────────── health ─────────────────────────────────

def _finding(level: str, code: str, title: str, detail: str, fix: str, **extra) -> dict:
    return {"level": level, "code": code, "title": title, "detail": detail, "fix": fix, **extra}


def _sentence(s: str) -> str:
    return s[:1].upper() + s[1:]


LATCH_FIX = ("Shut the box down, unplug its power for 1–5 minutes, then power it on (a reboot doesn't clear it). To "
             "keep it from coming back: let the box idle a minute or two after heavy GPU work before rebooting, and "
             "use a time sync that never writes the hardware clock (chrony without rtcsync).")


def check_latch(fan_list: list[dict], gpu: dict) -> dict | None:
    """The GB10 firmware fault: the embedded controller's thermal task didn't restart, so the SoC sits at a ~20 W
    fail-safe and the GPU near 611 MHz until AC power is removed. Its signs: every fan at 0 RPM on a running box, an
    SM clock ceiling under 1000 MHz, a power limit at 25 W or less."""
    signs = []
    fans_dead = bool(fan_list) and all(f["rpm"] == 0 for f in fan_list)
    if fans_dead:
        signs.append(f"{'both fans read' if len(fan_list) == 2 else 'every fan reads'} 0 RPM while the box runs")
    mx, lim = (gpu or {}).get("max_sm_clock_mhz"), (gpu or {}).get("power_limit_w")
    if mx is not None and mx < 1000:
        signs.append(f"nvidia-smi caps the GPU at {mx:.0f} MHz")
    if lim is not None and lim <= 25:
        signs.append(f"the GPU's power limit is {lim:.0f} W")
    if not signs:
        return None
    return _finding("critical" if fans_dead or len(signs) > 1 else "warn", "gpu_latched",
                    "The GPU may be stuck at a low clock",
                    _sentence("; ".join(signs)) + ". On a GB10 that's the sign of a known firmware fault: after a "
                    "write to the hardware clock, or a warm reboot soon after a long GPU load, the embedded "
                    "controller's thermal task can fail to restart, leaving the chip at a ~20 W fail-safe with the GPU "
                    "near 611 MHz. Boots also take about 1.5× longer.", LATCH_FIX)


LATCH_BUSY_PCT = 80          # a GPU this busy...
LATCH_SLOW_MHZ = 900         # ...that runs under this clock is the latch (a healthy GB10 works near 2 GHz)
LATCH_READINGS = 3           # in a row (nvidia-smi runs every GPU_EVERY_S: about a minute and a half)


def check_latch_load(readings: list[dict], now: float | None = None) -> dict | None:
    """The latch as it shows on a box that exposes no fans and no power limit (this firmware and kernel): the GPU
    busy while its clock stays near the fail-safe's ~611 MHz. `readings` are nvidia-smi readings with a "t", oldest
    first; the last LATCH_READINGS must all be busy and slow, and recent."""
    now = time.time() if now is None else now
    tail = [r for r in readings if r.get("t") is not None and now - float(r["t"]) <= LATCH_READINGS * GPU_EVERY_S * 2]
    tail = tail[-LATCH_READINGS:]
    if len(tail) < LATCH_READINGS:
        return None
    if not all((r.get("util_pct") or 0) >= LATCH_BUSY_PCT and r.get("sm_clock_mhz") is not None
               and r["sm_clock_mhz"] < LATCH_SLOW_MHZ for r in tail):
        return None
    clk = max(r["sm_clock_mhz"] for r in tail)
    pw = [r["power_w"] for r in tail if r.get("power_w") is not None]
    return _finding("critical", "gpu_latched", "The GPU is stuck at a low clock",
                    f"The GPU has been {min(r['util_pct'] for r in tail):.0f}% busy for about "
                    f"{LATCH_READINGS * GPU_EVERY_S // 60 or 1} minutes but runs at {clk:.0f} MHz"
                    + (f" and {max(pw):.0f} W" if pw else "") + ", where a healthy GB10 works near 2 GHz. That's the "
                    "sign of a known firmware fault: after a write to the hardware clock, or a warm reboot soon after "
                    "a long GPU load, the embedded controller's thermal task can fail to restart, leaving the chip at "
                    "a ~20 W fail-safe until AC power is removed.", LATCH_FIX)


class CrashLog:
    """One per engine: the ring, the boot record, the probes and the health checks.

    on_sample(point, serving) is memwatch's one call per sample; note_boot()/mark_clean() the app's; health() and
    previous_boot() the page's (through routes added elsewhere); build_bundle(engine) the download."""

    def __init__(self, state_dir, runner=None, root="/", fsync=None):
        self.state_dir = Path(state_dir)
        self.runner = runner
        self.root = root
        self.ring = MemRing(self.state_dir, boot=None, fsync=fsync)
        self.boots = Boots(self.state_dir, ring=self.ring, runner=runner, root=root)
        self.ring.boot = self.boots.current
        self._n = 0
        self._gpu: dict = {}
        self._gpu_t: float | None = None
        self.gpu_readings: deque = deque(maxlen=12)   # fresh nvidia-smi readings with their "t" (check_latch_load)
        self._health: tuple[float, list] | None = None
        self.last_point: dict | None = None      # the last ring point (critical() reads it: no command per status poll)

    def note_boot(self, serving=None) -> dict:
        return self.boots.note_boot(serving)

    def mark_clean(self) -> dict:
        return self.boots.mark_clean()

    def mark_stopped(self) -> dict:
        return self.boots.mark_stopped()

    def previous_boot(self, fresh: bool = False) -> dict | None:
        return self.boots.previous_boot(fresh)

    def probe(self, gpu: bool = False) -> dict:
        """probe() of this host (synthetic in the demo, which reads nothing)."""
        if engine_mod.DEMO and self.runner is None:
            return demo_probe(gpu)
        return probe(self.root, self.runner, gpu)

    def on_sample(self, point: dict, serving=None) -> dict:
        """Add the probes to a memwatch point, append it to the ring and touch the boot record; the ring's point.
        nvidia-smi runs at most every GPU_EVERY_S; the last reading rides along in between."""
        try:
            t = float(point.get("t") or time.time())
            due = self._gpu_t is None or abs(t - self._gpu_t) >= GPU_EVERY_S
            extra = self.probe(gpu=due)
            self._n += 1
            if due:
                self._gpu_t = t
            if "gpu" in extra:
                self._gpu = extra["gpu"]
                if extra["gpu"]:
                    self.gpu_readings.append({**extra["gpu"], "t": t})
            elif self._gpu:
                extra["gpu"] = self._gpu
            p = {**point, **extra}
            sv = _serving(serving)
            if sv:
                p["serving"] = sv["key"]
            self.ring.append(p)
            self.boots.touch(t, serving)
            self.last_point = p
            return p
        except Exception:  # noqa: BLE001 — the sampler never dies of the crash log
            return dict(point)

    def health(self, engine=None, fresh: bool = False, serving=None, available_gib: float | None = None) -> list[dict]:
        """Findings, most severe first: [{"level": info|warn|critical, "code", "title", "detail", "fix", …}]. Codes:
        gpu_latched, journal_volatile, journal_sync_slow (both with "action": "journald", the fix the page offers),
        low_headroom, hot, unclean_shutdown (with "boot_id"), rtc_sync. What serves and what's available come from
        engine.status() unless given. Kept for 30 s."""
        now = time.time()
        if not fresh and serving is None and available_gib is None and self._health and now - self._health[0] < 30:
            return self._health[1]
        out = self._checks(engine, serving, available_gib)
        order = {"critical": 0, "warn": 1, "info": 2}
        out.sort(key=lambda f: order.get(f["level"], 3))
        if serving is None and available_gib is None:
            self._health = (now, out)
        return out

    def critical(self) -> list[dict]:
        """The critical findings the last ring point shows (a latched GPU, a chip at 100 °C or more): for the status
        poll, which mustn't run a command or read the journal. [] before the first sample."""
        p = self.last_point or {}
        out = []
        latch = check_latch([{"name": f"fan{i}", "rpm": r} for i, r in enumerate(p.get("fans") or [])
                             if isinstance(r, int)], p.get("gpu") or {})
        if not (latch and latch["level"] == "critical"):
            latch = check_latch_load(list(self.gpu_readings), p.get("t"))
        if latch and latch["level"] == "critical":
            out.append(latch)
        if p.get("temp_c") is not None and float(p["temp_c"]) >= 100:
            out.append(_finding("critical", "hot", "The chip is running hot",
                                f"The hottest sensor reads {float(p['temp_c']):.0f} °C; the SoC shuts down hard at "
                                "about 104 °C.", "Give the box room to breathe and check that both fans spin."))
        return out

    def _checks(self, engine, serving, available_gib) -> list[dict]:
        demo = engine_mod.DEMO and self.runner is None
        out: list[dict] = []
        run = _runner(self.runner)
        linux = demo or _p(self.root, "proc").is_dir()
        if demo:
            fl = [{"name": "PNP0C0B:00", "rpm": 2100}, {"name": "PNP0C0B:01", "rpm": 2150}]
            gpu, zones = demo_probe(True)["gpu"], [{"zone": "thermal_zone0", "type": "soc", "temp_c": 71.0}]
        else:
            fl, zones = fans(self.root), thermal(self.root)
            gpu = gpu_power(run) if linux else {}
        latch = check_latch(fl, gpu)
        if not (latch and latch["level"] == "critical"):
            latch = check_latch_load(list(self.gpu_readings)) or latch
        if latch:
            out.append(latch)
        if linux and not demo:
            jc = journald_config(self.root, run)
            if not jc["persistent"]:
                out.append(_finding("warn", "journal_volatile", "The system journal isn't kept across reboots",
                                    ("/var/log/journal is missing" if jc["storage"] == "auto" else
                                     f"journald is set to Storage={jc['storage']}") +
                                    ", so the kernel's messages from before a crash are gone after the reboot — "
                                    "the evidence a hard crash needs most.",
                                    "Keep the journal on disk (Storage=persistent).", action="journald"))
            if jc["sync_s"] >= 60:
                span = f"{jc['sync_s'] / 60:g} minutes" if jc["sync_s"] >= 120 else f"{jc['sync_s']:g} seconds"
                out.append(_finding("warn", "journal_sync_slow", f"The journal reaches the disk only every {span}",
                                    f"journald's SyncIntervalSec is {span}"
                                    f"{' (the default)' if jc['sync_s'] == 300 else ''}: what was logged in the "
                                    "minutes before a hard power-off never reaches the disk (only the kernel's "
                                    "critical messages are written at once).",
                                    "Have journald write to the disk every 15 seconds (SyncIntervalSec=15s).",
                                    action="journald"))
        if serving is None or available_gib is None:
            try:
                st = engine.status() if engine is not None else {}
            except Exception:  # noqa: BLE001
                st = {}
            if serving is None:
                serving = st.get("active")
            if available_gib is None:
                available_gib = (st.get("memory") or {}).get("available")
        if serving and available_gib is not None and float(available_gib) < 5:
            title = serving
            try:
                title = engine.models[serving]["title"]
            except Exception:  # noqa: BLE001
                pass
            out.append(_finding("warn", "low_headroom", f"Little memory to spare while {title} serves",
                                f"{float(available_gib):.1f} GiB available (under 5 GiB). On the Spark's unified memory "
                                "CUDA allocations come out of the same RAM and can't be swapped: a burst (a long "
                                "prompt, a picture for a vision model, another tab starting) can use it up faster "
                                "than any guard reacts.",
                                "Serve a smaller window, or stop what runs beside it (pictures, voice, media)."))
        hot = hottest(zones)
        if hot and hot["temp_c"] >= 95:
            out.append(_finding("critical" if hot["temp_c"] >= 100 else "warn", "hot", "The chip is running hot",
                                f"The hottest sensor ({hot['type']}) reads {hot['temp_c']:.0f} °C. The SoC's only trip "
                                "point is a critical shutdown at about 104 °C, and the embedded controller, not Linux, "
                                "runs the fans.",
                                "Give the box room to breathe (nothing against its vents, a cooler spot) and check that "
                                "both fans spin."))
        prev = self.previous_boot() if (linux or demo) else None
        if prev and prev.get("unclean"):
            out.append(_finding("critical", "unclean_shutdown", "The box went down without shutting down",
                                prev.get("reason") or "", "Download the crash log now: it holds the memory, "
                                "temperatures and logs up to the end. Note when it happened and what was running.",
                                boot_id=prev.get("boot_id")))
        if fl and linux and not demo:
            rtc = chrony_rtcsync(self.root)
            timesyncd = _run(run, ["systemctl", "is-active", "systemd-timesyncd"], timeout=5)[1].strip() == "active"
            if rtc or timesyncd:
                out.append(_finding("info", "rtc_sync", "The clock sync writes the hardware clock",
                                    ("chrony is set to rtcsync" if rtc else "systemd-timesyncd keeps the kernel's clock "
                                     "synced, and the kernel then writes the hardware clock") +
                                    ". On a GB10 such a write can leave the embedded controller's thermal task stopped "
                                    "(the GPU then stays near 611 MHz until the power is unplugged).",
                                    "Use chrony without rtcsync."))
        return out


# ─────────────────────────────── for the engine and the page ────────────

def hits_summary(hits: list[str]) -> dict:
    """The kernel's lines from a boot's end, counted the way _reason reads them: {"oom", "gpu", "panic", "hot",
    "text"} ("2 GPU-driver messages; no OOM kill, panic or critical temperature")."""
    hits = hits or []
    n = {"oom": sum(1 for h in hits if _OOM.search(h) and "NVRM" not in h),
         "gpu": sum(1 for h in hits if _GPU.search(h)),
         "panic": sum(1 for h in hits if _PANIC.search(h)),
         "hot": sum(1 for h in hits if _HOT.search(h))}
    said = []
    if n["oom"]:
        said.append(f"{n['oom']} OOM-kill line(s)")
    if n["panic"]:
        said.append(f"{n['panic']} panic, lockup or hang line(s)")
    if n["hot"]:
        said.append(f"{n['hot']} critical-temperature line(s)")
    if n["gpu"]:
        said.append(f"{n['gpu']} GPU-driver message(s)")
    none = [w for k, w in (("oom", "OOM kill"), ("panic", "panic"), ("hot", "critical temperature")) if not n[k]]
    tail = ("no " + (", ".join(none[:-1]) + " or " + none[-1] if len(none) > 1 else none[0])) if none else ""
    n["text"] = "; ".join(x for x in ("; ".join(said), tail) if x) or "nothing in the kernel's log"
    return n


def crash_summary(v: dict | None) -> dict | None:
    """What the page's banner says of a boot that ended uncleanly (None for a clean one): {"boot_id", "t" (its last
    sample), "key", "title", "available_gib", "temp_c" (at its last sample), "kernel" (hits_summary's text),
    "journal", "reason"}."""
    if not v or not v.get("unclean"):
        return None
    tail = v.get("ring_tail") or []
    last = tail[-1] if tail else {}
    sv = v.get("serving") or {}
    key = sv.get("key") or last.get("serving")
    return {"boot_id": v.get("boot_id"), "t": v.get("last_sample_t") or last.get("t"), "key": key,
            "title": sv.get("title"), "available_gib": last.get("available"), "temp_c": last.get("temp_c"),
            "kernel": hits_summary(v.get("kernel_hits") or [])["text"], "journal": bool(v.get("journal")),
            "reason": v.get("reason") or "", "demo": bool(v.get("demo"))}


KEEP_RUNS = 6                             # crashed runs' logs kept per container in crashes/<boot>/


def _docker_time(v) -> float | None:
    """docker inspect's RFC 3339 time ("2026-12-15T19:46:37.123456789Z") in seconds, or None (its zero time too)."""
    try:
        t = float(calendar.timegm(time.strptime(str(v)[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return None
    return t if t > 0 else None


def keep_exited_run(state_dir, container: str, boot: str, runner=None, secrets: dict | None = None,
                    now: float | None = None, prev_boot: str | None = None,
                    boot_start: float | None = None) -> list[str]:
    """Before a recipe's start.sh runs again (its cleanup removes the old container, and its log with it): when
    `container` exists and has exited, copy its `docker logs --timestamps` and its redacted `docker inspect` into
    state_dir/crashes/<boot>/ — <prev_boot>/ when the run started before this boot did (`boot_start`). The paths
    written; [] when there was nothing to keep."""
    run = _runner(runner)
    rc, out = _run(run, ["docker", "inspect", container], timeout=15)
    try:
        info = json.loads(out)[0] if rc == 0 else None
    except (ValueError, IndexError, TypeError):
        info = None
    if not isinstance(info, dict) or ((info.get("State") or {}).get("Status") not in ("exited", "dead")):
        return []
    now = time.time() if now is None else now
    started = _docker_time((info.get("State") or {}).get("StartedAt"))
    if prev_boot and boot_start and started is not None and started < boot_start:
        boot = prev_boot                    # the run the box went down with, not one of this boot
    d = Path(state_dir) / "crashes" / _safe(boot or "unknown-boot")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    base = f"{_safe(container)}-{stamp}"
    written = []
    try:
        d.mkdir(parents=True, exist_ok=True)
        # the tail only: a long run's log can be gigabytes, and its last lines are the ones about the end
        rc_l, logs = _run(run, ["docker", "logs", "--timestamps", "--tail", "100000", container],
                          timeout=CMD_TIMEOUT_MAX)
        (d / f"{base}.log").write_text(logs if rc_l == 0 else f"(docker logs failed, rc {rc_l}: {logs[-400:]})\n",
                                       encoding="utf-8")
        written.append(str(d / f"{base}.log"))
        _atomic_json(d / f"{base}.inspect.json", redact_json(info, secrets or {}))
        written.append(str(d / f"{base}.inspect.json"))
        for suffix in (".log", ".inspect.json"):
            old = sorted(d.glob(f"{_safe(container)}-*{suffix}"), key=_mtime, reverse=True)[KEEP_RUNS:]
            for f in old:
                f.unlink(missing_ok=True)
    except OSError:
        pass
    return written


JOURNALD_DROPIN = "etc/systemd/journald.conf.d/50-spark-swapper.conf"
JOURNALD_TEXT = ("# Written by Spark Swapper (Settings ▸ Diagnostics): keep the journal across reboots and write\n"
                 "# it to the disk every 15 s, so the minutes before a hard crash survive it.\n"
                 "[Journal]\nStorage=persistent\nSyncIntervalSec=15s\n")


def fix_journald(root="/", runner=None) -> tuple[bool, str]:
    """Keep the journal on disk and sync it every 15 s: the drop-in JOURNALD_DROPIN, /var/log/journal, then
    systemd-tmpfiles and a restart of systemd-journald. (ok, what happened). Refused in the demo."""
    if engine_mod.DEMO and runner is None:
        return False, "The demo doesn't change the host's journal settings."
    run = _runner(runner)
    said = []
    try:
        conf = _p(root, JOURNALD_DROPIN)
        conf.parent.mkdir(parents=True, exist_ok=True)
        tmp = conf.with_name(conf.name + ".tmp")
        tmp.write_text(JOURNALD_TEXT)
        os.chmod(tmp, 0o644)
        os.replace(tmp, conf)
        said.append(f"wrote /{JOURNALD_DROPIN}")
        _p(root, "var/log/journal").mkdir(parents=True, exist_ok=True)
        said.append("made /var/log/journal")
    except OSError as e:
        return False, "; ".join(said + [f"couldn't write the settings: {e}"])
    ok = True
    for cmd in (["systemd-tmpfiles", "--create", "--prefix", "/var/log/journal"],
                ["systemctl", "restart", "systemd-journald"], ["journalctl", "--flush"]):
        rc, out = _run(run, cmd, timeout=20)
        said.append(f"{' '.join(cmd)}: {'ok' if rc == 0 else f'failed (rc {rc}) {out.strip()[-200:]}'}")
        if rc != 0 and cmd[0] != "journalctl":
            ok = False
    return ok, "; ".join(said)


def diagnostics(engine, crash: CrashLog | None = None) -> dict:
    """GET /api/diagnostics: {"health", "last_crash" (with "acked"), "previous_boot" (the verdict without its long
    lists), "ring" (MemRing.span), "journal" (journald_config), "exports", "guard" (the low-memory guard's settings,
    whether it runs and its last stop), "demo"}."""
    crash = crash or getattr(engine, "crashlog", None) or CrashLog(engine.state_dir)
    demo = engine_mod.DEMO and crash.runner is None
    try:
        findings = crash.health(engine)
    except Exception as e:  # noqa: BLE001
        findings = [_finding("info", "health_failed", "The checks failed", str(e), "")]
    try:
        v = crash.previous_boot()
    except Exception:  # noqa: BLE001
        v = None
    prev = {k: v.get(k) for k in ("boot_id", "started", "last_sample_t", "serving", "clean", "unclean", "journal",
                                  "reached_shutdown", "reason", "judged_at")} if v else None
    if prev is not None:
        prev["kernel"] = hits_summary(v.get("kernel_hits") or [])["text"]
    try:
        st = engine.load_state() or {}
    except Exception:  # noqa: BLE001
        st = {}
    lc = getattr(engine, "last_crash", None) or crash_summary(v)
    if lc:
        lc = {**lc, "acked": st.get("crash_ack") == lc.get("boot_id")}
    if demo:
        journal = {"storage": "auto", "sync_s": 300.0, "persistent": True, "journal_dir": True, "source": "demo"}
    else:
        try:
            journal = journald_config(crash.root, crash.runner)
        except Exception:  # noqa: BLE001
            journal = None
    try:
        import lowmem
        guard = {**lowmem.settings(engine.cfg), "running": bool(getattr(getattr(engine, "lowmem", None), "running",
                                                                        False)),
                 "last": st.get("guard_stop")}
    except Exception:  # noqa: BLE001
        guard = None
    return {"health": findings, "last_crash": lc, "previous_boot": prev, "ring": crash.ring.span(), "journal": journal,
            "exports": list_exports(engine.state_dir), "guard": guard, "demo": demo}


def previous_boot_memory(engine, crash: CrashLog | None = None, span_s: float = 3600) -> dict:
    """GET /api/memory?boot=prev: the ring's points from the last `span_s` of the boot before this one (the Memory
    tab draws them as it draws this boot's), with the verdict's boot id, end and reason."""
    crash = crash or getattr(engine, "crashlog", None) or CrashLog(engine.state_dir)
    try:
        v = crash.previous_boot()
    except Exception:  # noqa: BLE001
        v = None
    out = {"boot": "prev", "boot_id": None, "end_t": None, "unclean": None, "reason": None, "history": [],
           "interval": 2.0, "keep_s": int(span_s)}
    if not v:
        return out
    bid, end = v.get("boot_id"), v.get("last_sample_t")
    if not end:
        last = crash.ring.last(boot=bid)
        end = last["t"] if last else None
    pts = crash.ring.read(since=float(end) - span_s, until=float(end) + 60, boot=bid) if end else []
    if not pts and engine_mod.DEMO and end:
        # the demo has no ring of a past boot: its synthetic one, with a map the chart can stack
        for p in demo_ring(float(end), span_s / 3600, step=10.0):
            used = p["total"] - p["available"]
            p["map"] = {"gpu": round(used - 9.5, 2), "anon": 3.4, "shmem": 0.4, "kernel": 1.9, "cache": 7.6,
                        "parked": 0.3, "free": round(p["available"] - 4.1, 2)}
            p["containers"] = {"glm53-spark": round(used - 10.0, 2)}
            pts.append(p)
    out.update(boot_id=bid, end_t=end, unclean=v.get("unclean"), reason=v.get("reason"), history=pts)
    return out


# ─────────────────────────────── the bundle ─────────────────────────────

class _Bundle:
    """The tar being written: every file redacted, capped, hashed and checked against the deny list, and the whole
    build held to BUILD_TIMEOUT_S (past it, every file and command left is skipped, so the export lock comes back)."""

    def __init__(self, tar: tarfile.TarFile, top: str, secrets: dict, runner, cap: int, now: float,
                 timeout: float = BUILD_TIMEOUT_S):
        self.tar, self.top, self.secrets, self.runner, self.cap, self.now = tar, top, secrets, runner, cap, now
        self.deadline = time.monotonic() + timeout
        self.timeout = timeout
        self.files: list[dict] = []
        self.commands: list[dict] = []
        self.skipped: list[dict] = []
        self.errors: list[str] = []
        self.total = 0

    def skip(self, what: str, why: str):
        self.skipped.append({"what": str(what), "why": str(why)[:300]})

    def left(self) -> float:
        """Seconds the build has left (0 once it's over its time)."""
        return max(0.0, self.deadline - time.monotonic())

    def late(self, what: str) -> bool:
        """Past the build's time: `what` is skipped (and said so)."""
        if self.left() > 0:
            return False
        self.skip(what, f"the export's {self.timeout:g} s time limit is reached")
        return True

    def _add(self, arc: str, fh, size: int, source: str, truncated: bool, n: int, digest: str, orig: int) -> bool:
        if self.total + size > self.cap:
            self.skip(source, f"the bundle's {self.cap // MIB} MB cap is reached")
            return False
        info = tarfile.TarInfo(f"{self.top}/{arc}")
        info.size, info.mtime, info.mode = size, int(self.now), 0o644
        self.tar.addfile(info, fh)
        self.total += size
        self.files.append({"path": arc, "source": source, "bytes": size, "sha256": digest,
                           "truncated": truncated, "redacted": n, "source_bytes": orig})
        return True

    def add_bytes(self, arc: str, data: bytes, source: str, cap: int = FILE_CAP, truncated: bool = False,
                  source_bytes: int | None = None) -> bool:
        why = denied(arc) or denied(source)
        if why:
            self.skip(source, why)
            return False
        if self.late(source):
            return False
        orig = len(data) if source_bytes is None else source_bytes
        if len(data) > cap:
            data, truncated = _tail(data, cap), True
        data, n = _redact_bytes(data, self.secrets)
        return self._add(arc, io.BytesIO(data), len(data), source, truncated, n, hashlib.sha256(data).hexdigest(),
                         orig)

    def add_text(self, arc: str, text: str, source: str, cap: int = FILE_CAP) -> bool:
        return self.add_bytes(arc, (text or "").encode("utf-8", "replace"), source, cap)

    def add_json(self, arc: str, obj, source: str, cap: int = FILE_CAP) -> bool:
        return self.add_text(arc, json.dumps(redact_json(obj, self.secrets), indent=1, default=str), source, cap)

    def add_stream(self, arc: str, src, source: str, cap: int = FILE_CAP) -> bool:
        """A big text from a seekable binary file (the ring, spooled): its last `cap` bytes, from a line, redacted in
        REDACT_CHUNK pieces into a spooled temporary file and added from there, never held whole in memory."""
        why = denied(arc) or denied(source)
        if why:
            self.skip(source, why)
            return False
        if self.late(source):
            return False
        src.seek(0, os.SEEK_END)
        orig = src.tell()
        truncated = orig > cap
        src.seek(orig - cap if truncated else 0)
        if truncated:
            head = src.read(4096)
            nl = head.find(b"\n")
            src.seek(orig - cap + (nl + 1 if nl >= 0 else 0))
        digest, size, n = hashlib.sha256(), 0, 0
        with tempfile.SpooledTemporaryFile(max_size=SPOOL_MEM) as out:
            while True:
                piece = src.read(REDACT_CHUNK)
                if not piece:
                    break
                if not piece.endswith(b"\n"):
                    piece += src.readline()
                red, k = _redact_bytes(piece, self.secrets)
                out.write(red)
                digest.update(red)
                size += len(red)
                n += k
                time.sleep(0)             # the guard and the sampler run between pieces
            out.seek(0)
            return self._add(arc, out, size, source, truncated, n, digest.hexdigest(), orig)

    def add_file(self, arc: str, path, cap: int = FILE_CAP, within=None) -> bool:
        """A file's last `cap` bytes, redacted. Never through a symbolic link, never a FIFO or device (open_regular),
        never a file the deny list names, by its own name or by what it resolves to, and, with `within` (a directory),
        never one that resolves outside it."""
        path = Path(path)
        why = denied(path) or denied(arc)
        if why:
            self.skip(str(path), why)
            return False
        if self.late(str(path)):
            return False
        real = Path(os.path.realpath(path))
        why = denied(real)
        if why:
            self.skip(str(path), f"it leads to {real}, and {why}")
            return False
        if within is not None and not _inside(real, within):
            self.skip(str(path), f"it leads to {real}, outside {within}")
            return False
        try:
            with open_regular(path) as fh:
                size = os.fstat(fh.fileno()).st_size
                if size > cap:
                    fh.seek(size - cap)
                data = fh.read(cap)
        except OSError as e:
            why = "a symbolic link (never followed)" if e.errno == errno.ELOOP else \
                "not a regular file" if e.errno == errno.EINVAL else f"unreadable: {e.strerror or e}"
            self.skip(str(path), why)
            return False
        trunc = size > cap
        if trunc:
            data = _from_line(data)
        return self.add_bytes(arc, data, str(path), cap, truncated=trunc, source_bytes=size)

    def run(self, cmd: list[str], timeout: float = CMD_TIMEOUT, env: dict | None = None) -> tuple[int, str]:
        left = self.left()
        if left < 1:
            self.commands.append({"cmd": redact(" ".join(cmd), self.secrets), "rc": 124, "seconds": 0.0})
            return 124, f"not run: the export's {self.timeout:g} s time limit is reached"
        t0 = time.monotonic()
        rc, out = _run(self.runner, cmd, min(float(timeout), left), env)
        self.commands.append({"cmd": redact(" ".join(cmd), self.secrets), "rc": rc,
                              "seconds": round(time.monotonic() - t0, 2)})
        return rc, out

    def add_cmd(self, arc: str, cmd: list[str], timeout: float = CMD_TIMEOUT, cap: int = FILE_CAP,
                env: dict | None = None) -> tuple[int, str]:
        rc, out = self.run(cmd, timeout, env)
        if rc == 127:
            self.skip(" ".join(cmd), f"not available: {out.strip()[:200]}")
        else:
            self.add_text(arc, f"$ {' '.join(cmd)}\n# rc={rc}\n{out}\n", " ".join(cmd), cap)
        return rc, out

    def section(self, name: str, fn, *args):
        if self.late(f"the {name} section"):
            return
        try:
            fn(self, *args)
        except Exception as e:  # noqa: BLE001 — one broken section doesn't lose the others
            self.errors.append(f"{name}: {type(e).__name__}: {e}")


def _inside(path, base) -> bool:
    """Whether `path` (resolved) is `base` (resolved) or under it."""
    try:
        Path(os.path.realpath(path)).relative_to(os.path.realpath(base))
        return True
    except ValueError:
        return False


def _walk(top: Path, limit: int, max_entries: int = WALK_MAX) -> list[Path]:
    """The regular-looking files under `top`, sorted per directory, at most `limit`, looking at no more than
    `max_entries` entries: no symbolic link is followed or returned, a link to a directory is never entered."""
    out: list[Path] = []
    seen = 0
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        seen += len(dirnames) + len(filenames)
        dirnames[:] = sorted(d for d in dirnames if not os.path.islink(os.path.join(dirpath, d)))
        for name in sorted(filenames):
            f = Path(dirpath) / name
            if f.is_symlink():
                continue
            out.append(f)
            if len(out) >= limit:
                return out
        if seen >= max_entries:
            break
    return out


def _tail(data: bytes, cap: int) -> bytes:
    """The last `cap` bytes, starting at a line: a crash's evidence is at the end of a log."""
    return _from_line(data[-cap:]) if len(data) > cap else data


def _from_line(data: bytes) -> bytes:
    """A tail cut mid-line starts at its next line (unless no line ends near the start: binary)."""
    nl = data.find(b"\n")
    return data[nl + 1:] if 0 <= nl < 4096 else data


def _redact_bytes(data: bytes, secrets: dict) -> tuple[bytes, int]:
    try:
        text, n = _redact_n(data.decode("utf-8"), secrets)
        return text.encode("utf-8"), n
    except UnicodeDecodeError:
        text, n = _redact_n(data.decode("latin-1"), secrets)   # byte for byte: binary survives, secrets don't
        return text.encode("latin-1"), n


def _host(engine) -> str:
    try:
        h = engine.hostname()
    except Exception:  # noqa: BLE001
        h = "spark"
    return re.sub(r"[^A-Za-z0-9.-]", "-", h or "spark")[:60] or "spark"


def _status(engine) -> dict:
    try:
        return engine.status() or {}
    except Exception:  # noqa: BLE001
        return {}


def bundle_cards(engine, serving: str | None = None) -> list[str]:
    """The recipe cards a bundle looks into: every recipe-script (or Flash) card installed, serving, last switched to
    or wanted."""
    try:
        st = engine.load_state() or {}
    except Exception:  # noqa: BLE001
        st = {}
    wanted = {serving, (st.get("last_swap") or {}).get("to"), st.get("desired")} - {None}
    out = []
    for key, m in list((getattr(engine, "models", None) or {}).items()):
        if m.get("kind") not in ("recipe-script", "flash-vllm") or not m.get("dir"):
            continue
        if key in wanted or (Path(m["dir"]) / "start.sh").is_file():
            out.append(key)
    return out


def _section_swapper(b: _Bundle, engine, crash: CrashLog, hours: float, findings: list, prev: dict | None):
    sd = Path(engine.state_dir)
    b.add_file("swapper/activity.log", getattr(engine, "activity_file", sd / "activity.log"), LOG_CAP)
    try:
        st = engine.load_state()
    except Exception:  # noqa: BLE001
        st = {}
    b.add_json("swapper/state.json", strip_secrets(st or {}), str(sd / "state.json"))
    cfgp = getattr(engine, "config_path", None)
    if cfgp:
        try:
            b.add_json(f"swapper/conf/{Path(cfgp).name}", json.loads(Path(cfgp).read_text()), str(cfgp))
        except (OSError, ValueError) as e:
            b.skip(str(cfgp), f"unreadable: {e}")
    conf = Path(getattr(engine, "conf_dir", None) or (Path(cfgp).parent if cfgp else sd))
    listing = []
    for f in sorted(conf.iterdir()) if conf.is_dir() else []:
        if not f.is_file():
            continue
        listing.append(f"{f.stat().st_size:>12}  {f.name}{'  (never bundled)' if denied(f) else ''}")
        if cfgp and f.resolve() == Path(cfgp).resolve():
            continue
        if f.suffix in (".json", ".crt", ".conf", ".txt") or denied(f):
            b.add_file(f"swapper/conf/{f.name}", f, SMALL_CAP, within=conf)   # the deny list refuses the secret ones
    b.add_text("swapper/conf/LISTING.txt", "\n".join(listing) + "\n", str(conf))
    cust = sd / "custom_models.json"
    if cust.is_file():
        try:
            b.add_json("swapper/custom_models.json", json.loads(cust.read_text()), str(cust))
        except (OSError, ValueError):
            b.skip(str(cust), "unreadable")
    logs = sorted([*sd.glob("start-*.log"), *sd.glob("flash-start-*.log")], key=_mtime, reverse=True)
    for f in logs[:START_LOGS]:
        b.add_file(f"swapper/jobs/{f.name}", f, LOG_CAP, within=sd)
    if len(logs) > START_LOGS:
        b.skip(f"{len(logs) - START_LOGS} older start logs", f"only the newest {START_LOGS} are kept")
    since = b.now - hours * 3600
    # streamed: raw lines into a spooled file, redacted in pieces into the tar (never 24 h of points as dicts)
    with tempfile.SpooledTemporaryFile(max_size=SPOOL_MEM) as spool:
        n = crash.ring.copy_lines(spool, since=since)
        if not n and engine_mod.DEMO:
            for p in demo_ring(b.now, hours):
                spool.write((json.dumps(p, separators=(",", ":"), default=str) + "\n").encode())
        b.add_stream("swapper/memring.jsonl", spool, str(crash.ring.dir), cap=64 * MIB)
    end = (prev or {}).get("last_sample_t")
    if end and float(end) <= since and not engine_mod.DEMO:     # a crash older than the window: its last hour too
        last = crash.ring.read(since=float(end) - 3600, until=float(end) + 60, boot=prev.get("boot_id"))
        b.add_text("swapper/memring-previous-boot.jsonl", "".join(json.dumps(p, separators=(",", ":"), default=str)
                                                                  + "\n" for p in last), str(crash.ring.dir))
    if crash.boots.path.is_file():
        b.add_file("swapper/boots.json", crash.boots.path, SMALL_CAP)
    for f in sorted(crash.boots.crash_dir.glob("*.json")) if crash.boots.crash_dir.is_dir() else []:
        b.add_file(f"swapper/crashes/{f.name}", f, FILE_CAP, within=crash.state_dir)
    # the crashed runs' container logs and inspects (keep_exited_run), newest boot first
    subdirs = sorted((d for d in crash.boots.crash_dir.iterdir() if d.is_dir() and not d.is_symlink()), key=_mtime,
                     reverse=True) if crash.boots.crash_dir.is_dir() else []
    for d in subdirs[:5]:
        for f in sorted(d.iterdir(), key=_mtime, reverse=True)[:2 * KEEP_RUNS]:
            if f.is_file() and not f.is_symlink():
                b.add_file(f"swapper/crashes/{d.name}/{f.name}", f, LOG_CAP, within=crash.state_dir)
    b.add_json("swapper/health.json", findings, "health()")
    mw = getattr(engine, "memwatch", None)
    if mw is not None and getattr(mw, "points", None):
        try:
            b.add_json("swapper/memwatch.json", mw.report(0), "memwatch.report()")
        except Exception as e:  # noqa: BLE001
            b.skip("memwatch.report()", str(e))


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _recipe_logs_current(d: Path, real: Path) -> Path | None:
    """A recipe's logs/current, the one link the bundle follows (start.sh points it at the run's log folder): the
    folder it resolves to, if that is inside the recipe's own logs/ (itself inside the recipe), else None."""
    logs = d / "logs"
    cur = logs / "current"
    if not os.path.isdir(cur):
        return None
    logs_real = Path(os.path.realpath(logs))
    if not _inside(logs_real, real):
        return None
    target = Path(os.path.realpath(cur))
    return target if _inside(target, logs_real) and target.is_dir() else None


def _section_recipes(b: _Bundle, engine, cards: list[str]):
    """Each recipe card's logs, memguard samples, log archives, .state, scripts and git state. The recipe belongs to
    the box user (and its upstream), so nothing in it is trusted: no symbolic link is followed but logs/current (into
    logs/), no file outside the recipe is read, no FIFO is opened to block, and no git runs as root in it."""
    for key in cards:
        m = engine.models.get(key) or {}
        d = Path(m["dir"])
        base = f"recipe/{key}"
        if not d.is_dir():
            b.skip(str(d), f"{key}'s recipe isn't on the disk")
            continue
        real = Path(os.path.realpath(d))
        logs = d / "logs"
        logs_ok = logs.is_dir() and _inside(logs, real)
        cur = _recipe_logs_current(d, real) if logs_ok else None
        if cur is None and os.path.lexists(logs / "current"):
            b.skip(str(logs / "current"), "it leads outside the recipe's logs/ (not followed)")
        for f in _walk(cur, 100) if cur is not None else []:
            b.add_file(f"{base}/logs/current/{f.relative_to(cur).as_posix()}", f, LOG_CAP, within=cur)
        for f in sorted(logs.glob("memguard-samples.log*")) if logs_ok else []:
            b.add_file(f"{base}/logs/{f.name}", f, LOG_CAP, within=real)
        archives = sorted((a for a in logs.glob("*.tar.gz") if not a.is_symlink()), key=_mtime, reverse=True) \
            if logs_ok else []
        for a in archives[:RECIPE_ARCHIVES]:
            _repack(b, a, f"{base}/logs/archives/{a.name[:-7]}", within=real)
        stdir = d / ".state"
        for f in _walk(stdir, 200) if stdir.is_dir() and not stdir.is_symlink() else []:
            b.add_file(f"{base}/state/{f.relative_to(stdir).as_posix()}", f, SMALL_CAP, within=real)
        scripts = d / "scripts"
        for f in [*sorted(d.glob("*.sh")), *sorted(d.glob(".env*")),
                  *(sorted(scripts.glob("*.sh")) if scripts.is_dir() and not scripts.is_symlink() else [])]:
            if f.is_symlink():
                b.skip(str(f), "a symbolic link (never followed)")
            elif f.is_file():
                b.add_file(f"{base}/files/{f.relative_to(d).as_posix()}", f, SMALL_CAP, within=real)
        b.add_text(f"{base}/git.txt", _recipe_git(b, engine, d), f"git -C {d}")


def _recipe_git(b: _Bundle, engine, d: Path) -> str:
    """HEAD (read from .git, as the engine does) and `git status --porcelain` run as the box user, never as root: the
    checkout's .git/config is the box user's to write (core.fsmonitor, a filter driver), so a root git there would
    run what they put in it."""
    head = engine_mod.Engine.git_head(d)
    text = f"HEAD: {head or '(unreadable)'}\n\n"
    as_user = getattr(engine, "as_user", None)
    if as_user is None:
        return text + "status --porcelain: not run (no way to run it as the box user)\n"
    try:
        argv, env = as_user(["git", "-C", str(d), "status", "--porcelain"])
    except Exception as e:  # noqa: BLE001 — no such user here
        return text + f"status --porcelain: not run ({type(e).__name__}: {e})\n"
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and geteuid() == 0 and argv[:1] == ["git"]:
        try:
            owner = d.stat().st_uid
        except OSError:
            owner = -1
        if owner != 0:                    # as root still, in someone else's checkout: never
            return text + "status --porcelain: not run (it would run as root in the box user's checkout)\n"
    rc, status = b.run(argv, 15, env=env)
    return text + f"status --porcelain (rc={rc}):\n{status}\n"


def _repack(b: _Bundle, archive: Path, arc_base: str, within=None):
    """A recipe's log archive, member by member: each through the deny list and redact(); rank0.json as JSON. Opened
    as a regular file (never a link or a FIFO) inside `within`."""
    budget = ARCHIVE_CAP
    if within is not None and not _inside(archive, within):
        b.skip(str(archive), f"it leads outside {within}")
        return
    if b.late(str(archive)):
        return
    try:
        raw = open_regular(archive)
    except OSError as e:
        b.skip(str(archive), "a symbolic link (never followed)" if e.errno == errno.ELOOP else
               f"not a regular file or unreadable: {e.strerror or e}")
        return
    try:
        with raw, tarfile.open(fileobj=raw, mode="r:gz") as tf:
            for mem in tf:
                if b.left() <= 0:
                    b.skip(f"{archive}:{mem.name}", f"the export's {b.timeout:g} s time limit is reached")
                    break
                if not mem.isfile():
                    continue
                parts = [p for p in mem.name.replace("\\", "/").split("/") if p not in ("", ".", "..")]
                if not parts:
                    continue
                name = "/".join(parts)
                if denied(name):
                    b.skip(f"{archive}:{name}", denied(name))
                    continue
                if budget <= 0:
                    b.skip(f"{archive}:{name}", "the archive's share of the bundle is used up")
                    continue
                fh = tf.extractfile(mem)
                if fh is None:
                    continue
                cap = min(LOG_CAP, budget)
                if mem.size > cap:
                    fh.seek(mem.size - cap)
                data = fh.read(cap)
                trunc = mem.size > cap
                if trunc:
                    data = _from_line(data)
                if parts[-1] == "rank0.json":
                    try:
                        data = json.dumps(redact_json(json.loads(data), b.secrets), indent=1).encode()
                    except ValueError:
                        pass
                if b.add_bytes(f"{arc_base}/{name}", data, f"{archive}:{name}", cap, truncated=trunc,
                               source_bytes=mem.size):
                    budget -= b.files[-1]["bytes"]
    except (tarfile.TarError, OSError, EOFError) as e:
        b.skip(str(archive), f"unreadable archive: {e}")


def _section_docker(b: _Bundle, engine, cards: list[str], serving: str | None):
    b.add_cmd("docker/ps-a.txt", ["docker", "ps", "-a", "--no-trunc"], 15)
    names = []
    for key in [*cards, serving]:
        c = ((getattr(engine, "models", None) or {}).get(key) or {}).get("container") if key else None
        if c and c not in names:
            names.append(c)
    for c in names:
        rc, out = b.run(["docker", "inspect", c], 15)
        if rc == 0:
            try:
                b.add_json(f"docker/{c}.inspect.json", json.loads(out), f"docker inspect {c}")
            except ValueError:
                b.add_text(f"docker/{c}.inspect.txt", out, f"docker inspect {c}")
        else:
            b.skip(f"docker inspect {c}", out.strip()[:200] or f"rc={rc}")
        b.add_cmd(f"docker/{c}.logs.txt", ["docker", "logs", "--timestamps", "--tail", "20000", c], 20, LOG_CAP)


def _section_kernel(b: _Bundle, crash: CrashLog, prev_id: str | None, demo: bool):
    rc, _ = b.add_cmd("kernel/current-boot.log", ["journalctl", "-k", "-b", "0", "-o", "short-iso", "--no-pager"],
                      20, LOG_CAP)
    if rc != 0:
        b.add_cmd("kernel/dmesg.txt", ["dmesg", "-T"], 10, LOG_CAP)
    sel = prev_id.replace("-", "") if prev_id else "-1"
    _, prev = b.add_cmd("kernel/previous-boot.log", ["journalctl", "-k", "-b", sel, "-o", "short-iso", "--no-pager"],
                           20, LOG_CAP)
    _, cur = b.run(["journalctl", "-k", "-b", "0", "-o", "short-iso", "--no-pager", "-p", "warning"], 20)
    hits = [f"# previous boot ({sel})"] + [ln for ln in prev.splitlines() if KERNEL_HITS.search(ln)][-2000:]
    hits += ["", "# current boot (warnings and worse)"]
    hits += [ln for ln in cur.splitlines() if KERNEL_HITS.search(ln)][-2000:]
    b.add_text("kernel/hits.txt", "\n".join(hits) + "\n", "grep of the kernel logs")
    b.add_cmd("kernel/list-boots.txt", ["journalctl", "--list-boots", "--no-pager"], 10)
    b.add_cmd("kernel/previous-boot-journal-tail.log", ["journalctl", "-b", sel, "-n", "3000", "-o", "short-iso",
                                                        "--no-pager"], 20, LOG_CAP)
    for when, s in (("previous", sel), ("current", "0")):
        b.add_cmd(f"kernel/spark-swapper-{when}.log", ["journalctl", "-u", "spark-swapper", "-b", s, "-n", "2000",
                                                       "-o", "short-iso", "--no-pager"], 15, LOG_CAP)
    ps = [] if demo else pstore_files(crash.root)
    b.add_json("kernel/pstore.json", ps, "/sys/fs/pstore, /var/lib/systemd/pstore")
    for f in ps[:20]:
        b.add_file(f"kernel/pstore/{f['path'].strip('/').replace('/', '_')}", _p(crash.root, f["path"]), FILE_CAP)


def _section_host(b: _Bundle, engine, crash: CrashLog, demo: bool):
    root = crash.root
    if demo:
        for arc, text in DEMO_HOST_FILES.items():
            b.add_text(arc, text, "demo")
    else:
        for rel, arc in (("proc/meminfo", "meminfo.txt"), ("proc/pressure/memory", "pressure-memory.txt"),
                         ("proc/pressure/cpu", "pressure-cpu.txt"), ("proc/pressure/io", "pressure-io.txt"),
                         ("proc/vmstat", "vmstat.txt"), ("proc/zoneinfo", "zoneinfo.txt"),
                         ("proc/cmdline", "cmdline.txt"), ("proc/uptime", "uptime.txt")):
            p = _p(root, rel)
            if p.exists():
                b.add_file(f"host/{arc}", p, SMALL_CAP)
            else:
                b.skip(f"/{rel}", "missing")
        vm = []
        for name in SYSCTL_VM:
            v = _read(_p(root, f"proc/sys/vm/{name}"))
            vm.append(f"vm.{name} = {v.strip() if v is not None else '(missing)'}")
        b.add_text("host/sysctl-vm.txt", "\n".join(vm) + "\n", "/proc/sys/vm")
        b.add_json("host/sensors.json", {"fans": fans(root), "thermal": thermal(root),
                                         "trips": thermal_trips(root), "psi": psi(root),
                                         "vmstat": vmstat_fields(root)}, "sysfs")
        jc = journald_config(root, b.runner)
        b.add_json("host/summary.json", {"boot_id": boot_id(root), "boot_started": boot_started(root), "journald": jc,
                                         "chrony_rtcsync": chrony_rtcsync(root)}, "probes")
        for rel in ("etc/chrony/chrony.conf", "etc/chrony.conf", "etc/systemd/journald.conf"):
            p = _p(root, rel)
            if p.is_file():
                b.add_file(f"host/{rel.replace('/', '_')}", p, SMALL_CAP)
    for arc, cmd, t in (("swapon.txt", ["swapon", "--show"], 10),
                        ("services.txt", ["systemctl", "is-active", "systemd-oomd", "earlyoom", "chrony", "chronyd",
                                          "systemd-timesyncd", "systemd-journald"], 10),
                        ("oomctl.txt", ["oomctl"], 10),
                        ("journald-cat-config.txt", ["systemd-analyze", "cat-config", "systemd/journald.conf"], 10),
                        ("journal-disk-usage.txt", ["journalctl", "--disk-usage"], 10),
                        ("timedatectl.txt", ["timedatectl", "show"], 10),
                        ("timesync.txt", ["timedatectl", "show-timesync"], 10),
                        ("chronyc-tracking.txt", ["chronyc", "tracking"], 10),
                        ("systemd-analyze.txt", ["systemd-analyze"], 15),
                        ("nvidia-smi-q.txt", ["nvidia-smi", "-q"], 20),
                        ("nvidia-smi-power.txt", ["nvidia-smi", "--query-gpu=temperature.gpu,power.draw,"
                                                  "enforced.power.limit,clocks.sm,clocks.max.sm",
                                                  "--format=csv"], 10),
                        ("uname.txt", ["uname", "-a"], 5)):
        b.add_cmd(f"host/{arc}", cmd, t)
    user = getattr(engine, "user", "root")
    if user and user != "root" and hasattr(engine, "as_user") and not demo:
        try:
            import pwd
            uid = pwd.getpwnam(user).pw_uid
            argv, env = engine.as_user(["systemctl", "--user", "status", "--no-pager", *USER_UNITS],
                                       {"XDG_RUNTIME_DIR": f"/run/user/{uid}",
                                        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus"})
            b.add_cmd("host/user-units.txt", argv, 10, env=env)
        except (ImportError, KeyError, OSError) as e:
            b.skip("systemctl --user status", f"no such user here: {e}")


def build_bundle(engine, out_path=None, hours: float = 6, crash: CrashLog | None = None, runner=None, root="/",
                 cap: int = BUNDLE_CAP, now: float | None = None, extra_secrets: dict | None = None,
                 timeout: float = BUILD_TIMEOUT_S) -> dict:
    """Write the crash-log bundle, a .tar.gz whose one top folder is spark-swapper-crashlog-<host>-<UTC time>/ —
    manifest.json, swapper/, recipe/, docker/, kernel/, host/ — to `out_path` (default: state_dir/exports/<name>.tar.gz;
    the newest KEEP_EXPORTS there are kept). Every file is redacted (secrets_of(engine) and the patterns), capped (its
    tail kept, "truncated" noted) and checked against the deny list, and the finished tar is checked again. Returns
    the manifest with "path", "name" and "bundle_bytes" added. `crash` defaults to engine.crashlog, else one made
    for engine.state_dir; the demo runs no commands and makes its content up. The build takes at most about
    `timeout` seconds: what's left past it is skipped (and the manifest says so)."""
    now = time.time() if now is None else now
    demo = engine_mod.DEMO and runner is None
    run = _runner(runner)
    crash = crash or getattr(engine, "crashlog", None) or CrashLog(engine.state_dir, runner=runner, root=root)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    top = f"spark-swapper-crashlog-{_host(engine)}-{stamp}"
    exports = Path(engine.state_dir) / "exports"
    out = Path(out_path) if out_path else exports / f"{top}.tar.gz"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.parent == exports:
        try:
            exports.chmod(0o700)
        except OSError:
            pass
    st = _status(engine)
    serving = st.get("active")
    cards = [] if demo else bundle_cards(engine, serving)
    secrets = secrets_of(engine, extra_secrets)
    for key in cards:
        d = Path(engine.models[key]["dir"])
        for f in (d / ".env", d / "scripts" / "local.sh"):
            for k, v in env_file_secrets(f, f"{key}.{f.name}.").items():
                _put(secrets, k, v)
    try:
        findings = crash.health(engine, fresh=True)
    except Exception as e:  # noqa: BLE001
        findings = [{"level": "info", "code": "health_failed", "title": "health() failed", "detail": str(e), "fix": ""}]
    try:
        prev = crash.previous_boot()
    except Exception:  # noqa: BLE001
        prev = None
    tmp = out.with_name(out.name + ".partial")
    try:
        with tarfile.open(tmp, "w:gz", compresslevel=6) as tar:
            b = _Bundle(tar, top, secrets, run, cap, now, timeout)
            b.section("swapper", _section_swapper, engine, crash, hours, findings, prev)
            if demo:
                b.add_text("recipe/README.txt", "The demo has no recipes on its disk: a box's bundle has each recipe "
                                                "card's logs/current, memguard samples, log archives, .state and git "
                                                "state here.\n", "demo")
            else:
                b.section("recipe", _section_recipes, engine, cards)
            b.section("docker", _section_docker, engine, cards, serving)
            b.section("kernel", _section_kernel, crash, (prev or {}).get("boot_id"), demo)
            b.section("host", _section_host, engine, crash, demo)
            manifest = {"format": 1, "version": engine_mod.app_version(), "generated_at": stamp,
                        "generated_t": round(now, 1), "host": _host(engine), "hours": hours, "demo": demo,
                        "serving": serving, "cards": cards,
                        "boot": {"current": crash.boots.current, "previous": (prev or {}).get("boot_id"),
                                 "previous_unclean": (prev or {}).get("unclean"), "boots": crash.boots.boots()},
                        "files": b.files, "commands": b.commands, "skipped": b.skipped, "errors": b.errors,
                        "total_bytes": b.total, "cap_bytes": cap, "deny_list": sorted(DENY_NAMES)}
            data = json.dumps(redact_json(manifest, secrets), indent=1, default=str).encode()
            info = tarfile.TarInfo(f"{top}/manifest.json")
            info.size, info.mtime, info.mode = len(data), int(now), 0o644
            tar.addfile(info, io.BytesIO(data))
        with tarfile.open(tmp, "r:gz") as check:         # the last word: nothing denied left in, whatever added it
            bad = [n for n in check.getnames() if denied(n)]
        if bad:
            raise RuntimeError(f"refusing to write a bundle holding {', '.join(bad)}")
    except BaseException:
        tmp.unlink(missing_ok=True)      # never a half-written bundle left to serve
        raise
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    engine_mod.winplat.replace_file(tmp, out)
    if out.parent == exports:
        prune_exports(exports)
    manifest.update({"path": str(out), "name": out.name, "bundle_bytes": out.stat().st_size})
    return manifest


def prune_exports(exports: Path, keep: int = KEEP_EXPORTS) -> list[str]:
    """Keep the newest `keep` bundles in state_dir/exports; the names removed."""
    gone = []
    for f in sorted(Path(exports).glob("spark-swapper-crashlog-*.tar.gz"), key=_mtime, reverse=True)[keep:]:
        try:
            f.unlink()
            gone.append(f.name)
        except OSError:
            pass
    return gone


def list_exports(state_dir) -> list[dict]:
    """The bundles kept: [{"name", "bytes", "t"}], newest first (for a download list)."""
    d = Path(state_dir) / "exports"
    out = [{"name": f.name, "bytes": f.stat().st_size, "t": round(f.stat().st_mtime, 1)}
           for f in d.glob("spark-swapper-crashlog-*.tar.gz")] if d.is_dir() else []
    return sorted(out, key=lambda e: -e["t"])


def health(engine, crash: CrashLog | None = None, **kw) -> list[dict]:
    """CrashLog.health for `engine` (its crashlog, else one for its state dir)."""
    crash = crash or getattr(engine, "crashlog", None) or CrashLog(engine.state_dir)
    return crash.health(engine, **kw)


# ─────────────────────────────── the demo ───────────────────────────────

def demo_probe(gpu: bool = False) -> dict:
    t = time.time()
    wob = (t % 60) / 60
    out = {"psi": {"some10": round(0.4 * wob, 2), "some60": 0.2, "full10": 0.0},
           "vm": {"oom_kill": 0, "allocstall": 12, "pgscan_direct": 4410, "workingset_refault_anon": 0,
                  "compact_fail": 0},
           "temps": {"soc": round(70 + 4 * wob, 1), "acpitz": 52.0}, "temp_c": round(70 + 4 * wob, 1),
           "fans": [2100, 2150]}
    if gpu:
        out["gpu"] = {"temp_c": 71.0, "power_w": 92.4, "power_limit_w": 140.0, "sm_clock_mhz": 2405.0,
                      "max_sm_clock_mhz": 3003.0}
    return out


def demo_ring(now: float, hours: float = 6, step: float = 10.0) -> list[dict]:
    """Synthetic ring points for the demo's bundle: a model serving with ~5 GiB to spare, warm and steady."""
    import math
    out = []
    n = int(hours * 3600 / step)
    for i in range(n):
        t = now - (n - i) * step
        wob = math.sin(t / 300.0)
        out.append({"t": round(t, 1), "total": 121.7, "available": round(5.4 + 0.5 * wob, 2), "swap": 0.48,
                    "boot_id": "demo-boot", "psi": {"some10": round(max(0.0, 0.6 * wob), 2), "full10": 0.0},
                    "temp_c": round(72 + 3 * wob, 1), "fans": [2100, 2150], "serving": "glm53"})
    return out


def demo_previous_boot() -> dict:
    """The demo's verdict on its previous boot: GLM serving, an end with no shutdown and nothing in the kernel log
    (the shape of the case this module was written for)."""
    end = time.time() - 3 * 3600
    tail = [p for p in demo_ring(end, 0.25)]
    v = {"boot_id": "demo-prev-boot", "started": end - 5400, "last_sample_t": round(end, 1),
         "serving": {"key": "glm53", "title": "GLM-5.3-Flash"}, "clean": False, "unclean": True,
         "reached_shutdown": False, "journal": True, "recorded": True, "demo": True,
         "kernel_hits": ["2026-12-15T19:46:12+0000 spark kernel: NVRM: nvAssertOkFailedNoLog: Assertion failed: "
                         "Out of memory [NV_ERR_NO_MEMORY] (0x00000051)"],
         "journal_tail": ["2026-12-15T20:19:49+0000 spark spark-swapper[1234]: GET /api/status 200"],
         "pstore": [], "ring_tail": tail, "judged_at": round(time.time(), 1)}
    v["reason"] = _reason(v)
    return v


DEMO_HOST_FILES = {
    "host/meminfo.txt": "MemTotal:       127543296 kB\nMemFree:         1843200 kB\nMemAvailable:    5662310 kB\n"
                        "Cached:          4194304 kB\nSwapTotal:      16777212 kB\nSwapFree:       16265212 kB\n",
    "host/pressure-memory.txt": "some avg10=0.00 avg60=0.12 avg300=0.08 total=1834221\n"
                                "full avg10=0.00 avg60=0.00 avg300=0.00 total=20311\n",
    "host/sysctl-vm.txt": "vm.min_free_kbytes = 1048576\nvm.overcommit_memory = 0\nvm.swappiness = 10\n"
                          "vm.watermark_scale_factor = 10\nvm.panic_on_oom = 0\n",
    "host/sensors.json": json.dumps({"fans": [{"name": "PNP0C0B:00", "rpm": 2100}, {"name": "PNP0C0B:01", "rpm": 2150}],
                                     "thermal": [{"zone": "thermal_zone0", "type": "soc", "temp_c": 71.0}]}, indent=1),
    "host/summary.json": json.dumps({"boot_id": "demo-boot", "journald": {"storage": "auto", "sync_s": 300.0,
                                                                          "persistent": True},
                                     "chrony_rtcsync": None, "demo": True}, indent=1),
}


def demo_runner(cmd: list[str], timeout: float = CMD_TIMEOUT, env: dict | None = None) -> tuple[int, str]:
    """The demo's commands: canned answers, nothing run."""
    c = " ".join(cmd)
    if cmd[:1] == ["journalctl"]:
        if "--list-boots" in cmd:
            return 0, (" -1 0d3c5e8f0a1b4c2d9e7f6a5b4c3d2e1f Mon 2026-12-15 18:52:10 UTC—Mon 2026-12-15 20:20:03 UTC\n"
                       "  0 7a6b5c4d3e2f40118293a4b5c6d7e8f9 Mon 2026-12-15 21:38:44 UTC—Mon 2026-12-15 22:10:00 UTC")
        if "-k" in cmd:
            return 0, ("2026-12-15T19:46:12+0000 spark kernel: NVRM: nvAssertOkFailedNoLog: Assertion failed: Out of "
                       "memory [NV_ERR_NO_MEMORY] (0x00000051)\n2026-12-15T19:50:54+0000 spark kernel: NVRM: "
                       "nvAssertFailedNoLog: Assertion failed: OBJECT_NOT_FOUND")
        return 0, "2026-12-15T20:19:49+0000 spark spark-swapper[1234]: GET /api/status 200"
    if cmd[:1] == ["nvidia-smi"] and any(a.startswith("--query-gpu") for a in cmd):
        return 0, "71, 92.40, 140.00, 2405, 3003"
    if cmd[:2] == ["docker", "inspect"]:
        return 0, json.dumps([{"Name": f"/{cmd[-1]}", "Config": {"Env": ["TENSORFOLD_API_KEY=demo-secret-value",
                                                                         "PATH=/usr/bin"]}}])
    return 0, f"(demo) {c}: nothing runs in the demo"
