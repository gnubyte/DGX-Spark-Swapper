"""The last-resort low-memory guard: kill the serving model before the box runs out of memory and goes down with it.

On a DGX Spark CUDA allocations come out of the same 128 GB as everything else and can't be swapped, so when a model
server takes the last of it the kernel can't save the box: it hangs or goes down hard, and the minutes before are
lost. The recipes carry their own guards (the GLM recipe's memguard stops its engine gracefully below 2.5 GiB, sampled
every 2 s), but a burst can outrun a guard that samples every 2 s and takes 25-60 s to stop. This one is the backstop:

- a daemon thread reads /proc/meminfo, /proc/zoneinfo (the parked per-CPU pages engine.parked_bytes counts as
  available, as GB10 engines do) and /proc/pressure/memory every INTERVAL_S, and never forks while it watches.
- what serves comes from the Memory tab's sampler (memwatch.MemWatch.serving); the serving container's id, whether it
  runs and its cgroup are looked up every TARGET_EVERY_S (docker inspect, then memwatch's cgroup helpers), not per
  tick: only a running container with a cgroup is a target, so an exited one (a CONTEXT=auto first try, the one this
  guard killed) is never armed on, and a new container under the same name is picked up.
- when a model serves and available memory stays under `gib` for LOW_SAMPLES samples, or PSI memory "full" avg10
  stays at `psi_full` % or more for PSI_HOLD_S, it SIGKILLs the whole container at once (cgroup.kill; `docker kill -s
  KILL` where there's none), stops docker reviving it, fsyncs the memory ring, writes crashes/guard-<time>.json and
  tells the engine (activity line, state.json "guard_stop", the status).

Site config: "low_memory_guard": {"enabled": true, "gib": 1.5, "psi_full": 40}. The default floor is deliberately
under the recipes' own (2-3.5 GiB): they get the first chance to stop cleanly. Not started in the demo or on Windows.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import crashlog
import engine as engine_mod
import memwatch

INTERVAL_S = 0.5
GUARD_GIB = 1.5
PSI_FULL = 40.0
PSI_HOLD_S = 3.0
LOW_SAMPLES = 2
TARGET_EVERY_S = 5.0          # what serves is asked this often; a docker inspect only when it changed
TAIL_S = 120                  # the ring points a guard record keeps
GIB = 2 ** 30


def settings(cfg: dict) -> dict:
    """The site config's "low_memory_guard", with defaults and sane bounds: {"enabled", "gib", "psi_full"}."""
    raw = (cfg or {}).get("low_memory_guard")
    if isinstance(raw, bool):
        raw = {"enabled": raw}
    raw = raw if isinstance(raw, dict) else {}

    def num(name, default, lo, hi):
        try:
            v = float(raw.get(name, default))
        except (TypeError, ValueError):
            return default
        return min(hi, max(lo, v))
    return {"enabled": raw.get("enabled", True) is not False, "gib": num("gib", GUARD_GIB, 0.25, 16.0),
            "psi_full": num("psi_full", PSI_FULL, 5.0, 100.0)}


