"""The Memory tab: what holds the box's memory now, how that changed over the last hour, and why.

A sampler thread reads the box every INTERVAL_S seconds and keeps an hour of points (KEEP):

- the system map: the whole of MemTotal split by what holds it — processes' own pages (AnonPages), the page cache
  (Cached + Buffers less Shmem), shared memory (Shmem), kernel slabs and tables, free pages parked on the per-CPU
  lists (which MemFree and MemAvailable both leave out), free memory, and the rest. On the DGX Spark's unified
  memory the rest is mostly the GPU's: CUDA allocations are no process's pages, so a model's weights and KV cache
  show up there and nowhere else in /proc/meminfo.
- every running container's memory: what its cgroup is charged (memory.current, split into anon, file and shmem
  from memory.stat) and, every SLOW_EVERY samples, the GPU memory nvidia-smi gives its processes.
- events: an engine job (a switch, a window change) starting and ending, a container appearing or going, and a jump
  in available memory of JUMP_GIB or more between two samples.

GET /api/memory returns a snapshot (the map, the containers, the largest processes, the GPU's processes and the
tenants the memory bar counts, from Engine.memory_use), the points after `since` and the events. The demo (no box
to read) makes its points from what the demo's tenants hold. Nothing here ever raises into a caller: a reading that
fails is left out.
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
from collections import deque
from pathlib import Path

import engine as engine_mod

INTERVAL_S = 2.0
KEEP = 1800            # points: an hour at 2 s
SLOW_EVERY = 5         # GPU processes, container names and the largest processes: every 10 s
JUMP_GIB = 6.0         # a change in available memory this big between two samples is an event
MAX_EVENTS = 200
TOP_PROCESSES = 15
GIB = 2 ** 30
CGROUP_ROOT = Path("/sys/fs/cgroup")
_ID = re.compile(r"[0-9a-f]{64}")

# The system map's parts, in the order the page draws them (bottom of the stack first).
MAP_PARTS = [
    ("gpu", "GPU and driver allocations", "memory no process's pages account for: on a DGX Spark, what CUDA "
                                          "allocated (a model's weights, KV cache and activations)"),
    ("anon", "Processes", "programs' own memory (AnonPages): the Swapper, Python engines' host side, browsers"),
    ("shmem", "Shared memory", "tmpfs, /dev/shm and shared mappings (Shmem)"),
    ("kernel", "Kernel", "slabs, page tables and kernel stacks"),
    ("cache", "Page cache", "files read from the disk, kept while memory is free: given back on demand "
                            "(memory-mapped weights live here)"),
    ("parked", "Parked free pages", "free pages on the per-CPU lists after a large free; MemAvailable leaves them "
                                    "out, GB10 engines count them"),
    ("free", "Free", "unused memory (MemFree)"),
]


def read_meminfo(text: str | None = None) -> dict:
    """/proc/meminfo as {name: bytes}."""
    if text is None:
        try:
            text = Path("/proc/meminfo").read_text()
        except OSError:
            return {}
    out = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        bits = rest.split()
        if bits and bits[0].isdigit():
            out[name.strip()] = int(bits[0]) * (1024 if len(bits) > 1 and bits[1] == "kB" else 1)
    return out


def system_map(mi: dict, parked: int = 0, gpu_label: bool = True) -> dict:
    """The whole of MemTotal split by what holds it: {key: GiB} for MAP_PARTS, adding up to the total (the rest,
    "gpu", is never below 0; when the parts come to more, as counters taken a moment apart can, they're the total)."""
    total = mi.get("MemTotal", 0)
    if not total:
        return {}
    shmem = mi.get("Shmem", 0)
    parts = {
        "anon": mi.get("AnonPages", 0),
        "shmem": shmem,
        "kernel": (mi.get("Slab") or (mi.get("SReclaimable", 0) + mi.get("SUnreclaim", 0)))
        + mi.get("KernelStack", 0) + mi.get("PageTables", 0) + mi.get("SecPageTables", 0),
        "cache": max(0, mi.get("Cached", 0) + mi.get("Buffers", 0) - shmem),
        "parked": max(0, parked),
        "free": mi.get("MemFree", 0),
    }
    rest = total - sum(parts.values())
    parts["gpu"] = max(0, rest)
    over = sum(parts.values()) - total
    if over > 0:                       # scale the reclaimable parts back so the map is the total
        for k in ("cache", "parked", "free"):
            take = min(parts[k], over)
            parts[k] -= take
            over -= take
    return {k: round(parts[k] / GIB, 2) for k, _, _ in MAP_PARTS}


def _cgroup_dir(cid: str) -> Path | None:
    for p in (CGROUP_ROOT / "system.slice" / f"docker-{cid}.scope", CGROUP_ROOT / "docker" / cid,
              CGROUP_ROOT / "memory" / "docker" / cid):
        if p.is_dir():
            return p
    return None


def cgroup_memory(cid: str) -> dict | None:
    """A container's cgroup charge in bytes: {"current", "anon", "file", "shmem"} (v2; v1's usage only)."""
    d = _cgroup_dir(cid)
    if d is None:
        return None
    out = {}
    try:
        cur = d / "memory.current"
        if cur.exists():
            out["current"] = int(cur.read_text().strip())
            for line in (d / "memory.stat").read_text().splitlines():
                k, _, v = line.partition(" ")
                if k in ("anon", "file", "shmem") and v.strip().isdigit():
                    out[k] = int(v)
        else:
            out["current"] = int((d / "memory.usage_in_bytes").read_text().strip())
    except (OSError, ValueError):
        return out or None
    return out


def _pid_container(pid: int) -> str | None:
    try:
        hit = _ID.search(Path(f"/proc/{pid}/cgroup").read_text())
    except OSError:
        return None
    return hit.group(0) if hit else None


def top_processes(limit: int = TOP_PROCESSES) -> list[dict]:
    """The processes holding the most resident memory: [{"pid", "name", "gib", "anon_gib", "file_gib",
    "container_id"}], largest first."""
    out = []
    for d in Path("/proc").iterdir() if Path("/proc").is_dir() else []:
        if not d.name.isdigit():
            continue
        try:
            fields = {}
            for line in (d / "status").read_text(errors="replace").splitlines():
                k, _, v = line.partition(":")
                if k in ("Name", "VmRSS", "RssAnon", "RssFile", "RssShmem"):
                    fields[k] = v.strip()
        except (OSError, ValueError):
            continue
        rss = _kib(fields.get("VmRSS"))
        if not rss:
            continue
        out.append({"pid": int(d.name), "name": fields.get("Name", "?"), "gib": round(rss / GIB, 2),
                    "anon_gib": round(_kib(fields.get("RssAnon")) / GIB, 2),
                    "file_gib": round(_kib(fields.get("RssFile")) / GIB, 2), "bytes": rss})
    out.sort(key=lambda p: -p["bytes"])
    for p in out[:limit]:
        p["container_id"] = _pid_container(p["pid"])
        p.pop("bytes", None)
    return out[:limit]


def _kib(v: str | None) -> int:
    bits = (v or "").split()
    return int(bits[0]) * 1024 if bits and bits[0].isdigit() else 0


def gpu_processes() -> list[dict]:
    """nvidia-smi's compute processes: [{"pid", "name", "gib" (None where the GPU doesn't say, as GB10 may not)}]."""
    rc, out = engine_mod.sh(["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
                             "--format=csv,noheader,nounits"], timeout=10)
    if rc != 0:
        return []
    procs = []
    for line in out.splitlines():
        bits = [b.strip() for b in line.split(",")]
        if len(bits) < 3 or not bits[0].isdigit():
            continue
        used = float(bits[2]) / 1024 if re.fullmatch(r"\d+(\.\d+)?", bits[2]) else None
        procs.append({"pid": int(bits[0]), "name": bits[1].rsplit("/", 1)[-1], "gib": round(used, 2) if used else None,
                      "container_id": _pid_container(int(bits[0]))})
    return procs


class MemWatch:
    """The sampler behind the Memory tab (one per engine; started by the app, or by the first /api/memory)."""

    def __init__(self, engine, interval: float = INTERVAL_S, keep: int = KEEP):
        self.engine = engine
        self.interval = interval
        self.points: deque = deque(maxlen=keep)
        self.events: deque = deque(maxlen=MAX_EVENTS)
        self._lock = threading.Lock()
        self._sample_lock = threading.Lock()         # one sample at a time: the thread's, or a first read's
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._tick = 0
        self._names: dict[str, str] = {}            # container id -> name
        self._gpu: list[dict] = []
        self._procs: list[dict] = []
        self._containers: dict[str, dict] = {}       # name -> latest reading
        self._job: tuple[str, str] | None = None     # (job id, state) last seen
        self._last_avail: float | None = None
        self._serving: dict | None = None            # {"key", "title", "window"} of the chat model running

    # ── the thread ──
    def start(self) -> "MemWatch":
        with self._lock:
            if self._thread and self._thread.is_alive():
                return self
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="memwatch", daemon=True)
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
                self.sample()
            except Exception:  # noqa: BLE001 — the sampler never dies of one bad reading
                pass
            self._stop.wait(self.interval)

    # ── one sample ──
    def sample(self, now: float | None = None) -> dict:
        with self._sample_lock:
            return self._sample(now)

    def _first(self):
        """The first point, for a read that comes before the thread took one (or while it takes it)."""
        if not self.points:
            with self._sample_lock:
                if not self.points:
                    self._sample()

    def _sample(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        slow = self._tick % SLOW_EVERY == 0
        self._tick += 1
        if engine_mod.DEMO:
            point = self._demo_point(now)
        else:
            point = self._box_point(now, slow)
        if slow or self._serving is None:
            self._serving = self._serving_now()
        self._events_for(point, now)
        with self._lock:
            self.points.append(point)
        # the same point, with pressure, heat, fans and the GPU's clocks, goes to the ring on disk (crashlog.py), so
        # the minutes before a hard crash outlive it; the hour in memory stays as it was
        crash = getattr(self.engine, "crashlog", None)
        if crash is not None:
            crash.on_sample(point, self._serving)
        return point

    def serving(self) -> dict | None:
        """The chat model running (serving or loading) at the last slow sample: {"key", "title", "window"}, or None.
        The low-memory guard reads it, so it never forks to find out."""
        return self._serving

    def _serving_now(self) -> dict | None:
        """Which chat model runs: the status's answer when a poll left one (at most 30 s old), else the model whose
        container is among those docker listed for this sample (the status itself costs commands and an HTTP call)."""
        eng = self.engine
        key = None
        try:
            cache = getattr(eng, "_status_cache", None)
            if cache and time.time() - cache[0] < 30:
                key = cache[1].get("active") or cache[1].get("loading")
            elif engine_mod.DEMO:
                st = eng.status()
                key = st.get("active") or st.get("loading")
            else:
                running = set(self._names.values())
                key = next((k for k, m in list(eng.models.items()) if m.get("container") in running), None)
            m = eng.models.get(key) if key else None
        except Exception:  # noqa: BLE001
            return self._serving
        if not m:
            return None
        return {"key": key, "title": m.get("title") or key, "window": m.get("context")}

    def _box_point(self, now: float, slow: bool) -> dict:
        mi = read_meminfo()
        parked = engine_mod.parked_bytes() if mi else 0
        total = mi.get("MemTotal", 0)
        avail = min(total, mi.get("MemAvailable", 0) + parked) if total else 0
        if not mi:          # no /proc (the Windows edition): the totals only, no map
            m = engine_mod.meminfo()
            total, avail = float(m.get("total") or 0) * GIB, float(m.get("available") or 0) * GIB
        if slow:
            self._names = self._container_names()
            self._gpu = gpu_processes()
            self._procs = top_processes()
        gpu_by_cid: dict[str, float] = {}
        for p in self._gpu:
            if p.get("container_id") and p.get("gib"):
                gpu_by_cid[p["container_id"]] = gpu_by_cid.get(p["container_id"], 0) + p["gib"]
        containers = {}
        for cid, name in self._names.items():
            cg = cgroup_memory(cid) or {}
            reading = {"cgroup_gib": round(cg.get("current", 0) / GIB, 2), "anon_gib": round(cg.get("anon", 0) / GIB, 2),
                       "file_gib": round(cg.get("file", 0) / GIB, 2), "shmem_gib": round(cg.get("shmem", 0) / GIB, 2),
                       "gpu_gib": round(gpu_by_cid.get(cid, 0), 2) or None}
            # what it holds: its cgroup's own pages, plus the GPU memory its processes have where the GPU says
            reading["gib"] = round(reading["anon_gib"] + reading["shmem_gib"] + (reading["gpu_gib"] or 0)
                                   if "anon" in cg else reading["cgroup_gib"] + (reading["gpu_gib"] or 0), 2)
            containers[name] = reading
        self._containers = containers
        return {"t": round(now, 1), "total": round(total / GIB, 2), "available": round(avail / GIB, 2),
                "swap": round(max(0, mi.get("SwapTotal", 0) - mi.get("SwapFree", 0)) / GIB, 2),
                "map": system_map(mi, parked), "containers": {k: v["gib"] for k, v in containers.items()}}

    @staticmethod
    def _container_names() -> dict[str, str]:
        rc, out = engine_mod.sh(["docker", "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"], timeout=10)
        if rc != 0:
            return {}
        names = {}
        for line in out.splitlines():
            cid, _, name = line.partition("\t")
            if _ID.fullmatch(cid.strip()) and name.strip():
                names[cid.strip()] = name.strip()
        return names

    def _demo_point(self, now: float) -> dict:
        """The demo's box: what its tenants hold (Engine.demo_memory), as a box's map would show it — a model's
        memory mostly as GPU allocations, a little as its processes' own — with a slow wobble so the chart moves."""
        eng = self.engine
        try:
            parts = eng._tenant_parts(eng._demo_serving())
        except Exception:  # noqa: BLE001
            parts = []
        mem = eng.demo_memory(parts)
        total = float(mem["total"])
        wob = 0.6 * math.sin(now / 37.0) + 0.3 * math.sin(now / 11.0)
        held = sum(p["gib"] for p in parts)
        system = engine_mod.DEMO_SYSTEM_GIB
        cache = max(0.0, 9.0 + wob)
        anon = system * 0.55 + held * 0.04
        parts_map = {"gpu": round(held * 0.96, 2), "anon": round(anon, 2), "shmem": 0.4, "kernel": round(system * 0.3, 2),
                     "cache": round(cache, 2), "parked": round(max(0.0, 0.8 + wob), 2)}
        over = sum(parts_map.values()) - total
        for k in ("cache", "parked", "gpu"):          # a box's page cache gives way first, as the kernel's would
            if over > 0:
                take = min(parts_map[k], over)
                parts_map[k] = round(parts_map[k] - take, 2)
                over -= take
        parts_map["free"] = round(max(0.0, total - sum(parts_map.values())), 2)
        containers = {}
        for p in parts:
            name = {"chat": "chat-model", "voice": "swapper-voice", "image": "swapper-media-images",
                    "video": "swapper-media-videos", "music": "swapper-media-music"}.get(p["kind"], p["kind"])
            containers[name] = round(p["gib"] + 0.2 * wob, 2)
        self._containers = {k: {"gib": v, "cgroup_gib": round(v * 0.05, 2), "gpu_gib": round(v * 0.95, 2),
                                "anon_gib": round(v * 0.04, 2), "file_gib": 0.1, "shmem_gib": 0.01}
                            for k, v in containers.items()}
        self._procs = [{"pid": 1000 + i, "name": n, "gib": g, "anon_gib": g, "file_gib": 0.1, "container_id": None}
                       for i, (n, g) in enumerate([("python3", 0.31), ("nginx", 0.02), ("node", 0.42)])]
        avail = round(float(mem["available"]) + max(0.0, 0.8 + wob) + 0.3 * wob, 2)
        return {"t": round(now, 1), "total": total, "available": min(total, avail), "swap": 0.0,
                "map": parts_map, "containers": containers}

    def _events_for(self, point: dict, now: float):
        """Mark what changed since the last point: a job starting or ending, containers coming and going, a jump."""
        prev = self.points[-1] if self.points else None
        job = getattr(self.engine, "job", None)
        if job is not None:
            seen = (job.id, job.state)
            if seen != self._job:
                verb = {"running": "started", "done": "finished", "failed": "failed"}.get(job.state, job.state)
                title = (self.engine.models.get(job.target) or {}).get("title") or job.target or ""
                what = {"swap": f"switch to {title}", "context": f"new window for {title}",
                        "settings": f"new settings for {title}"}.get(job.kind, f"{job.kind} {title}")
                if not (self._job is None and job.state != "running"):
                    self._add("job", f"{what.strip()} {verb}", now)
                self._job = seen
        if prev is not None:
            before, after = set(prev.get("containers") or {}), set(point.get("containers") or {})
            for name in sorted(after - before):
                self._add("start", f"{name} started ({point['containers'][name]:.1f} GiB)", now)
            for name in sorted(before - after):
                self._add("stop", f"{name} stopped", now)
            if self._last_avail is not None:
                d = point["available"] - self._last_avail
                if abs(d) >= JUMP_GIB:
                    self._add("jump", f"{'freed' if d > 0 else 'took'} {abs(d):.1f} GiB "
                                      f"({point['available']:.1f} GiB available now)", now)
        self._last_avail = point.get("available")

    def _add(self, kind: str, text: str, at: float):
        with self._lock:
            self.events.append({"t": round(at, 1), "kind": kind, "text": text})

    # ── what the page reads ──
    def snapshot(self) -> dict:
        """Now, in detail: the latest point's map and containers, the processes and GPU processes, and the tenants."""
        self._first()
        with self._lock:
            last = dict(self.points[-1])
        names = {cid: n for cid, n in self._names.items()}
        procs = []
        for p in self._procs:
            q = dict(p)
            q["container"] = names.get(p.get("container_id") or "", None)
            q.pop("container_id", None)
            procs.append(q)
        gpu = []
        for p in self._gpu:
            q = dict(p)
            q["container"] = names.get(p.get("container_id") or "", None)
            q.pop("container_id", None)
            gpu.append(q)
        containers = sorted(({"name": k, **v} for k, v in self._containers.items()), key=lambda c: -c["gib"])
        try:
            st = self.engine.status()
            use = st.get("memory_use") or self.engine.memory_use(st)
        except Exception:  # noqa: BLE001
            use = None
        mem_parts = [{"key": k, "label": label, "hint": hint, "gib": last["map"].get(k, 0)}
                     for k, label, hint in MAP_PARTS] if last.get("map") else []
        loaded = []
        for section in ("images", "videos", "music", "threed"):
            tab = getattr(self.engine, section, None)
            try:
                got = tab.loaded() if tab is not None else None
            except Exception:  # noqa: BLE001
                got = None
            if got:
                loaded.append(got)
        return {"at": last["t"], "total_gib": last["total"], "available_gib": last["available"], "loaded": loaded,
                "swap_gib": last.get("swap", 0), "map": mem_parts, "containers": containers,
                "processes": procs, "gpu": gpu, "tenants": use, "platform": self.engine.platform}

    def history(self, since: float = 0) -> list[dict]:
        with self._lock:
            return [p for p in self.points if p["t"] > since]

    def events_since(self, since: float = 0) -> list[dict]:
        with self._lock:
            return [e for e in self.events if e["t"] > since]

    def holders(self, limit: int = 6) -> list[dict]:
        """What holds the most memory now, containers then processes not in a container: [{"name", "gib"}]."""
        self._first()
        out = [{"name": c, "gib": v.get("gib") or 0} for c, v in self._containers.items()]
        out += [{"name": f"{p['name']} (pid {p['pid']})", "gib": p["gib"]} for p in self._procs
                if not p.get("container_id")]
        return sorted((h for h in out if h["gib"] >= 0.1), key=lambda h: -h["gib"])[:limit]

    def report(self, since: float = 0) -> dict:
        """GET /api/memory."""
        return {"interval": self.interval, "keep_s": int(self.points.maxlen * self.interval),
                "now": self.snapshot(), "history": self.history(since), "events": self.events_since(since),
                "running": self.running}
