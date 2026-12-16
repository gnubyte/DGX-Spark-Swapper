"""Tests for the Memory tab's sampler (memwatch.py) and the memory-gate hardening around it: parked per-CPU pages
counted as GB10 engines count them, the system map that adds up to MemTotal, containers and events over time, the
demo's points, /api/memory, and the engine's recipe-image check, served-window fallbacks and preflight refusal; the
crash log's ring fed by every sample, and the last-resort low-memory guard (lowmem.py) against fake /proc and cgroup
trees.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import crashlog  # noqa: E402
import engine as engine_mod  # noqa: E402
import lowmem  # noqa: E402
import memwatch  # noqa: E402
from engine import Engine, Job, SwapFailed  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"
GIB = 2 ** 30

ZONEINFO = """Node 0, zone   Normal
  pages free     1000
        min      10
  pagesets
    cpu: 0
              count: 3000
              high:  4000
              high_min: 1000
              batch: 63
  vm stats threshold: 72
    cpu: 1
              count: 5000
              high:  4000
              high_min: 1000
              batch: 63
  vm stats threshold: 72
  node_unreclaimable:  0
"""

MEMINFO = """MemTotal:       126877696 kB
MemFree:         2000000 kB
MemAvailable:   10000000 kB
Buffers:          100000 kB
Cached:          6000000 kB
SwapCached:            0 kB
AnonPages:       3000000 kB
Shmem:            500000 kB
Slab:             800000 kB
KernelStack:       50000 kB
PageTables:        60000 kB
SwapTotal:       8000000 kB
SwapFree:        7000000 kB
"""


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


class ParkedAndMapTests(unittest.TestCase):
    def test_parked_pages_follow_the_engines_rule(self):
        # count 8000 pages, resting (high_min) 2000: 6000 pages of 4 KiB parked
        self.assertEqual(engine_mod.parked_bytes(ZONEINFO, 4096), 6000 * 4096)
        # no high_min (kernels before 6.7): count less 512 MiB, never below 0
        old = ZONEINFO.replace("high_min: 1000", "batch: 1")
        self.assertEqual(engine_mod.parked_bytes(old, 4096), max(0, 8000 * 4096 - 512 * 2 ** 20))
        # an unreadable count counts nothing
        self.assertEqual(engine_mod.parked_bytes(ZONEINFO.replace("count: 3000", "count: x"), 4096), 0)
        self.assertEqual(engine_mod.parked_bytes("", 4096), 0)

    def test_the_system_map_adds_up_to_the_total(self):
        mi = memwatch.read_meminfo(MEMINFO)
        self.assertEqual(mi["MemTotal"], 126877696 * 1024)
        parts = memwatch.system_map(mi, parked=2 * GIB)
        self.assertEqual(list(parts), [k for k, _, _ in memwatch.MAP_PARTS])
        self.assertAlmostEqual(sum(parts.values()), mi["MemTotal"] / GIB, delta=0.05)
        self.assertAlmostEqual(parts["cache"], (6000000 + 100000 - 500000) / 2 ** 20, places=1)
        self.assertAlmostEqual(parts["parked"], 2.0, places=2)
        self.assertGreater(parts["gpu"], 100, "on a Spark, what no process's pages account for is the GPU's")
        # counters that come to more than the total are scaled back, never a negative part
        tight = memwatch.system_map({**mi, "MemFree": mi["MemTotal"]}, parked=0)
        self.assertEqual(tight["gpu"], 0)
        self.assertAlmostEqual(sum(tight.values()), mi["MemTotal"] / GIB, delta=0.05)

    def test_meminfo_counts_parked_pages_in_what_is_available(self):
        with mock.patch.object(engine_mod, "parked_bytes", return_value=3 * GIB), \
                mock.patch.object(engine_mod.Path, "read_text", return_value=MEMINFO), \
                mock.patch.object(engine_mod.winplat, "ON_WINDOWS", False):
            m = engine_mod.meminfo()
        self.assertAlmostEqual(m["mem_available"], 10000000 / 2 ** 20, places=1)
        self.assertAlmostEqual(m["parked"], 3.0, places=1)
        self.assertAlmostEqual(m["available"], m["mem_available"] + 3.0, places=1)
        self.assertAlmostEqual(m["swap_used"], 1000000 / 2 ** 20, places=1)


class WatchBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="swapper-mem-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cfg = self.tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        self.eng = Engine(cfg, self.tmp / "state", catalog_path=CATALOG_PATH, conf_dir=self.tmp)


class WatchTests(WatchBase):
    def box(self, containers: dict, avail_gib: float):
        """A box whose meminfo gives `avail_gib` available and whose docker runs `containers` (name -> GiB)."""
        mi = memwatch.read_meminfo(MEMINFO)
        mi["MemAvailable"] = int(avail_gib * GIB)
        ids = {name: f"{i:064x}" for i, name in enumerate(containers, 1)}
        w = self.eng.memwatch
        stack = mock.patch.multiple(memwatch, read_meminfo=lambda text=None: dict(mi),
                                    cgroup_memory=lambda cid: {"current": int(containers[next(n for n, c in ids.items() if c == cid)] * GIB),
                                                               "anon": int(containers[next(n for n, c in ids.items() if c == cid)] * GIB),
                                                               "file": 0, "shmem": 0},
                                    gpu_processes=lambda: [], top_processes=lambda limit=15: [])
        stack.start()
        self.addCleanup(stack.stop)
        p = mock.patch.object(engine_mod, "parked_bytes", return_value=0)
        p.start()
        self.addCleanup(p.stop)
        w._container_names = lambda: {c: n for n, c in ids.items()}
        w._tick = 0      # the next sample reads the container names again
        return w

    def test_points_containers_and_events(self):
        w = self.box({"swapper-media-images": 25.0}, 60.0)
        p1 = w.sample(now=1000.0)
        self.assertEqual(p1["containers"], {"swapper-media-images": 25.0})
        self.assertAlmostEqual(p1["available"], 60.0, places=1)
        self.box({"swapper-media-images": 25.0, "glm53-spark": 100.0}, 5.0)
        w.sample(now=1002.0)
        kinds = [(e["kind"], e["text"].split(" ")[0]) for e in w.events_since(0)]
        self.assertIn(("start", "glm53-spark"), kinds)
        self.assertIn(("jump", "took"), kinds)
        self.box({"glm53-spark": 100.0}, 30.0)
        w.sample(now=1004.0)
        self.assertIn(("stop", "swapper-media-images"), [(e["kind"], e["text"].split(" ")[0]) for e in w.events_since(1003)])
        self.assertEqual([p["t"] for p in w.history(1001)], [1002.0, 1004.0])
        self.assertEqual(w.holders(3)[0], {"name": "glm53-spark", "gib": 100.0})
        self.assertEqual(self.eng.memory_holders(1), [{"name": "glm53-spark", "gib": 100.0}])

    def test_a_job_is_marked_when_it_starts_and_ends(self):
        w = self.box({}, 60.0)
        key = next(iter(self.eng.models))
        job = Job(key, None, ["start"])
        self.eng.job = job
        w.sample(now=10.0)
        job.state = "done"
        w.sample(now=12.0)
        texts = [e["text"] for e in w.events_since(0) if e["kind"] == "job"]
        title = self.eng.models[key]["title"]
        self.assertEqual(texts, [f"switch to {title} started", f"switch to {title} finished"])

    def test_the_report_the_page_reads(self):
        w = self.box({"swapper-voice": 18.0}, 70.0)
        self.eng.status = lambda fresh=False: {"memory_use": {"parts": [], "total_gib": 121.0}}
        r = w.report(0)
        self.assertEqual(set(r), {"interval", "keep_s", "now", "history", "events", "running"})
        now = r["now"]
        self.assertEqual([m["key"] for m in now["map"]], [k for k, _, _ in memwatch.MAP_PARTS])
        self.assertTrue(all(m["label"] and m["hint"] for m in now["map"]))
        self.assertEqual(now["containers"][0]["name"], "swapper-voice")
        self.assertEqual(now["tenants"], {"parts": [], "total_gib": 121.0})
        self.assertEqual(r["keep_s"], 3600)
        self.assertFalse(r["running"], "nothing started the thread here")

    def test_the_demo_has_points_that_add_up(self):
        with mock.patch.object(engine_mod, "DEMO", True):
            p = self.eng.memwatch.sample(now=50.0)
        self.assertAlmostEqual(sum(p["map"].values()), p["total"], delta=0.1)
        self.assertGreater(p["available"], 0)

    def test_the_sampler_thread_starts_once_and_stops(self):
        w = self.eng.memwatch
        w.interval = 0.01
        with mock.patch.object(engine_mod, "DEMO", True):
            self.assertIs(w.start(), w)
            t = w._thread
            w.start()
            self.assertIs(w._thread, t, "a second start keeps the one thread")
            for _ in range(200):
                if len(w.points) >= 2:
                    break
                import time
                time.sleep(0.01)
            w.stop()
            t.join(2)
        self.assertGreaterEqual(len(w.points), 2)
        self.assertFalse(t.is_alive())


class EngineHardeningTests(WatchBase):
    def test_the_recipe_image_check_asks_the_recipe_for_its_tag(self):
        d = self.tmp / "recipe"
        (d / ".git").mkdir(parents=True)
        (d / ".git" / "HEAD").write_text("ccfc2be6681f76d3dcd9bc1e83865cccc8ec5a00\n")
        calls = []

        def fake_sh(cmd, timeout=None, cwd=None, env=None, **kw):
            calls.append(cmd)
            if cmd[:2] == ["bash", "scripts/prepare.sh"]:
                return 0, "d9244d16f2dc"
            if cmd[:3] == ["docker", "image", "inspect"]:
                return (0, "d9244d16f2dc") if cmd[-1] == "tensorfold-glm53-spark:d9244d16f2dc" else (1, "")
            return 1, ""
        check = {"recipe_image": "tensorfold-glm53-spark", "dir": str(d),
                 "label_cmd": ["bash", "scripts/prepare.sh", "--label"], "label": "tf.patches"}
        with mock.patch.object(engine_mod, "sh", fake_sh):
            self.assertEqual(self.eng.recipe_image_ready(check, {"run_as": "root"}), (True, ""))
            self.assertEqual(self.eng.recipe_image_ready(check, {"run_as": "root"}), (True, ""))
        self.assertEqual(sum(1 for c in calls if c[0] == "bash"), 1, "the recipe's answer is kept for its HEAD")
        # a checkout that moved names another tag, which isn't built yet
        (d / ".git" / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n")
        with mock.patch.object(engine_mod, "sh", lambda cmd, **kw: (0, "aaaaaaaaaaaa") if cmd[0] == "bash" else (1, "")):
            ok, why = self.eng.recipe_image_ready(check, {"run_as": "root"})
        self.assertFalse(ok)
        self.assertIn("tensorfold-glm53-spark:aaaaaaaaaaaa not built yet", why)

    def test_a_recipe_whose_image_is_missing_is_refused_before_anything_stops(self):
        m = self.eng.models["glm53"]
        m["dir"] = str(self.tmp / "GLM-5.3-Flash-1210-DGX-Spark")
        Path(m["dir"]).mkdir(parents=True, exist_ok=True)
        (Path(m["dir"]) / "start.sh").write_text("#!/bin/bash\n")
        self.eng.install_state = lambda key, fresh=False: {"installed": False,
                                                           "detail": "engine image tensorfold-glm53-spark:x not built yet"}
        job = Job("glm53", None, ["prepare"])
        with self.assertRaisesRegex(SwapFailed, "not built yet.*Install"):
            self.eng.preflight("glm53", job)

    def test_the_served_window_from_context_length(self):
        with mock.patch.object(engine_mod, "http_json",
                               return_value={"data": [{"id": "deepseek-v4-flash", "context_length": 1048576}]}):
            self.assertEqual(self.eng.served(), {"id": "deepseek-v4-flash", "context": 1048576})
        with mock.patch.object(engine_mod, "http_json", return_value={"data": [{"id": "x", "max_model_len": 4096,
                                                                               "context_length": 9}]}):
            self.assertEqual(self.eng.served()["context"], 4096, "max_model_len wins")


class RobustnessTests(WatchBase):
    def test_a_process_name_that_isnt_utf8_doesnt_stop_the_sample(self):
        procs = Path(self.tmp / "proc")
        (procs / "42").mkdir(parents=True)
        (procs / "42" / "status").write_bytes(b"Name:\tbad\xff\xfename\nVmRSS:\t2048 kB\nRssAnon:\t1024 kB\n")
        (procs / "43").mkdir()
        (procs / "43" / "status").write_bytes(b"Name:\tok\nVmRSS:\t4096 kB\n")
        real = memwatch.Path

        def fake(p, *a):
            return procs if str(p) == "/proc" else real(p, *a)
        with mock.patch.object(memwatch, "Path", side_effect=fake), \
                mock.patch.object(memwatch, "_pid_container", return_value=None):
            got = memwatch.top_processes()
        self.assertEqual([p["pid"] for p in got], [43, 42])

    def test_the_demo_provisioning_report_lists_x86_64_emulation(self):
        import installer as installer_mod
        ins = installer_mod.Installer.__new__(installer_mod.Installer)
        ins.engine = types.SimpleNamespace(platform="nvidia-gb10", cfg={})
        with mock.patch.object(installer_mod, "DEMO", True), mock.patch.object(installer_mod.winplat, "IS_WINDOWS", False):
            self.assertIn("amd64", ins.infra_actions)
            rep = ins.report()          # raised KeyError before the demo listed it
        self.assertIn("amd64", str(rep))


def fake_proc(base: Path, avail_gib: float = 60.0, psi_full: float = 0.0, psi_some: float = 0.5,
              fans=(2100, 2150), temp_milli: int = 66000) -> Path:
    """A /proc and /sys tree for the ring's probes and the guard: meminfo, PSI, vmstat, a thermal zone, two fans."""
    r = base / "root"
    files = {
        "proc/meminfo": f"MemTotal:       {128 * 2 ** 20} kB\nMemFree:  1000 kB\nMemAvailable:   {int(avail_gib * 2 ** 20)} kB\n",
        "proc/pressure/memory": f"some avg10={psi_some:.2f} avg60=0.20 avg300=0.10 total=1\n"
                                f"full avg10={psi_full:.2f} avg60=0.00 avg300=0.00 total=1\n",
        "proc/vmstat": "oom_kill 0\nallocstall_normal 3\nallocstall_movable 4\npgscan_direct 10\n",
        "proc/sys/kernel/random/boot_id": "11111111-2222-3333-4444-555555555555\n",
        "sys/class/thermal/thermal_zone0/type": "soc\n",
        "sys/class/thermal/thermal_zone0/temp": f"{temp_milli}\n",
    }
    for i, rpm in enumerate(fans):
        files[f"sys/bus/acpi/devices/PNP0C0B:0{i}/fan_speed_rpm"] = f"{rpm}\n"
    for rel, text in files.items():
        (r / rel).parent.mkdir(parents=True, exist_ok=True)
        (r / rel).write_text(text)
    return r


