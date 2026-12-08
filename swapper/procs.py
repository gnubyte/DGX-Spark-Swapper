"""llama-server as a plain background process, where there's no systemd: the Windows edition.

On Linux a llama.cpp card runs as a transient systemd unit (swapper-llama-<key>): systemd
keeps it running while the web service restarts or updates, and journald keeps its log.
Here the same "unit" is a process started detached (winplat.spawn_detached) whose pid,
executable and log file are written to processes.json in the state dir, so a restarted
Spark Swapper finds the model that is still serving and can stop it. A pid only counts
while the process it names still runs that executable: Windows reuses pids.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import winplat


class ProcessRunner:
    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self._lock = threading.Lock()

    @property
    def _file(self) -> Path:
        return self.state_dir / "processes.json"

    def _load(self) -> dict:
        try:
            d = json.loads(self._file.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, d: dict):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_name(self._file.name + ".tmp")
        tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
        winplat.replace_file(tmp, self._file)

    def log_path(self, unit: str) -> Path:
        return self.state_dir / "logs" / f"{unit}.log"

    def _alive(self, rec: dict) -> bool:
        image = winplat.process_image(rec.get("pid"))
        if image is None:
            return False
        # "" means it runs but its image couldn't be read (another user's process): don't trust the pid
        return winplat.same_exe(image, rec.get("exe"))

    def active(self) -> set[str]:
        """The units whose process is still running."""
        with self._lock:
            d = self._load()
            live = {u for u, rec in d.items() if isinstance(rec, dict) and self._alive(rec)}
            if set(d) - live:
                self._save({u: d[u] for u in live})
            return live

    def pid(self, unit: str) -> int | None:
        rec = self._load().get(unit)
        return rec["pid"] if isinstance(rec, dict) and self._alive(rec) else None

    def start(self, unit: str, argv: list[str], cwd: str | None = None, env: dict | None = None) -> int:
        """Start `argv` as `unit` (stopping the unit first if it runs). Returns the pid."""
        self.stop(unit)
        log = self.log_path(unit)
        pid = winplat.spawn_detached(argv, log, cwd=cwd, env=env)
        with self._lock:
            d = self._load()
            d[unit] = {"pid": pid, "exe": str(Path(argv[0]).resolve()), "started": time.time(), "log": str(log)}
            self._save(d)
        return pid

    def stop(self, unit: str, timeout: float = 30) -> bool:
        """End `unit`'s process and wait for it to go. True if nothing of it runs any more."""
        with self._lock:
            rec = self._load().get(unit)
        if isinstance(rec, dict) and self._alive(rec):
            winplat.terminate(rec["pid"])
            deadline = time.time() + timeout
            while self._alive(rec) and time.time() < deadline:
                time.sleep(0.25)
            if self._alive(rec):
                return False
        with self._lock:
            d = self._load()
            if unit in d:
                del d[unit]
                self._save(d)
        return True

    def log_lines(self, unit: str, since: float | None = None) -> list[str]:
        """The unit's log (its latest start's), as journalctl -u would give it."""
        rec = self._load().get(unit) or {}
        p = Path(rec.get("log") or self.log_path(unit))
        try:
            if since is not None and p.stat().st_mtime < since:
                return []
            return p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
