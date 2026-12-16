"""Crash logs wired into Spark Swapper: the boot autostart's crash breaker, the status's "last_crash", a crashed run's
container log kept before the next start, the journal fix, the SIGTERM rule (clean only when the host shuts down),
and the diagnostics routes on the demo server (admins signed in to the page only).

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import crashlog  # noqa: E402
import engine as engine_mod  # noqa: E402
from engine import Engine  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"
BOOT_NOW = "11111111-2222-3333-4444-555555555555"
BOOT_PREV = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
NO_SHUTDOWN = "\n".join(f"2026-12-15T20:19:{i:02d}+0000 spark spark-swapper[99]: GET /api/status 200" for i in range(5))
KERNEL = ("2026-12-15T19:46:12+0000 spark kernel: NVRM: nvAssertOkFailedNoLog: Out of memory [NV_ERR_NO_MEMORY]\n"
          "2026-12-15T19:50:54+0000 spark kernel: NVRM: nvAssertFailedNoLog: OBJECT_NOT_FOUND\n")


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test-diag", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


class Runner:
    def __init__(self, answers=(), default=(127, "not here")):
        self.answers, self.default, self.calls = list(answers), default, []

    def __call__(self, cmd, timeout=15, env=None):
        self.calls.append(list(cmd))
        line = " ".join(cmd)
        return next((a for k, a in self.answers if k in line), self.default)


class NoSleep:
    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(_seconds):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="swapper-diag-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cfg = self.tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        self.eng = Engine(cfg, self.tmp / "state", catalog_path=CATALOG_PATH, conf_dir=self.tmp)
        self.root = self.tmp / "root"
        (self.root / "proc/sys/kernel/random").mkdir(parents=True)
        (self.root / "proc/sys/kernel/random/boot_id").write_text(BOOT_NOW + "\n")

    def crash_log(self, prev_clean=False, serving="glm53", journal=NO_SHUTDOWN):
        """A crash log on the fake root whose boots.json holds a previous boot (serving `serving`) and this one."""
        state = self.eng.state_dir
        (state / "boots.json").write_text(json.dumps({"boots": [
            {"boot_id": BOOT_PREV, "started": 1765825930.0, "last_sample_t": 1765830003.0,
             "serving": {"key": serving, "title": "GLM-5.3-Flash"} if serving else None, "clean": prev_clean}]}))
        run = Runner([("-k -b", (0, KERNEL)), ("journalctl -b", (0, journal))])
        self.eng.crashlog = crashlog.CrashLog(state, runner=run, root=self.root, fsync=lambda fd: None)
        self.eng.crashlog.ring.append({"t": 1765830003.0, "available": 5.8, "total": 121.7, "temp_c": 71.0,
                                       "boot_id": BOOT_PREV, "serving": serving})
        return run


class BootBreakerTests(Base):
    def reconcile(self, desired="glm53", **cfg) -> list:
        self.eng.cfg.update(cfg)
        self.eng.save_state(desired=desired)
        swaps = []
        self.eng.begin_swap = lambda target: swaps.append(target)
        self.eng.status = lambda fresh=False: {"active": None, "loading": None}
        for name, value in (("time", NoSleep()), ("port_open", lambda port: False)):
            p = mock.patch.object(engine_mod, name, value)
            p.start()
            self.addCleanup(p.stop)
        for s in ("images", "videos", "music", "threed"):
            getattr(self.eng, s).instead_alive = lambda: False
        self.eng._reconcile_model()
        return swaps

    def test_an_unclean_end_while_a_model_served_keeps_it_from_starting_again(self):
        self.crash_log()
        summary = self.eng.check_previous_boot()
        self.assertEqual((summary["boot_id"], summary["key"], summary["title"]), (BOOT_PREV, "glm53", "GLM-5.3-Flash"))
        self.assertEqual((summary["available_gib"], summary["temp_c"]), (5.8, 71.0))
        self.assertIn("2 GPU-driver message(s); no OOM kill, panic or critical temperature", summary["kernel"])
        self.assertEqual(self.reconcile(), [], "no begin_swap after a crash")
        self.assertIn("not starting GLM-5.3-Flash again by itself", "\n".join(self.eng.activity_tail()))
        self.assertEqual(self.eng.crash_status()["last_crash"]["autostart_blocked"], "glm53")

    def docker_breaker(self, running: bool) -> tuple[list, list]:
        key = "qwen4"
        c = self.eng.models[key]["container"]
        self.crash_log(serving=key)
        self.eng.check_previous_boot()
        calls = []

        def fake_sh(cmd, timeout=None, **kw):
            calls.append(list(cmd))
            if cmd[:2] == ["docker", "ps"]:
                return 0, (c + "\n") if running else ""
            return 0, ""
        with mock.patch.object(engine_mod, "sh", fake_sh):
            swaps = self.reconcile(desired=key)
        return swaps, calls

    def test_a_docker_model_docker_revived_at_boot_is_stopped_and_kept_off(self):
        swaps, calls = self.docker_breaker(running=True)
        c = self.eng.models["qwen4"]["container"]
        self.assertEqual(swaps, [])
        self.assertIn(["docker", "update", "--restart", "no", c], calls)
        self.assertIn(["docker", "stop", "-t", "60", c], calls)
        line = "\n".join(self.eng.activity_tail())
        self.assertIn("docker had started", line)
        self.assertIn("stopped it and turned off its restart policy", line)

    def test_a_docker_model_not_running_has_its_restart_policy_turned_off(self):
        swaps, calls = self.docker_breaker(running=False)
        c = self.eng.models["qwen4"]["container"]
        self.assertEqual(swaps, [])
        self.assertIn(["docker", "update", "--restart", "no", c], calls)
        self.assertFalse([x for x in calls if x[:2] == ["docker", "stop"]])
        self.assertIn("turned off docker's restart policy", "\n".join(self.eng.activity_tail()))

    def test_a_recipe_model_runs_no_docker_command(self):
        self.crash_log()
        self.eng.check_previous_boot()
        calls = []
        with mock.patch.object(engine_mod, "sh", lambda cmd, timeout=None, **kw: calls.append(cmd) or (0, "")):
            self.assertEqual(self.reconcile(), [])
        self.assertFalse([x for x in calls if x[:2] in (["docker", "update"], ["docker", "stop"])])

    def test_a_service_stopped_before_a_boot_whose_journal_is_lost_doesnt_hold_the_autostart(self):
        state = self.eng.state_dir
        (state / "boots.json").write_text(json.dumps({"boots": [
            {"boot_id": BOOT_PREV, "started": 1765825930.0, "last_sample_t": 1765830003.0,
             "serving": {"key": "glm53", "title": "GLM-5.3-Flash"}, "clean": False, "stopped_at": 1765830003.0}]}))
        self.eng.crashlog = crashlog.CrashLog(state, runner=Runner(), root=self.root, fsync=lambda fd: None)
        self.assertIsNone(self.eng.check_previous_boot())
        self.assertEqual(self.reconcile(), ["glm53"])

    def test_a_clean_end_autostarts_as_before(self):
        self.crash_log(prev_clean=True)
        self.assertIsNone(self.eng.check_previous_boot())
        self.assertEqual(self.reconcile(), ["glm53"])

    def test_nothing_known_about_the_last_boot_autostarts_as_before(self):
        self.assertIsNone(self.eng.last_crash)
        self.assertEqual(self.reconcile(), ["glm53"])

    def test_an_unclean_end_with_nothing_serving_doesnt_hold_the_autostart(self):
        self.crash_log(serving=None)
        self.assertIsNone(self.eng.check_previous_boot()["key"])
        self.assertEqual(self.reconcile(), ["glm53"])

    def test_the_site_config_can_start_it_anyway(self):
        self.crash_log()
        self.eng.check_previous_boot()
        self.assertEqual(self.reconcile(boot_autostart_after_crash=True), ["glm53"])

    def test_reconcile_at_boot_judges_the_last_boot_first(self):
        self.crash_log()
        order = []
        self.eng.carry_pins = lambda: order.append("pins")
        self.eng._reconcile_model = lambda: order.append(("model", bool(self.eng.last_crash)))
        self.eng._reconcile_voice = lambda: None
        self.eng._reconcile_media = lambda: None
        self.eng.reconcile_at_boot()
        self.assertEqual(order, ["pins", ("model", True)])


class StatusTests(Base):
    def test_last_crash_until_dismissed(self):
        self.crash_log()
        self.eng.check_previous_boot()
        lc = self.eng.crash_status()["last_crash"]
        self.assertEqual(set(lc), {"boot_id", "t", "key", "title", "available_gib", "temp_c", "kernel", "journal",
                                   "reason", "demo"})
        self.assertEqual(lc["t"], 1765830003.0)
        self.assertTrue(self.eng.ack_crash())
        self.assertIsNone(self.eng.crash_status()["last_crash"])
        self.assertEqual(self.eng.load_state()["crash_ack"], BOOT_PREV)

    def test_the_status_carries_the_banners(self):
        with mock.patch.object(engine_mod, "DEMO", True):
            st = self.eng.status(fresh=True)
        self.assertEqual(st["last_crash"]["key"], "glm53", "the demo shows its synthetic crash")
        self.assertIsNone(st["guard_stop"])
        self.assertEqual(st["critical"], [])

    def test_a_latched_gpu_is_critical_from_the_last_sample(self):
        self.eng.crashlog.last_point = {"fans": [0, 0], "gpu": {"max_sm_clock_mhz": 611.0, "power_limit_w": 20.0}}
        crit = self.eng.crash_status()["critical"]
        self.assertEqual([f["code"] for f in crit], ["gpu_latched"])
        self.assertIn("unplug its power", crit[0]["fix"])
        self.eng.crashlog.last_point = {"fans": [2100, 2150], "temp_c": 101.0}
        self.assertEqual([f["code"] for f in self.eng.crash_status()["critical"]], ["hot"])

    def test_hits_summary(self):
        self.assertEqual(crashlog.hits_summary([])["text"], "no OOM kill, panic or critical temperature")
        s = crashlog.hits_summary(["kernel: Out of memory: Killed process 42 (tensorfold)", "NVRM: Xid 31"])
        self.assertEqual((s["oom"], s["gpu"]), (1, 1))
        self.assertEqual(s["text"], "1 OOM-kill line(s); 1 GPU-driver message(s); no panic or critical temperature")


class CrashedRunTests(Base):
    def test_an_exited_containers_log_and_redacted_inspect_are_kept(self):
        inspect = [{"Name": "/glm53-spark", "State": {"Status": "exited", "ExitCode": 137},
                    "Config": {"Env": ["TENSORFOLD_API_KEY=tf-secret-1234", "CONTEXT=auto"],
                               "Cmd": ["serve", "--api-key", "sk-test-diag"]}}]
        run = Runner([("docker inspect", (0, json.dumps(inspect))),
                      ("docker logs", (0, "2026-12-15T20:19:49Z decode step 41234\n"))])
        got = crashlog.keep_exited_run(self.eng.state_dir, "glm53-spark", BOOT_PREV, runner=run,
                                       secrets=crashlog.secrets_of(self.eng), now=1765830100.0)
        d = self.eng.state_dir / "crashes" / BOOT_PREV
        self.assertEqual(sorted(Path(g).name for g in got),
                         ["glm53-spark-20251215T202140Z.inspect.json", "glm53-spark-20251215T202140Z.log"])
        self.assertIn("decode step 41234", (d / "glm53-spark-20251215T202140Z.log").read_text())
        kept = (d / "glm53-spark-20251215T202140Z.inspect.json").read_text()
        self.assertNotIn("tf-secret-1234", kept)
        self.assertNotIn("sk-test-diag", kept)
        self.assertIn("CONTEXT=auto", kept)
        self.assertIn(["docker", "logs", "--timestamps", "--tail", "100000", "glm53-spark"], run.calls)

    def test_a_run_from_before_this_boot_is_filed_under_the_boot_it_ran_in(self):
        info = [{"State": {"Status": "exited", "StartedAt": "2026-12-15T19:46:37.123456789Z"}}]
        run = Runner([("docker inspect", (0, json.dumps(info))), ("docker logs", (0, "x\n"))])
        booted = float(crashlog.calendar.timegm((2026, 12, 15, 21, 38, 44, 0, 0, 0)))
        got = crashlog.keep_exited_run(self.eng.state_dir, "glm53-spark", BOOT_NOW, runner=run, prev_boot=BOOT_PREV,
                                       boot_start=booted)
        self.assertTrue(got and all(Path(g).parent.name == BOOT_PREV for g in got))
        got = crashlog.keep_exited_run(self.eng.state_dir, "glm53-spark", BOOT_NOW, runner=run, prev_boot=BOOT_PREV,
                                       boot_start=booted - 7200)
        self.assertTrue(got and all(Path(g).parent.name == BOOT_NOW for g in got), "it ran in this boot")

    def test_a_running_or_missing_container_keeps_nothing(self):
        for out in ((0, json.dumps([{"State": {"Status": "running"}}])), (1, "Error: No such object")):
            run = Runner([("docker inspect", out)])
            self.assertEqual(crashlog.keep_exited_run(self.eng.state_dir, "glm53-spark", BOOT_NOW, runner=run), [])
            self.assertFalse(any(c[:2] == ["docker", "logs"] for c in run.calls))

    def test_a_recipe_start_keeps_the_crashed_run_first(self):
        src = (ROOT / "swapper" / "engine.py").read_text(encoding="utf-8")
        start = src.index('elif kind == "recipe-script":\n            self.keep_crashed_run(key)')
        self.assertLess(start, src.index("subprocess.Popen(argv", start), "kept before start.sh runs")


class JournalAndSignalTests(Base):
    def test_the_journal_fix_is_refused_in_the_demo(self):
        with mock.patch.object(engine_mod, "DEMO", True):
            ok, said = crashlog.fix_journald(self.root)
        self.assertFalse(ok)
        self.assertIn("demo", said)
        self.assertFalse((self.root / crashlog.JOURNALD_DROPIN).exists())

    def test_the_journal_fix_writes_the_dropin_and_restarts_journald(self):
        run = Runner(default=(0, ""))
        ok, said = crashlog.fix_journald(self.root, runner=run)
        self.assertTrue(ok, said)
        text = (self.root / crashlog.JOURNALD_DROPIN).read_text()
        self.assertEqual(crashlog.journald_settings(text), {"Storage": "persistent", "SyncIntervalSec": "15s"})
        self.assertTrue((self.root / "var/log/journal").is_dir())
        self.assertEqual([c[:2] for c in run.calls], [["systemd-tmpfiles", "--create"],
                                                      ["systemctl", "restart"], ["journalctl", "--flush"]])
        run = Runner([("systemctl restart", (1, "Access denied"))], default=(0, ""))
        ok, said = crashlog.fix_journald(self.root, runner=run)
        self.assertFalse(ok)
        self.assertIn("Access denied", said)

    def test_sigterm_marks_the_boot_clean_only_when_the_host_shuts_down(self):
        env = {"SWAPPER_CONF": str(self.tmp / "conf"), "SWAPPER_STATE": str(self.tmp / "appstate")}
        with mock.patch.dict(os.environ, env):
            app = importlib.import_module("app")
        marks = []
        eng = type("E", (), {"crashlog": type("C", (), {"mark_clean": lambda self: marks.append(1),
                                                         "mark_stopped": lambda self: marks.append("stop")})()})()
        for stopping, want in ((False, ["stop"]), (True, ["stop", 1])):
            marks.clear()
            with mock.patch.object(crashlog, "shutting_down", lambda runner=None: stopping):
                with self.assertRaises(SystemExit):
                    app.sigterm_handler(eng)(15, None)
            self.assertEqual(marks, want)
        self.assertEqual(crashlog.shutting_down(Runner([("is-system-running", (1, "stopping"))])), True)
        self.assertEqual(crashlog.shutting_down(Runner([("is-system-running", (0, "running"))])), False)


class ExportControlTests(unittest.TestCase):
    def test_the_page_fetches_the_export_and_says_why_it_failed(self):
        js = (ROOT / "swapper" / "web" / "app.js").read_text(encoding="utf-8")
        body = js[js.index("async function exportCrashLog"):]
        body = body[:body.index("\n}\n")]
        self.assertIn('fetch(`/api/diagnostics/export?hours=${encodeURIComponent(hours)}`, { credentials: "same-origin" })',
                      body)
        self.assertIn("if (!r.ok)", body)
        self.assertIn("d.error", body, "the server's JSON error is shown")
        self.assertIn("URL.createObjectURL(blob)", body)
        self.assertIn("Content-Disposition", body)
        # both controls: the Settings card and the crash banner
        self.assertIn('exportCrashLog($("diag-hours").value, $("diag-export-note"))', js)
        self.assertIn("exportCrashLog(6, null)", js)


# ─────────────────────────────── the routes, on the demo server ───────────────────────────────

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="swapper-diag-http-"))
        cls.port = free_port()
        env = {**os.environ, "SWAPPER_DEMO": "1", "SWAPPER_DEMO_HTTP": "1", "SWAPPER_BIND": "127.0.0.1",
               "SWAPPER_PORT": str(cls.port), "SWAPPER_CONF": str(cls.tmp / "conf"),
               "SWAPPER_STATE": str(cls.tmp / "state")}
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "swapper" / "app.py")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = f"http://127.0.0.1:{cls.port}"
        for _ in range(150):
            try:
                urllib.request.urlopen(cls.base + "/api/session", timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)
        cls.admin = cls.login("admin", "admin")
        cls.call("/api/users/add", {"username": "pat", "password": "patpatpat", "role": "user"}, cookie=cls.admin)
        cls.user = cls.login("pat", "patpatpat")
        cls.token = cls.call("/api/tokens/create", {"label": "Vision"}, cookie=cls.admin)[1]["token"]

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def call(cls, path, body=None, cookie=None, token=None, raw=False):
        headers = {"X-Swapper": "1", "Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(cls.base + path, headers=headers, method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = r.read()
                return r.status, (data if raw else json.loads(data or b"{}")), dict(r.headers)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}"), dict(e.headers)

    @classmethod
    def login(cls, user, password) -> str:
        req = urllib.request.Request(cls.base + "/api/login", method="POST",
                                     data=json.dumps({"username": user, "password": password}).encode(),
                                     headers={"X-Swapper": "1", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.headers["Set-Cookie"].split(";", 1)[0]

    def test_the_export_is_for_admins_signed_in_to_the_page(self):
        path = "/api/diagnostics/export?hours=1"
        self.assertEqual(self.call(path)[0], 401)
        self.assertEqual(self.call(path, cookie=self.user)[0], 403)
        self.assertEqual(self.call(path, token=self.token)[0], 403, "an admin's app token is refused too")
        status, data, headers = self.call(path, cookie=self.admin, raw=True)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/gzip")
        self.assertRegex(headers["Content-Disposition"],
                         r'^attachment; filename="spark-swapper-crashlog-[A-Za-z0-9.-]+-\d{8}T\d{6}Z\.tar\.gz"$')
        self.assertEqual(data[:2], b"\x1f\x8b")
        name = headers["Content-Disposition"].split('"')[1]
        _, d, _ = self.call("/api/diagnostics", cookie=self.admin)
        self.assertIn(name, [e["name"] for e in d["exports"]])
        status, again, _ = self.call(f"/api/diagnostics/export?name={name}", cookie=self.admin, raw=True)
        self.assertEqual((status, again), (200, data))
        for bad in ("../state.json", "spark-swapper-crashlog-x-20261215T000000Z.tar.gz", "boots.json"):
            self.assertEqual(self.call(f"/api/diagnostics/export?name={bad}", cookie=self.admin)[0], 404)
        _, act, _ = self.call("/api/activity", cookie=self.admin)
        self.assertTrue(any("admin exported a crash log" in ln for ln in act["lines"]))

    def test_the_diagnostics_shape(self):
        self.assertEqual(self.call("/api/diagnostics", cookie=self.user)[0], 403)
        self.assertEqual(self.call("/api/diagnostics", token=self.token)[0], 403)
        status, d, _ = self.call("/api/diagnostics", cookie=self.admin)
        self.assertEqual(status, 200)
        self.assertEqual(set(d), {"health", "last_crash", "previous_boot", "ring", "journal", "exports", "guard",
                                  "demo"})
        self.assertTrue(d["demo"])
        self.assertTrue(all({"level", "code", "title", "detail", "fix"} <= set(f) for f in d["health"]))
        self.assertIn("unclean_shutdown", [f["code"] for f in d["health"]])
        self.assertEqual(set(d["ring"]), {"first_t", "last_t", "segments", "bytes"})
        self.assertEqual(set(d["guard"]), {"enabled", "gib", "psi_full", "running", "last"})
        self.assertFalse(d["guard"]["running"], "never in the demo")
        self.assertEqual(d["last_crash"]["key"], "glm53")

    def test_the_journal_action_is_refused_in_the_demo_and_the_ack_dismisses_the_banner(self):
        self.assertEqual(self.call("/api/diagnostics/journal", {}, cookie=self.user)[0], 403)
        status, body, _ = self.call("/api/diagnostics/journal", {}, cookie=self.admin)
        self.assertEqual(status, 409)
        self.assertIn("demo", body["error"])
        self.assertEqual(self.call("/api/diagnostics/ack", {}, token=self.token)[0], 403)
        _, st, _ = self.call("/api/status", cookie=self.user)
        self.assertEqual(st["last_crash"]["title"], "GLM-5.3-Flash")
        status, body, _ = self.call("/api/diagnostics/ack", {"what": "crash"}, cookie=self.admin)
        self.assertEqual((status, body), (200, {"ok": True}))
        _, st, _ = self.call("/api/status", cookie=self.user)
        self.assertIsNone(st["last_crash"])

    def test_the_memory_tab_reads_the_boot_before(self):
        status, r, _ = self.call("/api/memory?boot=prev", cookie=self.user)
        self.assertEqual(status, 200)
        self.assertEqual(r["boot"], "prev")
        self.assertTrue(r["unclean"])
        self.assertGreater(len(r["history"]), 100)
        self.assertTrue(all(p["t"] <= r["end_t"] for p in r["history"]))
        _, now, _ = self.call("/api/memory", cookie=self.user)
        self.assertTrue(now["previous_boot"])
        self.assertIn("critical", now)


if __name__ == "__main__":
    unittest.main()
