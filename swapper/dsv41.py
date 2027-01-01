"""Host prerequisites for MiaAI-Lab's single-Spark DeepSeek V4.1 Flash 1214 recipe.

The recipe needs more than a model checkout: a headless GB10 with kho=off, spark-attic's
2,044 MiB display carveout, and three unified-memory sysctls. This module contains only
read-only probes and text helpers so the installer and Engine can share exactly the same
readiness decision without importing one another.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

SYSCTL_FILE = "etc/sysctl.d/90-gb10-unified-memory.conf"
BOOT_UNIT = "etc/systemd/system/spark-swapper-dsv41-attic.service"
GRUB_FILE = "etc/default/grub"
SETTINGS = {
    "vm.watermark_boost_factor": "0",
    "vm.swappiness": "1",
    "vm.compaction_proactiveness": "0",
}


def sysctl_text() -> str:
    return (
        "# DeepSeek V4.1 Flash 1214 on one DGX Spark (installed by Spark Swapper).\n"
        "# Prevents watermark drops, swap thrashing and kcompactd0 prefill stalls.\n"
        "vm.watermark_boost_factor=0\n"
        "vm.swappiness=1\n"
        "vm.compaction_proactiveness=0\n"
    )


def settings(text: str) -> dict[str, str]:
    out = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        key, eq, value = line.partition("=")
        if eq:
            out[key.strip().lstrip("-").replace("/", ".")] = value.strip()
    return out


def grub_with_kho_off(text: str) -> str:
    """Add kho=off to GRUB_CMDLINE_LINUX_DEFAULT, preserving every other boot argument."""
    def fix(match: re.Match) -> str:
        args = [a for a in match.group(2).split() if not a.startswith("kho=")]
        args.append("kho=off")
        return f'{match.group(1)}"{" ".join(args)}"'

    pattern = re.compile(r'^(GRUB_CMDLINE_LINUX_DEFAULT=)"([^"]*)"', re.M)
    if pattern.search(text):
        return pattern.sub(fix, text, count=1)
    return text.rstrip("\n") + '\nGRUB_CMDLINE_LINUX_DEFAULT="kho=off"\n'


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def _systemctl(*args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=15)
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def apply_host_tuning(root: str | Path = "/") -> str:
    """Apply the recipe's sysctls and compact free memory using only trusted root code.

    This deliberately does not execute the user-owned checkout. It runs after the previous
    model has stopped, when dropping page cache and compacting cannot move pinned CUDA weights.
    """
    root = Path(root)
    sysctl = root / SYSCTL_FILE
    sysctl.parent.mkdir(parents=True, exist_ok=True)
    sysctl.write_text(sysctl_text())
    sysctl.chmod(0o644)
    for key, value in SETTINGS.items():
        (root / "proc/sys" / Path(*key.split("."))).write_text(value + "\n")
    before = next((line.strip() for line in _read(root / "proc/meminfo").splitlines()
                   if line.startswith("MemAvailable:")), "MemAvailable: unknown")
    subprocess.run(["sync"], check=False, timeout=60)
    (root / "proc/sys/vm/drop_caches").write_text("3\n")
    (root / "proc/sys/vm/compact_memory").write_text("1\n")
    after = next((line.strip() for line in _read(root / "proc/meminfo").splitlines()
                  if line.startswith("MemAvailable:")), "MemAvailable: unknown")
    return f"Applied GB10 sysctls 0 / 1 / 0, dropped caches and compacted memory ({before} → {after})."


def host_state(root: str | Path = "/", *, default_target: str | None = None,
               graphical_active: bool | None = None, attic_boot_pending: bool | None = None) -> dict:
    """Read the live host prerequisites. `root` and the systemd values are test seams.

    pending_reboot means Spark Swapper has staged the boot changes and attic installer, not
    that the model is ready. A default multi-user target alone is not enough: the current
    graphical target may still be active until that reboot.
    """
    root = Path(root)
    if default_target is None:
        _, default_target = _systemctl("get-default")
    if graphical_active is None:
        graphical_active = _systemctl("is-active", "--quiet", "graphical.target")[0] == 0

    cmdline = _read(root / "proc/cmdline")
    kho = bool(re.search(r"(?:^|\s)kho=off(?:\s|$)", cmdline))
    headless = default_target == "multi-user.target" and not graphical_active
    attic = (root / "run/spark-attic/attic.sock").is_socket() and (root / "etc/spark-attic/key").is_file()

    persistent = settings(_read(root / SYSCTL_FILE))
    live = {key: _read(root / "proc/sys" / Path(*key.split("."))) for key in SETTINGS}
    persistent_ok = all(persistent.get(key) == value for key, value in SETTINGS.items())
    live_ok = all(live.get(key) == value for key, value in SETTINGS.items())
    sysctl_ok = persistent_ok and live_ok

    grub = _read(root / GRUB_FILE)
    if attic_boot_pending is None:
        unit_exists = (root / BOOT_UNIT).is_file()
        # A real disabled unit remains on disk after a successful boot install. Only an
        # enabled unit is pending; test roots have no system manager, so the file is the seam.
        attic_boot_pending = unit_exists and (root != Path("/") or
                            _systemctl("is-enabled", "--quiet", "spark-swapper-dsv41-attic.service")[0] == 0)
    attic_staged = attic or attic_boot_pending
    staged = (attic_staged and "kho=off" in grub and
              default_target == "multi-user.target" and persistent_ok)
    pending = bool(staged and (not (headless and kho) or (attic_boot_pending and not attic)))
    present = bool(headless and kho and attic and sysctl_ok)
    missing = []
    if not headless:
        missing.append("headless multi-user.target (the desktop may still be running)")
    if not kho:
        missing.append("kho=off in the running kernel's command line")
    if not attic:
        missing.append("spark-attic's socket and key")
    if not sysctl_ok:
        missing.append("GB10 memory sysctls (0 / 1 / 0, persistent and live)")

    if present:
        detail = "headless, kho=off, spark-attic active, and GB10 memory tuning applied"
    elif pending:
        detail = "host setup is staged; reboot to disable the desktop, apply kho=off, and finish spark-attic"
    else:
        detail = "missing " + ", ".join(missing)
    return {
        "present": present,
        "pending_reboot": pending,
        "headless": headless,
        "kho_off": kho,
        "attic": attic,
        "sysctl": sysctl_ok,
        "staged": staged,
        "detail": detail,
    }