class StubRunner:
    """runner(cmd, timeout, env=None): the first (substring, (rc, out)) found in the command line answers."""

    def __init__(self, answers=(), default=(127, "not here")):
        self.answers, self.default, self.calls = list(answers), default, []

    def __call__(self, cmd, timeout=15, env=None):
        self.calls.append(list(cmd))
        line = " ".join(cmd)
        return next((a for k, a in self.answers if k in line), self.default)


class RingHookTests(WatchBase):
    box = WatchTests.box

    def test_every_sample_reaches_the_ring_with_the_probes_and_the_serving_model(self):
        root = fake_proc(self.tmp, psi_some=1.25)
        run = StubRunner([("--query-gpu", (0, "63, 90.0, 140.00, 2405, 3003"))])
        self.eng.crashlog = crashlog.CrashLog(self.eng.state_dir, runner=run, root=root, fsync=lambda fd: None)
        w = self.box({"glm53-spark": 100.0}, 5.0)
        p = w.sample(now=1000.0)
        w.sample(now=1002.0)
        self.assertNotIn("psi", p, "the hour in memory stays as it was")
        self.assertEqual(w.serving(), {"key": "glm53", "title": "GLM-5.3-Flash",
                                       "window": self.eng.models["glm53"].get("context")})
        pts = self.eng.crashlog.ring.read()
        self.assertEqual([q["t"] for q in pts], [1000.0, 1002.0])
        q = pts[-1]
        self.assertAlmostEqual(q["available"], 5.0, places=1)
        self.assertEqual(q["containers"], {"glm53-spark": 100.0})
        self.assertEqual((q["psi"]["some10"], q["temp_c"], q["fans"]), (1.25, 66.0, [2100, 2150]))
        self.assertEqual(q["vm"]["allocstall"], 7)
        self.assertEqual(q["serving"], "glm53")
        self.assertEqual(q["boot_id"], "11111111-2222-3333-4444-555555555555")
        self.assertEqual(q["gpu"]["sm_clock_mhz"], 2405.0, "the last GPU reading rides along")
        self.assertEqual(sum(1 for c in run.calls if c[0] == "nvidia-smi"), 1, "nvidia-smi at most every 30 s")
        self.assertEqual(self.eng.crashlog.boots.boots()[-1]["serving"]["key"], "glm53")
        self.assertGreaterEqual(self.eng.crashlog.ring.syncs, 2, "under 12 GiB available, every sample is fsync'd")

    def test_a_broken_crash_log_never_stops_the_sample(self):
        w = self.box({}, 60.0)
        self.eng.crashlog = types.SimpleNamespace(on_sample=lambda *a: 1 / 0)
        with self.assertRaises(ZeroDivisionError):
            w.sample(now=10.0)     # memwatch's own loop catches it ...
        real = crashlog.CrashLog(self.eng.state_dir, runner=StubRunner(), root=fake_proc(self.tmp),
                                 fsync=lambda fd: None)
        real.probe = lambda gpu=False: 1 / 0
        self.eng.crashlog = real
        self.assertIn("available", w.sample(now=12.0), "... and on_sample itself never raises")