class LowMemGuard:
    """One per engine (Engine.lowmem); the app starts it beside memwatch."""

    def __init__(self, engine, root="/", runner=None, interval: float = INTERVAL_S, serving_fn=None):
        self.engine = engine
        self.root = Path(root)
        self.runner = runner
        self.interval = interval
        self._serving_fn = serving_fn
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._target: dict | None = None
        self._target_at = -1e18
        self._low = 0
        self._psi_since: float | None = None
        self._fired_for: str | None = None        # the container id (or unit) already killed: never twice
        self._fired_gone = False                  # it was seen gone since (a later run of the same id is watched)
        self.last: dict | None = None             # the last firing's record
        self.reading: dict = {}                   # the last sample: {"t", "available", "total", "psi_full"}

    # ── the thread ──
    def start(self) -> "LowMemGuard":
        if engine_mod.DEMO or engine_mod.winplat.IS_WINDOWS or not (self.root / "proc/meminfo").is_file():
            return self
        if not settings(self.engine.cfg)["enabled"]:
            return self
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="lowmem-guard", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — the guard never dies of one bad reading
                pass
            self._stop.wait(self.interval)

    # ── one sample ──
    def read(self) -> tuple[float | None, float | None, float | None]:
        """(available GiB counting the parked pages, total GiB, PSI full avg10): plain reads, no command."""
        try:
            mi = memwatch.read_meminfo((self.root / "proc/meminfo").read_text())
        except OSError:
            return None, None, None
        try:
            zi = (self.root / "proc/zoneinfo").read_text(errors="replace")
        except OSError:
            zi = ""
        total = mi.get("MemTotal", 0)
        if not total or "MemAvailable" not in mi:
            return None, None, None
        avail = min(total, mi["MemAvailable"] + (engine_mod.parked_bytes(zi) if zi else 0))
        full = (crashlog.psi(self.root).get("full") or {}).get("avg10")
        return avail / GIB, total / GIB, full

    def tick(self, now: float | None = None) -> dict | None:
        """One look: the firing's record when it killed the model, else None."""
        now = time.time() if now is None else now
        avail, total, full = self.read()
        self.reading = {"t": round(now, 1), "available": None if avail is None else round(avail, 2),
                        "total": None if total is None else round(total, 2), "psi_full": full}
        target = self.target(now)
        if self._fired_for is not None:
            # the killed container stays fired-for until another takes its place: an empty tick (its scope went, a
            # stale serving list still names it) doesn't re-arm it. Only once it was seen gone does a running one
            # with the same id (docker start keeps it) count as a new run.
            if target is None:
                self._fired_gone = True
            elif target.get("ident") != self._fired_for or (self._fired_gone and target.get("fresh")):
                self._fired_for, self._fired_gone = None, False
        if target is not None:
            target.pop("fresh", None)
        if target is None or avail is None or target.get("ident") == self._fired_for:
            self._low, self._psi_since = 0, None
            return None
        conf = settings(self.engine.cfg)
        if not conf["enabled"]:
            return None
        self._low = self._low + 1 if avail < conf["gib"] else 0
        if full is not None and full >= conf["psi_full"]:
            self._psi_since = now if self._psi_since is None else self._psi_since
        else:
            self._psi_since = None
        why = None
        if self._low >= LOW_SAMPLES:
            why = f"{avail:.1f} GiB available (the guard's floor is {conf['gib']:g} GiB)"
        elif self._psi_since is not None and now - self._psi_since >= PSI_HOLD_S:
            why = f"memory pressure (PSI full) at {full:.0f}% for {now - self._psi_since:.0f} s"
        if why is None:
            return None
        return self.fire(target, now, avail, total, full, why)

    # ── what serves ──
    def _serving_key(self) -> str | None:
        try:
            sv = self._serving_fn() if self._serving_fn else self.engine.memwatch.serving()
        except Exception:  # noqa: BLE001
            return None
        return (sv or {}).get("key") if isinstance(sv, dict) else sv

    def target(self, now: float) -> dict | None:
        """The serving model's running container (or llama.cpp unit) and its cgroup. Between refreshes the cached one,
        dropped as soon as its cgroup goes; every TARGET_EVERY_S what serves is asked again and its container looked
        up again (a cached one without a cgroup, or whose name now belongs to another container or to none that
        runs, is replaced). A target looked up anew carries "fresh" for the tick that reads it."""
        t = self._target
        if t is not None and t.get("cgroup") is not None and not Path(t["cgroup"]).is_dir():
            t = self._target = None                 # the container is gone (or a new one took its place)
        if now - self._target_at < TARGET_EVERY_S:
            return t
        self._target_at = now
        key = self._serving_key()
        if not key:
            self._target = None
            return None
        new = self.resolve(key)
        if new is not None and t is not None and t["key"] == key and t.get("ident") == new.get("ident") \
                and t.get("cgroup") is not None:
            return t                                # still the same running container
        if new is not None:
            new["fresh"] = True
        self._target = new
        return new

    def resolve(self, key: str) -> dict | None:
        """{"key", "title", "kind", "container" or "unit", "id", "cgroup", "ident"} of a model, or None when it has
        nothing to kill (a llama.cpp process on Windows, a container that isn't there, has exited or has no cgroup
        scope: docker inspect says whether it runs)."""
        m = (self.engine.models or {}).get(key)
        if not m:
            return None
        out = {"key": key, "title": m.get("title") or key, "kind": m.get("kind")}
        if m.get("container"):
            rc, said = crashlog._run(crashlog._runner(self.runner),
                                     ["docker", "inspect", "-f", "{{.Id}} {{.State.Running}}", m["container"]],
                                     timeout=10)
            bits = said.split()
            if rc != 0 or len(bits) != 2 or not memwatch._ID.fullmatch(bits[0]) or bits[1] != "true":
                return None
            cid = bits[0]
            cg = memwatch._cgroup_dir(cid)
            if not cg:
                return None                         # no scope (yet, or any more): nothing that runs to kill
            out.update(container=m["container"], id=cid, cgroup=str(cg), ident=cid)
            return out
        if m.get("kind") == "llamacpp" and m.get("unit") and getattr(self.engine, "llama_runner", "") != "process":
            cg = memwatch.CGROUP_ROOT / "system.slice" / f"{m['unit']}.service"
            out.update(unit=m["unit"], cgroup=str(cg) if cg.is_dir() else None, ident=m["unit"])
            return out
        return None

    # ── the kill ──
    def kill(self, target: dict) -> str:
        """SIGKILL every process of the target at once; how ("cgroup.kill", "docker kill", "systemctl kill")."""
        run = crashlog._runner(self.runner)
        method = None
        cg = target.get("cgroup")
        if cg:
            try:
                # cgroup v2, kernel 5.14+: every process of the group at once. Opened without O_CREAT: where the
                # kernel has no cgroup.kill, nothing is written and docker kill does it
                fd = os.open(str(Path(cg) / "cgroup.kill"), os.O_WRONLY)
                try:
                    os.write(fd, b"1")
                finally:
                    os.close(fd)
                method = "cgroup.kill"
            except OSError:
                method = None
        if target.get("container"):
            name = target["container"]
            if method is None:
                crashlog._run(run, ["docker", "kill", "-s", "KILL", name], timeout=10)
                method = "docker kill"
            # a container killed this way counts as one that died: its restart policy would start it again
            crashlog._run(run, ["docker", "update", "--restart", "no", name], timeout=10)
            rc, up = crashlog._run(run, ["docker", "inspect", "-f", "{{.State.Running}}", name], timeout=10)
            if rc == 0 and up.strip() == "true":
                crashlog._run(run, ["docker", "kill", "-s", "KILL", name], timeout=10)
        elif target.get("unit") and method is None:
            crashlog._run(run, ["systemctl", "kill", "-s", "KILL", target["unit"]], timeout=10)
            method = "systemctl kill"
        return method or "none"

    def fire(self, target: dict, now: float, avail: float, total: float | None, full: float | None, why: str) -> dict:
        self._fired_for, self._fired_gone = target.get("ident"), False
        self._low, self._psi_since = 0, None
        method = self.kill(target)
        psi_txt = f", PSI full {full:.0f}%" if full is not None else ""
        rec = {"t": round(now, 1), "key": target["key"], "title": target["title"],
               "container": target.get("container"), "unit": target.get("unit"), "method": method,
               "available_gib": round(avail, 2), "psi_full": full, "reason": why,
               "text": f"Spark Swapper stopped {target['title']}: {avail:.1f} GiB available{psi_txt}"}
        crash = getattr(self.engine, "crashlog", None)
        if crash is not None:
            try:
                rec["boot_id"] = crash.boots.current
                # an urgent point (available < 12 GiB): append() fsyncs it, and the ring before it
                crash.ring.append({"t": round(now, 1), "available": round(avail, 2),
                                   "total": round(total, 2) if total else None,
                                   "psi": {"full10": full}, "guard": rec["text"], "serving": target["key"]})
                tail = crash.ring.read(since=now - TAIL_S)
                stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
                crashlog._atomic_json(crash.boots.crash_dir / f"guard-{stamp}.json", {**rec, "ring_tail": tail})
            except Exception:  # noqa: BLE001 — the kill is done; the record is the extra
                pass
        self.last = rec
        try:
            self.engine.note_guard_stop(rec)
        except Exception:  # noqa: BLE001
            pass
        return rec
