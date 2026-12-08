"""What Spark Swapper needs from Windows, for the Windows edition (AMD Strix Halo).

The Linux service reads /proc and sysfs, runs llama.cpp as a systemd unit and lives in
/etc and /var/lib. On Windows the same answers come from the registry and kernel32:

  where it keeps things   %LOCALAPPDATA%\\Spark Swapper\\{config,state,runtime}
  what the box is         the CPU's name; the display adapters and their dedicated memory
  how much memory         GlobalMemoryStatusEx, plus the GPU's dedicated memory (VGM), which a
                          Strix Halo carves out of the same 128 GB before Windows sees it
  the model servers       llama-server.exe started detached (its own process group, no
                          window), so it keeps serving while this app restarts or updates

Standard library only (winreg, ctypes). Everything here also imports on Linux, where the
Windows-only parts return nothing, so the tests can run anywhere.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

# The operating system: how to read the registry, query memory and start or end processes. On Windows, never
# os.kill(pid, 0) to probe a process: it ends it (TerminateProcess with exit code 0).
ON_WINDOWS = os.name == "nt"
# The edition: the Windows edition's behaviour (llama.cpp as processes, no nginx/OpenClaw, the page on this PC).
# SWAPPER_EDITION=windows shows it elsewhere (demos, tests); SWAPPER_EDITION=linux turns it off on Windows (the Linux
# test suite on a Windows checkout).
IS_WINDOWS = {"windows": True, "linux": False}.get(os.environ.get("SWAPPER_EDITION", "").lower(), ON_WINDOWS)

# The display adapters' device-class key: one numbered subkey per adapter.
DISPLAY_CLASS = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
CPU_KEY = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
# Strix Halo's Radeon 8060S / 8050S: PCI vendor 1002, device 1586.
STRIX_PCI = re.compile(r"VEN_1002&DEV_1586", re.I)
AMD_VENDOR = re.compile(r"VEN_1002", re.I)
GIB = 2 ** 30

# CreateProcess flags: no console window, a process group of its own (so it isn't handed this app's
# Ctrl+C), and out of any job object this app runs in (so closing the app doesn't end it).
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
DETACHED_FLAGS = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP


def app_home() -> Path:
    """Where the Windows edition keeps its configuration, state, llama.cpp builds and models:
    %LOCALAPPDATA%\\Spark Swapper (SWAPPER_HOME moves it, e.g. to a bigger drive)."""
    if os.environ.get("SWAPPER_HOME"):
        return Path(os.environ["SWAPPER_HOME"])
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Spark Swapper"


def replace_file(src: Path, dest: Path, tries: int = 40, wait: float = 0.05) -> None:
    """src.replace(dest), the last step of writing a file whole. On Windows a file that's open can't be replaced
    (WinError 5) and one being written can't be moved (WinError 32): the page's status read of state.json, a virus
    scan of the file just written. So there it's tried again for up to two seconds; elsewhere it's tried once."""
    for n in range(tries):
        try:
            Path(src).replace(dest)
            return
        except PermissionError:
            if not ON_WINDOWS or n == tries - 1:
                raise
            time.sleep(wait)


# ─────────────────────────────── the registry ───────────────────────────────

def _winreg():
    if not ON_WINDOWS:
        return None
    import winreg  # noqa: PLC0415 — Windows only
    return winreg


def _value(key, name):
    winreg = _winreg()
    try:
        v, _ = winreg.QueryValueEx(key, name)
        return v
    except OSError:
        return None


def cpu_name() -> str:
    winreg = _winreg()
    if not winreg:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, CPU_KEY) as k:
            return str(_value(k, "ProcessorNameString") or "").strip()
    except OSError:
        return ""


def _as_int(v) -> int:
    if isinstance(v, int):
        return v
    if isinstance(v, (bytes, bytearray)):
        return int.from_bytes(bytes(v[:8]), "little")
    return 0


def display_adapters() -> list[dict]:
    """The display adapters Windows has drivers for: name, PCI id, driver version and dedicated memory."""
    winreg = _winreg()
    if not winreg:
        return []
    out = []
    try:
        cls = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, DISPLAY_CLASS)
    except OSError:
        return []
    with cls:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(cls, i)
            except OSError:
                break
            i += 1
            if not sub.isdigit():
                continue
            try:
                k = winreg.OpenKey(cls, sub)
            except OSError:
                continue
            with k:
                name = _value(k, "DriverDesc")
                if not name:
                    continue
                # qwMemorySize (a QWORD) is right past 4 GiB; MemorySize is the older 32-bit field
                mem = _as_int(_value(k, "HardwareInformation.qwMemorySize")) or \
                    _as_int(_value(k, "HardwareInformation.MemorySize"))
                out.append({"name": str(name).strip(), "pci": str(_value(k, "MatchingDeviceId") or ""),
                            "driver": str(_value(k, "DriverVersion") or ""),
                            "provider": str(_value(k, "ProviderName") or ""),
                            "dedicated_bytes": mem})
    return out


def amd_adapter(adapters: list[dict] | None = None) -> dict | None:
    """The AMD GPU: the Strix Halo's Radeon 8060S when there is one, else any AMD adapter."""
    adapters = display_adapters() if adapters is None else adapters
    amd = [a for a in adapters if AMD_VENDOR.search(a["pci"]) or "radeon" in a["name"].lower()
           or a["provider"].lower().startswith("advanced micro devices")]
    strix = [a for a in amd if STRIX_PCI.search(a["pci"]) or re.search(r"\b80[56]0S\b", a["name"])]
    return (strix or amd or [None])[0]