class GuardTests(WatchBase):
    CID = "c" * 64

    def setUp(self):
        super().setUp()
        self.cg_root = self.tmp / "cgroup"
        self.scope = self.cg_root / "system.slice" / f"docker-{self.CID}.scope"
        self.scope.mkdir(parents=True)
        (self.scope / "cgroup.kill").write_text("")
        p = mock.patch.object(memwatch, "CGROUP_ROOT", self.cg_root)
        p.start()
        self.addCleanup(p.stop)
        self.run_ = StubRunner([("{{.Id}}", (0, self.CID + " true\n")), ("{{.State.Running}}", (0, "false")),
                                ("docker update", (0, "glm53-spark"))])
        self.eng.crashlog = crashlog.CrashLog(self.eng.state_dir, runner=self.run_, root=fake_proc(self.tmp),
                                              fsync=lambda fd: None)
        self.eng.save_state(desired="glm53")
        self.serving = {"key": "glm53"}

    def guard(self, **proc) -> lowmem.LowMemGuard:
        root = fake_proc(self.tmp, **proc)
        return lowmem.LowMemGuard(self.eng, root=root, runner=self.run_, serving_fn=lambda: self.serving)

    def test_it_kills_the_serving_container_through_its_cgroup_when_memory_runs_out(self):
        g = self.guard(avail_gib=1.0)
        self.assertIsNone(g.tick(now=100.0), "one low sample isn't enough")
        rec = g.tick(now=100.5)
        self.assertIsNotNone(rec)
        self.assertEqual((self.scope / "cgroup.kill").read_text(), "1")
        self.assertEqual(rec["method"], "cgroup.kill")
        self.assertEqual(rec["text"], "Spark Swapper stopped GLM-5.3-Flash: 1.0 GiB available, PSI full 0%")
        self.assertIn(["docker", "update", "--restart", "no", "glm53-spark"], self.run_.calls,
                      "docker mustn't revive it by its restart policy")
        self.assertFalse(any(c[:2] == ["docker", "kill"] for c in self.run_.calls))
        self.assertEqual(sum(1 for c in self.run_.calls if "{{.Id}}" in " ".join(c)), 1, "resolved once")
        st = self.eng.load_state()
        self.assertEqual(st["guard_stop"]["key"], "glm53")
        self.assertIsNone(st["desired"], "it isn't brought back by itself")
        self.assertIn("Spark Swapper stopped GLM-5.3-Flash: 1.0 GiB available", "\n".join(self.eng.activity_tail()))
        self.assertEqual(self.eng.crash_status()["guard_stop"]["key"], "glm53")
        self.assertEqual(len(list((self.eng.state_dir / "crashes").glob("guard-*.json"))), 1)
        self.assertTrue(any(p.get("guard") for p in self.eng.crashlog.ring.read()), "the ring has the moment")
        self.assertIn("guard", [e["kind"] for e in self.eng.memwatch.events_since(0)])
        (self.scope / "cgroup.kill").write_text("")
        self.assertIsNone(g.tick(now=101.0))
        self.assertIsNone(g.tick(now=101.5), "never twice for one container")
        self.assertEqual((self.scope / "cgroup.kill").read_text(), "")
        self.serving = None             # gone; started again (docker start keeps the id), it's watched again
        self.assertIsNone(g.tick(now=110.0))
        self.serving = {"key": "glm53"}
        g.tick(now=120.0)
        self.assertIsNotNone(g.tick(now=120.5))
        self.assertEqual((self.scope / "cgroup.kill").read_text(), "1")
        self.assertTrue(self.eng.ack_crash("guard"))
        self.assertIsNone(self.eng.crash_status()["guard_stop"])

    def test_it_fires_on_sustained_memory_pressure(self):
        g = self.guard(avail_gib=50.0, psi_full=55.0)
        for t in (0.0, 0.5, 1.0, 2.0, 2.5):
            self.assertIsNone(g.tick(now=t))
        rec = g.tick(now=3.0)
        self.assertIn("PSI full", rec["reason"])
        self.assertEqual((self.scope / "cgroup.kill").read_text(), "1")

    def test_it_does_nothing_when_no_model_serves_or_memory_is_above_its_floor(self):
        g = self.guard(avail_gib=1.0, psi_full=90.0)
        self.serving = None
        for i in range(10):
            self.assertIsNone(g.tick(now=i * 6.0))
        self.assertEqual((self.scope / "cgroup.kill").read_text(), "")
        self.assertEqual(self.run_.calls, [], "nothing to resolve, nothing run")
        self.serving = {"key": "glm53"}
        g = self.guard(avail_gib=4.0, psi_full=10.0)
        for i in range(10):
            self.assertIsNone(g.tick(now=100 + i * 0.5))
        self.assertEqual((self.scope / "cgroup.kill").read_text(), "")
        self.assertIsNone(self.eng.load_state().get("guard_stop"))

    def test_without_a_cgroup_it_falls_back_to_docker_kill(self):
        (self.scope / "cgroup.kill").unlink()
        g = self.guard(avail_gib=0.8)
        g.tick(now=1.0)
        rec = g.tick(now=1.5)
        self.assertEqual(rec["method"], "docker kill")
        self.assertIn(["docker", "kill", "-s", "KILL", "glm53-spark"], self.run_.calls)

    def scope_of(self, cid):
        scope = self.cg_root / "system.slice" / f"docker-{cid}.scope"
        scope.mkdir(parents=True, exist_ok=True)
        (scope / "cgroup.kill").write_text("")
        return scope

    def inspect_says(self, said):
        self.run_.answers[0] = ("{{.Id}}", (0, said))

    def test_an_exited_container_is_no_target_and_a_new_one_under_its_name_is_found(self):
        # the first start of a boot: CONTEXT=auto refuses the window and the container exits before start.sh retries;
        # the serving list (up to 10 s old) still names the model
        old, new = "a" * 64, "b" * 64
        self.inspect_says(f"{old} false\n")
        g = self.guard(avail_gib=1.0)
        for t in (0.0, 0.5, 1.0):
            self.assertIsNone(g.tick(now=t), "an exited container is nothing to kill")
        self.assertIsNone(g._target)
        # the retry's container runs under the same name, with its own scope: found at the next refresh
        scope = self.scope_of(new)
        self.inspect_says(f"{new} true\n")
        self.assertIsNone(g.tick(now=6.0))
        rec = g.tick(now=6.5)
        self.assertEqual(rec["method"], "cgroup.kill", "the fast path, not docker kill at near-OOM")
        self.assertEqual((scope / "cgroup.kill").read_text(), "1")
        self.assertFalse(any(c[:2] == ["docker", "kill"] for c in self.run_.calls))

    def test_a_running_container_without_a_scope_is_looked_up_again(self):
        new = "d" * 64
        self.inspect_says(f"{new} true\n")       # running, but its scope isn't there yet
        g = self.guard(avail_gib=1.0)
        self.assertIsNone(g.tick(now=0.0))
        self.assertIsNone(g._target)
        scope = self.scope_of(new)
        g.tick(now=6.0)
        self.assertIsNotNone(g.tick(now=6.5))
        self.assertEqual((scope / "cgroup.kill").read_text(), "1")

    def test_the_cached_target_is_checked_against_the_running_container_at_each_refresh(self):
        g = self.guard(avail_gib=50.0)
        g.tick(now=0.0)
        self.assertEqual(g._target["id"], self.CID)
        other = "e" * 64
        self.scope_of(other)                        # recreated under the same name, the old scope still there
        self.inspect_says(f"{other} true\n")
        g.tick(now=6.0)
        self.assertEqual(g._target["id"], other)

    def test_the_killed_container_isnt_armed_on_again_while_its_scope_goes(self):
        g = self.guard(avail_gib=1.0, psi_full=95.0)
        g.tick(now=0.0)
        self.assertIsNotNone(g.tick(now=0.5))
        # the kill: its scope goes, docker says it exited, but a stale serving list still names the model
        shutil.rmtree(self.scope)
        self.inspect_says(f"{self.CID} false\n")
        for i in range(1, 60):
            self.assertIsNone(g.tick(now=0.5 + i * 0.5), "never a second firing for the same container")
        self.assertEqual(len(list((self.eng.state_dir / "crashes").glob("guard-*.json"))), 1)
        self.assertEqual(g._fired_for, self.CID, "kept through the empty ticks")
        # a container with another id is a new run: watched again
        other = "f" * 64
        scope = self.scope_of(other)
        self.inspect_says(f"{other} true\n")
        g.tick(now=40.0)
        self.assertIsNotNone(g.tick(now=40.5))
        self.assertEqual((scope / "cgroup.kill").read_text(), "1")

    def test_the_site_config_sets_it_and_the_demo_never_starts_it(self):
        self.assertEqual(lowmem.settings({}), {"enabled": True, "gib": 1.5, "psi_full": 40.0})
        self.assertEqual(lowmem.settings({"low_memory_guard": {"enabled": False, "gib": "2", "psi_full": 500}}),
                         {"enabled": False, "gib": 2.0, "psi_full": 100.0})
        self.eng.cfg["low_memory_guard"] = {"gib": 0.5}
        g = self.guard(avail_gib=1.0)
        g.tick(now=1.0)
        self.assertIsNone(g.tick(now=1.5), "1.0 GiB is above a 0.5 GiB floor")
        self.eng.cfg["low_memory_guard"] = {"enabled": False}
        self.assertFalse(self.guard().start().running)
        self.eng.cfg.pop("low_memory_guard")
        with mock.patch.object(engine_mod, "DEMO", True):
            self.assertFalse(self.guard().start().running)
        if engine_mod.winplat.IS_WINDOWS:
            self.assertFalse(self.guard().start().running, "never on Windows")
            return
        g = self.guard()
        g.interval = 0.01
        self.assertTrue(g.start().running, "a box with /proc/meminfo runs it")
        g.stop()
        g._thread.join(2)


class ApiTests(unittest.TestCase):
    def test_the_route_is_wired(self):
        src = (ROOT / "swapper" / "app.py").read_text(encoding="utf-8")
        self.assertIn('if path == "/api/memory":', src)
        self.assertIn("self.engine.memwatch.start().report(since)", src)
        self.assertIn("eng.memwatch.start()", src)


if __name__ == "__main__":
    unittest.main()
