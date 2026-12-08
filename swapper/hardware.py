"""What this box is: an NVIDIA DGX Spark (GB10) or an AMD Strix Halo (Ryzen AI Max+ 395).

The platform decides which models the catalog offers and which provisioning
steps make sense (Docker with NVIDIA passthrough on a Spark; Vulkan drivers,
llama.cpp and the GPU memory limit on a Strix Halo). Detection never raises;
`SWAPPER_PLATFORM` or the site config's "platform" can force an answer.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import winplat

NVIDIA_GB10 = "nvidia-gb10"
AMD_STRIX_HALO = "amd-strix-halo"

LABELS = {
    NVIDIA_GB10: "DGX Spark (NVIDIA GB10)",
    AMD_STRIX_HALO: "Strix Halo (AMD Ryzen AI Max+ 395)",
}

SHORT = {NVIDIA_GB10: "DGX Spark", AMD_STRIX_HALO: "Strix Halo"}

# Memory bandwidth in GB/s (GB = 10^9 bytes). It bounds how fast a model decodes, because each token reads the weights
# it uses, and its KV cache, once. "spec_gbs" is the bus's peak; "effective_gbs" is what a dense decode reaches on
# Linux in practice (measured: GB10 215–231, Strix Halo 200–217).
BANDWIDTH = {
    NVIDIA_GB10: {"spec_gbs": 273, "effective_gbs": 220, "bus": "LPDDR5x · 256-bit · 8533 MT/s"},
    AMD_STRIX_HALO: {"spec_gbs": 256, "effective_gbs": 210, "bus": "LPDDR5X · 256-bit · 8000 MT/s"},
}
# The Windows edition: the same Strix Halo decodes a little slower under Windows than under Linux
WINDOWS_EFFECTIVE_GBS = 195
WINDOWS_NOTE = "Windows decodes about 7–9% slower than Linux on the same box (HWBusters, Oct 2026)"

# Strix Halo's integrated GPU: gfx1151 (KFD reports 110501), PCI device 0x1586.
_STRIX_GFX = "110501"
_STRIX_PCI = {"0x1586"}


def label(platform: str) -> str:
    return LABELS.get(platform, platform or "unknown")


def short(platform: str) -> str:
    return SHORT.get(platform, platform or "this box")


def _read(path: str | Path) -> str:
    try:
        return Path(path).read_text(errors="replace").replace("\x00", "").strip()
    except OSError:
        return ""


def cpu_model() -> str:
    for line in _read("/proc/cpuinfo").splitlines():
        if line.lower().startswith("model name"):
            return line.split(":", 1)[1].strip()
    return ""


def _strix_gpu() -> bool:
    for props in Path("/sys/class/kfd/kfd/topology/nodes").glob("*/properties"):
        if re.search(rf"^gfx_target_version\s+{_STRIX_GFX}\s*$", _read(props), re.M):
            return True
    for dev in Path("/sys/class/drm").glob("card[0-9]*/device"):
        if _read(dev / "vendor") == "0x1002" and _read(dev / "device") in _STRIX_PCI:
            return True
    return False


def detect(sh, forced: str | None = None) -> tuple[str, str]:
    """Return (platform, how we know). `sh` is engine.sh (rc, output)."""
    forced = (os.environ.get("SWAPPER_PLATFORM") or forced or "").strip()
    if forced and forced != "auto":
        return forced, "set in the configuration"
    if winplat.IS_WINDOWS:
        # The Windows edition runs llama.cpp on Vulkan: the Strix Halo catalog, whatever the PC (the CPU and GPU
        # names come from the registry, so elsewhere — a test of the edition — they read as unknown)
        strix, what = winplat.is_strix_halo()
        return AMD_STRIX_HALO, what if strix else f"{what} — not a Strix Halo; its models are shown anyway"
    rc, out = sh(["nvidia-smi", "-L"], timeout=10)
    if rc == 0 and "GPU" in out:
        first = out.splitlines()[0].strip()
        return NVIDIA_GB10, first
    model = _read("/proc/device-tree/model") or _read("/sys/firmware/devicetree/base/model")
    if "DGX Spark" in model or "GB10" in model:
        return NVIDIA_GB10, model
    cpu = cpu_model()
    if re.search(r"ryzen\s+ai\s+max", cpu, re.I):
        return AMD_STRIX_HALO, cpu
    if _strix_gpu():
        return AMD_STRIX_HALO, "AMD Radeon 8060S (gfx1151)"
    # The Swapper started life on the Spark; a Spark in a container without
    # nvidia-smi lands here too.
    return NVIDIA_GB10, "no GPU detected — assuming a DGX Spark"


def names(platform: str, cpu: str | None = None, adapters: list[dict] | None = None) -> tuple[str, str]:
    """(label, short name): what the page, the log and connection codes call this box. Its platform's names, except
    on the Windows edition: that offers the Strix Halo's models whatever the PC (the platform stays amd-strix-halo,
    which picks the catalog), so a PC that isn't a Strix Halo is called by its AMD GPU ("AMD Radeon RX 6800 XT"), or
    "Windows PC" when it has none. `cpu` and `adapters` stand in for the registry's answers (tests)."""
    if not (winplat.IS_WINDOWS and platform == AMD_STRIX_HALO):
        return label(platform), short(platform)
    try:
        adapters = winplat.display_adapters() if adapters is None else adapters
        if winplat.is_strix_halo(cpu, adapters)[0]:
            return label(platform), short(platform)
        gpu = winplat.amd_adapter(adapters)
    except (OSError, KeyError, TypeError, AttributeError):   # like detect(): never stop the start over a name
        return label(platform), short(platform)
    name = gpu["name"] if gpu and gpu.get("name") else "Windows PC"
    return name, name