def is_strix_halo(cpu: str | None = None, adapters: list[dict] | None = None) -> tuple[bool, str]:
    cpu = cpu_name() if cpu is None else cpu
    if re.search(r"ryzen\s+ai\s+max", cpu, re.I):
        return True, cpu
    gpu = amd_adapter(adapters)
    if gpu and (STRIX_PCI.search(gpu["pci"]) or re.search(r"\b80[56]0S\b", gpu["name"])):
        return True, gpu["name"]
    return False, cpu or (gpu or {}).get("name") or "unknown hardware"


# ─────────────────────────────── memory ───────────────────────────────

def memory_status() -> dict | None:
    """Physical memory Windows manages (total and available, bytes). On a Strix Halo that excludes the GPU's
    dedicated share (Variable Graphics Memory), which the firmware sets aside before Windows starts."""
    if not ON_WINDOWS:
        return None
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        return None
    return {"total": st.ullTotalPhys, "available": st.ullAvailPhys}


def gpu_memory(adapter: dict | None = None, mem: dict | None = None) -> dict | None:
    """How much memory llama.cpp's Vulkan backend can give a model on this PC: the GPU's dedicated memory (on a
    Strix Halo, the Variable Graphics Memory set in AMD Software or the firmware) plus the shared GPU memory
    Windows lends it, which is half of the memory Windows manages."""
    adapter = amd_adapter() if adapter is None else adapter
    mem = memory_status() if mem is None else mem
    if not adapter or not mem:
        return None
    vram = adapter["dedicated_bytes"]
    shared = mem["total"] / 2
    return {"adapter": adapter["name"], "driver": adapter["driver"],
            "vram_gib": round(vram / GIB, 1), "shared_gib": round(shared / GIB, 1),
            "total_gib": round((vram + shared) / GIB, 1)}


def meminfo() -> dict:
    """Engine.meminfo() on Windows, in GiB: what a model can be loaded into. Windows' own memory plus the GPU's
    dedicated memory, so a 128 GB Strix Halo reads 128 GB whatever its graphics memory split."""
    mem = memory_status()
    if not mem:
        return {"total": 0.0, "available": 0.0, "free": 0.0}
    gpu = amd_adapter()
    vram = gpu["dedicated_bytes"] if gpu else 0
    avail = (mem["available"] + vram) / GIB
    return {"total": round((mem["total"] + vram) / GIB, 1), "available": round(avail, 1), "free": round(avail, 1)}