def bandwidth(platform: str, override=None) -> dict | None:
    """The memory bandwidth figures for `platform` (BANDWIDTH; the Windows edition's effective figure is its own), or
    None for a platform without any. `override` is the site config's "bandwidth_gbs": the peak known for this box,
    which replaces the spec's (the effective figure scales with it)."""
    base = BANDWIDTH.get(platform)
    if not base:
        return None
    out = {**base, "source": "spec"}
    if winplat.IS_WINDOWS and platform == AMD_STRIX_HALO:
        out.update(effective_gbs=WINDOWS_EFFECTIVE_GBS, note=WINDOWS_NOTE)
    if isinstance(override, (int, float)) and not isinstance(override, bool) and 0 < override < 100_000:
        out.update(spec_gbs=override, effective_gbs=round(out["effective_gbs"] * override / base["spec_gbs"], 1),
                   source="site config")
    return out


def amd_gpu_memory() -> dict | None:
    """How much memory the AMD GPU may use: the carved-out VRAM plus GTT (system
    memory the GPU can map). On a Strix Halo GTT is the part that matters; the
    kernel's ttm.pages_limit caps it. On Windows: the dedicated memory (Variable
    Graphics Memory) plus the shared GPU memory Windows lends it."""
    if winplat.ON_WINDOWS:
        return winplat.gpu_memory()
    for card in sorted(Path("/sys/class/drm").glob("card[0-9]*")):
        dev = card / "device"
        if _read(dev / "vendor") != "0x1002":
            continue
        try:
            vram = int(_read(dev / "mem_info_vram_total") or 0)
            gtt = int(_read(dev / "mem_info_gtt_total") or 0)
        except ValueError:
            continue
        if not (vram or gtt):
            continue
        out = {"card": card.name, "vram_gib": round(vram / 2**30, 1), "gtt_gib": round(gtt / 2**30, 1),
               "total_gib": round((vram + gtt) / 2**30, 1)}
        # how much of it is in use now (the memory view), when the driver says
        used = [_read(dev / "mem_info_vram_used"), _read(dev / "mem_info_gtt_used")]
        if all(u.isdigit() for u in used):
            out["used_gib"] = round(sum(int(u) for u in used) / 2**30, 1)
        return out
    return None


def kernel_cmdline() -> str:
    return _read("/proc/cmdline")


def ttm_pages_limit() -> int | None:
    m = re.search(r"\bttm\.pages_limit=(\d+)", kernel_cmdline())
    return int(m.group(1)) if m else None


def in_container() -> bool:
    return Path("/.dockerenv").exists() or os.environ.get("SWAPPER_IN_DOCKER") == "1"