def vulkan_state() -> dict:
    """Whether llama.cpp's Vulkan build can run: Windows' Vulkan loader (installed with the AMD driver) and an
    AMD GPU with a driver."""
    gpu = amd_adapter()
    loader = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "vulkan-1.dll"
    if not gpu:
        return {"present": False, "detail": "No AMD GPU driver found. Install AMD Software: Adrenalin Edition."}
    if not loader.is_file():
        return {"present": False, "detail": f"{gpu['name']} has no Vulkan loader (vulkan-1.dll). Reinstall "
                                            "AMD Software: Adrenalin Edition."}
    return {"present": True, "detail": f"{gpu['name']} · driver {gpu['driver'] or '?'}"}


# ─────────────────────────────── processes ───────────────────────────────

# The servers started here, while they run: a Popen that is dropped while its process runs complains, and on Linux the
# next poll() reaps one that ended
_DETACHED: list[subprocess.Popen] = []


def spawn_detached(argv: list[str], log_path: Path, cwd: str | None = None, env: dict | None = None) -> int:
    """Start a server that outlives this app: on Windows with no window, in its own process group and out of this
    app's job object when Windows allows it; elsewhere in a new session. Its output goes to `log_path`."""
    _DETACHED[:] = [q for q in _DETACHED if q.poll() is None]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "wb") as log:
        kw = dict(stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=cwd, env=env, close_fds=True)
        if ON_WINDOWS:
            try:
                p = subprocess.Popen(argv, creationflags=DETACHED_FLAGS | CREATE_BREAKAWAY_FROM_JOB, **kw)
            except OSError:
                # the job this app runs in doesn't allow breaking away
                p = subprocess.Popen(argv, creationflags=DETACHED_FLAGS, **kw)
        else:
            p = subprocess.Popen(argv, start_new_session=True, **kw)
    _DETACHED.append(p)
    return p.pid


_K32 = None


def _kernel32():
    """kernel32 with the argument types of the calls made here: handles are pointer-sized, which ctypes' default
    (a C int) would cut short. A library object of its own, so other code's ctypes calls are untouched."""
    global _K32
    if _K32 is None:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.OpenProcess.restype = wintypes.HANDLE
        k.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k.GetExitCodeProcess.restype = wintypes.BOOL
        k.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                 ctypes.POINTER(wintypes.DWORD))
        k.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
        k.TerminateProcess.restype = wintypes.BOOL
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        k.CloseHandle.restype = wintypes.BOOL
        _K32 = k
    return _K32


def process_image(pid: int) -> str | None:
    """The executable a live process runs, or None when there's no such process (or it has exited)."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if ON_WINDOWS:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415
        k32 = _kernel32()
        h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:   # STILL_ACTIVE
                return None
            buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buf))
            if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return ""
            return buf.value
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return ""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        if stat.rsplit(")", 1)[1].split()[0] == "Z":    # a zombie has exited
            return None
    except (OSError, IndexError):
        pass
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return ""


def terminate(pid: int) -> bool:
    """End a process (TerminateProcess on Windows, SIGTERM elsewhere). True if it was asked to."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if ON_WINDOWS:
        k32 = _kernel32()
        h = k32.OpenProcess(0x0001, False, pid)   # PROCESS_TERMINATE
        if not h:
            return False
        try:
            return bool(k32.TerminateProcess(h, 1))
        finally:
            k32.CloseHandle(h)
    import signal  # noqa: PLC0415
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


def same_exe(a: str | None, b: str | None) -> bool:
    """Whether two executable paths name the same program (case-insensitively on Windows)."""
    if not a or not b:
        return False
    if ON_WINDOWS:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
    return os.path.realpath(a) == os.path.realpath(b)


def message_box(text: str, title: str = "Spark Swapper", error: bool = True) -> None:
    """Show `text` in a Windows message box: the Windows edition runs without a console (pythonw), so a problem that
    stops it from starting would otherwise go unseen. Does nothing elsewhere."""
    if not ON_WINDOWS:
        return
    try:
        import ctypes  # noqa: PLC0415
        # MB_ICONERROR or MB_ICONINFORMATION, MB_SETFOREGROUND, MB_TOPMOST
        ctypes.windll.user32.MessageBoxW(None, str(text), str(title),
                                         (0x10 if error else 0x40) | 0x10000 | 0x40000)
    except Exception:  # noqa: BLE001 — a desktop-less session (a service, CI) has nowhere to show it
        pass
