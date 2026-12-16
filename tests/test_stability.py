"""Tests for the GLM-5.3-Flash stability work around the card: a checkout that moves to the fork (the installer points
its origin at the catalog's repository; the git_head ready check asks for an Update), the GPU latch seen from
nvidia-smi under load (a box that exposes no fans), and Provisioning ▸ Crash safety.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import crashlog  # noqa: E402
import installer as installer_mod  # noqa: E402
from engine import Engine, Job  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="swapper-stability-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cfg = self.tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        self.eng = Engine(cfg, self.tmp / "state", catalog_path=CATALOG_PATH, conf_dir=self.tmp)


@unittest.skipUnless(shutil.which("git"), "git is needed")
class CheckoutMovesToTheFork(Base):
    def setUp(self):
        super().setUp()
        # two repositories standing in for the upstream recipe and the fork, the fork one commit ahead
        self.up = self.tmp / "upstream"
        self.up.mkdir()
        git("init", "-q", "-b", "main", cwd=self.up)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "upstream",
            cwd=self.up)
        self.base = git("rev-parse", "HEAD", cwd=self.up)
        self.fork = self.tmp / "fork"
        git("clone", "-q", str(self.up), str(self.fork))
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "stability",
            cwd=self.fork)
        self.pin = git("rev-parse", "HEAD", cwd=self.fork)
        self.box = self.tmp / "recipe"
        git("clone", "-q", str(self.up), str(self.box))
        self.ins = installer_mod.Installer(self.eng)

    def test_the_git_head_check_asks_for_an_update_until_the_pin_is_out(self):
        check = {"git_head": str(self.box), "ref": self.pin}
        ok, why = self.eng._ready({}, check)
        self.assertFalse(ok)
        self.assertIn("press Update", why)
        self.assertIn(self.pin[:8], why)
        self.assertEqual(self.eng.git_head(self.box), self.base)
        self.assertEqual(self.eng._ready({}, {"git_head": str(self.tmp / "nowhere"), "ref": self.pin})[1],
                         f"recipe not at {self.tmp / 'nowhere'}")

    def test_the_install_points_the_checkout_at_the_fork_and_checks_out_the_pin(self):
        job = Job("install:model:glm53", None, ["fetch"])
        self.ins._step_git(job, {}, {"do": "git", "url": str(self.fork), "dir": str(self.box), "ref": self.pin})
        self.assertEqual(git("remote", "get-url", "origin", cwd=self.box), str(self.fork))
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.box), self.pin)
        self.assertTrue(self.eng._ready({}, {"git_head": str(self.box), "ref": self.pin})[0])
        said = " ".join(line for _, line in job.log)
        self.assertIn("now comes from", said)
        # a second run with the same origin says nothing about it
        job2 = Job("install:model:glm53", None, ["fetch"])
        self.ins._step_git(job2, {}, {"do": "git", "url": str(self.fork) + "/", "dir": str(self.box),
                                      "ref": self.pin})
        self.assertNotIn("now comes from", " ".join(line for _, line in job2.log))

    def test_a_branch_checkout_reads_its_head_through_the_ref(self):
        self.assertEqual(self.eng.git_head(self.up), self.base)
        git("pack-refs", "--all", cwd=self.up)
        self.assertEqual(self.eng.git_head(self.up), self.base, "packed refs too")


class CatalogPins(unittest.TestCase):
    def test_every_pinned_commit_is_a_full_commit_id(self):
        """A placeholder or short pin (the glm53 card's fork pin before its merge) would pass every other test and
        then fail every install: "Bad commit in the catalog"."""
        cat = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        refs = []

        def walk(node, where):
            if isinstance(node, dict):
                if (node.get("do") == "git" or "git_head" in node) and "ref" in node:
                    refs.append((where, node["ref"]))
                for k, v in node.items():
                    walk(v, f"{where}.{k}")
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    walk(v, f"{where}[{i}]")

        walk(cat, "catalog")
        self.assertTrue(refs)
        for where, ref in refs:
            self.assertRegex(ref, r"^[0-9a-f]{40}$", where)
        glm = cat["models"]["glm53"]["install"]
        step = next(s for s in glm["steps"] if s["do"] == "git")
        head = next(r for r in glm["ready"] if "git_head" in r)
        self.assertEqual(step["ref"], head["ref"], "the install and the ready check pin the same commit")


class LatchUnderLoad(unittest.TestCase):
    def reading(self, t, util, clk, power=13.0):
        return {"t": t, "util_pct": util, "sm_clock_mhz": clk, "power_w": power}

    def test_busy_and_slow_for_three_readings_is_the_latch(self):
        now = 1000.0
        rs = [self.reading(now - 60, 98, 611), self.reading(now - 30, 97, 615), self.reading(now, 99, 611)]
        f = crashlog.check_latch_load(rs, now)
        self.assertEqual((f["level"], f["code"]), ("critical", "gpu_latched"))
        self.assertIn("615 MHz", f["detail"])
        self.assertIn("unplug", f["fix"].lower())

    def test_a_healthy_gpu_an_idle_gpu_and_old_readings_are_not(self):
        now = 1000.0
        healthy = [self.reading(now - 60, 98, 2400), self.reading(now - 30, 97, 2350), self.reading(now, 99, 2405)]
        idle = [self.reading(now - 60, 3, 600), self.reading(now - 30, 0, 611), self.reading(now, 1, 611)]
        mixed = [self.reading(now - 60, 98, 611), self.reading(now - 30, 97, 2300), self.reading(now, 99, 611)]
        old = [self.reading(now - 900, 98, 611), self.reading(now - 870, 97, 611), self.reading(now - 840, 99, 611)]
        two = [self.reading(now - 30, 98, 611), self.reading(now, 99, 611)]
        unknown = [{"t": now - 60, "util_pct": None, "sm_clock_mhz": 611}] * 3
        for rs in (healthy, idle, mixed, old, two, unknown):
            self.assertIsNone(crashlog.check_latch_load(rs, now))

    def test_the_crash_log_keeps_fresh_readings_and_flags_it(self):
        tmp = Path(tempfile.mkdtemp(prefix="crashlog-latch-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cl = crashlog.CrashLog(tmp, runner=lambda cmd, timeout=20, env=None: (1, ""), root=str(tmp))
        gpu = {"temp_c": 50.0, "power_w": 13.0, "power_limit_w": None, "sm_clock_mhz": 611.0,
               "max_sm_clock_mhz": 3003.0, "util_pct": 99.0}
        t0 = 10_000.0
        with mock.patch.object(cl, "probe", side_effect=lambda gpu=False: {"gpu": dict(reading)} if gpu else {}):
            reading = gpu
            for i in range(4):
                cl.on_sample({"t": t0 + i * crashlog.GPU_EVERY_S, "available": 6.0})
        self.assertEqual(len(cl.gpu_readings), 4)
        crit = cl.critical()
        self.assertEqual([f["code"] for f in crit], ["gpu_latched"])


class GpuQuery(unittest.TestCase):
    def test_utilization_is_read_and_na_is_none(self):
        out = "46, 10.60, [N/A], 2411, 3003, 97\n"
        g = crashlog.gpu_power(lambda cmd, timeout=20, env=None: (0, out))
        self.assertEqual(g, {"temp_c": 46.0, "power_w": 10.6, "power_limit_w": None, "sm_clock_mhz": 2411.0,
                             "max_sm_clock_mhz": 3003.0, "util_pct": 97.0})
        old = crashlog.gpu_power(lambda cmd, timeout=20, env=None: (0, "46, 10.60, [N/A], 2411, 3003\n"))
        self.assertNotIn("util_pct", old, "an older nvidia-smi without the field still reads")


class CrashSafety(Base):
    def setUp(self):
        super().setUp()
        self.ins = installer_mod.Installer(self.eng)
        self.etc = self.tmp / "etc"
        self.ins.CRASH_SYSCTL = self.etc / "sysctl.d" / "60-spark-swapper-crash.conf"
        self.ins.CHRONY_CONF = self.etc / "chrony" / "chrony.conf"
        self.ins.CHRONY_SOURCES = self.etc / "chrony" / "sources.d" / "spark-swapper.sources"
        self.ins.TIMESYNCD_CONF = self.etc / "systemd" / "timesyncd.conf"
        self.ins.MIN_FREE_PROC = self.tmp / "proc" / "min_free_kbytes"
        self.ins.SOFTLOCKUP_PROC = self.tmp / "proc" / "softlockup_panic"
        self.ins.MIN_FREE_PROC.parent.mkdir(parents=True)
        self.ins.MIN_FREE_PROC.write_text("67584\n")

    def test_offered_on_a_spark_and_described(self):
        with mock.patch.object(type(self.ins), "platform", new_callable=mock.PropertyMock,
                               return_value="nvidia-gb10"), mock.patch.object(installer_mod.winplat, "IS_WINDOWS",
                                                                              False):
            self.assertIn("crashsafety", self.ins.infra_actions)
        label, text = installer_mod.INFRA["crashsafety"]
        for words in ("Optional", "min_free_kbytes", "hung_task_panic", "15 s", "rtcsync", "611 MHz", "Undo",
                      "watermark_scale_factor 20", "5 minutes", "kernel.panic 180", "3 minutes later",
                      "about 1 GiB less memory", "KV caches", "replaces systemd-timesyncd", "soft lockup"):
            self.assertIn(words, text)
        self.assertNotIn("softlockup_panic", text)
        conf = self.ins.crash_sysctl_text()
        self.assertEqual(self.ins.sysctl_settings(conf), {
            "vm.min_free_kbytes": "524288", "vm.watermark_scale_factor": "20", "kernel.hung_task_timeout_secs": "300",
            "kernel.hung_task_panic": "1", "kernel.panic": "180"}, "no softlockup_panic: a 20 s lockup isn't a panic")

    def test_min_free_kbytes_is_only_ever_raised(self):
        self.ins.MIN_FREE_PROC.write_text("1048576\n")
        conf = self.ins.crash_sysctl_text()
        self.assertEqual(self.ins.sysctl_settings(conf)["vm.min_free_kbytes"], "1048576")
        self.assertTrue(self.ins._crash_sysctl_ok(conf))
        # the state reads the file's settings, not one fixed text
        self.assertTrue(self.ins._crash_sysctl_ok(conf.replace("1048576", "786432")))
        self.assertFalse(self.ins._crash_sysctl_ok(conf.replace("1048576", "65536")), "under 512 MiB")
        self.assertFalse(self.ins._crash_sysctl_ok(conf + "kernel.softlockup_panic = 1\n"))
        self.assertFalse(self.ins._crash_sysctl_ok(conf.replace("kernel.panic = 180", "kernel.panic = 10")))

    def test_an_older_file_that_panicked_on_soft_lockups_is_rewritten_and_taken_back_now(self):
        self.ins.CRASH_SYSCTL.parent.mkdir(parents=True)
        self.ins.CRASH_SYSCTL.write_text("vm.min_free_kbytes = 524288\nvm.watermark_scale_factor = 50\n"
                                         "kernel.softlockup_panic = 1\nkernel.hung_task_timeout_secs = 300\n"
                                         "kernel.hung_task_panic = 1\nkernel.panic = 10\n")
        self.ins.SOFTLOCKUP_PROC.write_text("1\n")
        calls = []
        with mock.patch.object(installer_mod, "sh", lambda cmd, timeout=None, **kw: calls.append(cmd) or (0, "")), \
                mock.patch.object(crashlog, "journald_config", return_value={"persistent": True, "sync_s": 15.0}), \
                mock.patch.object(crashlog, "chrony_rtcsync", return_value=False):
            self.assertFalse(self.ins._state_crashsafety()["sysctl"])
            self.ins._do_crashsafety(Job("install:crashsafety", None, ["run"]))
            self.assertTrue(self.ins._state_crashsafety()["present"])
        self.assertNotIn("softlockup", self.ins.sysctl_settings(self.ins.CRASH_SYSCTL.read_text()))
        self.assertIn(["sysctl", "-w", "kernel.softlockup_panic=0"], calls)

    def test_timesyncds_servers_are_carried_over_to_chrony(self):
        conf = self.ins.TIMESYNCD_CONF
        conf.parent.mkdir(parents=True)
        conf.write_text("[Time]\nNTP=ntp1.lab.example 10.0.0.5\n#FallbackNTP=ntp.ubuntu.com\n"
                        "FallbackNTP=ntp.ubuntu.com\n[Other]\nNTP=not-this-one\n")
        (conf.parent / "timesyncd.conf.d").mkdir()
        (conf.parent / "timesyncd.conf.d" / "50-site.conf").write_text("[Time]\nNTP=\nNTP=ntp.corp.example\n")
        (conf.parent / "timesyncd.conf.d" / "60-bad.conf").write_text("[Time]\nFallbackNTP=bad;name 10.0.0.5\n")
        self.assertEqual(self.ins.timesyncd_servers(), ["ntp.corp.example", "ntp.ubuntu.com", "10.0.0.5"],
                         "an empty NTP= resets the list; each server once; nothing that isn't a host name")
        job = Job("install:crashsafety", None, ["run"])
        self.ins._carry_ntp_servers(job)
        self.assertEqual([ln for ln in self.ins.CHRONY_SOURCES.read_text().splitlines() if not ln.startswith("#")],
                         ["server ntp.corp.example iburst", "server ntp.ubuntu.com iburst", "server 10.0.0.5 iburst"])
        self.assertIn("chrony replaces systemd-timesyncd", "\n".join(line for _, line in job.log))

    def test_state_and_setup(self):
        good_journal = {"persistent": True, "sync_s": 15.0}
        with mock.patch.object(crashlog, "journald_config", return_value={"persistent": True, "sync_s": 300.0}), \
                mock.patch.object(crashlog, "chrony_rtcsync", return_value=None):
            st = self.ins._state_crashsafety()
        self.assertFalse(st["present"])
        self.assertIn("chrony without rtcsync", st["detail"])
        self.assertIn("synced every 15 s", st["detail"])

        # setting it up: the sysctl file, the journal fix, chrony installed and rtcsync commented out
        self.ins.CHRONY_CONF.parent.mkdir(parents=True)
        calls = []

        def fake_sh(cmd, timeout=None, **kw):
            calls.append(cmd)
            return 0, ""

        self.ins.TIMESYNCD_CONF.parent.mkdir(parents=True)
        self.ins.TIMESYNCD_CONF.write_text("[Time]\nNTP=ntp.lab.example\n")

        def fake_apt(job, *pkgs):
            calls.append(["apt", *pkgs])
            self.assertTrue(self.ins.CHRONY_SOURCES.is_file(), "the servers are kept before apt removes timesyncd")
            self.ins.CHRONY_CONF.write_text("pool ntp.ubuntu.com iburst\nrtcsync\nmakestep 1 3\n")

        state = {"journal": False}

        def jc(*a, **k):
            return good_journal if state["journal"] else {"persistent": True, "sync_s": 300.0}

        def fix(*a, **k):
            state["journal"] = True
            return True, "journal fixed"

        with mock.patch.object(installer_mod, "sh", fake_sh), mock.patch.object(self.ins, "_apt", fake_apt), \
                mock.patch.object(installer_mod, "_host_apk", return_value="apt"), \
                mock.patch.object(crashlog, "journald_config", side_effect=jc), \
                mock.patch.object(crashlog, "fix_journald", side_effect=fix), \
                mock.patch.object(crashlog, "chrony_rtcsync",
                                  side_effect=lambda root="/": None if not self.ins.CHRONY_CONF.exists() else
                                  ("\nrtcsync" in self.ins.CHRONY_CONF.read_text())):
            self.ins._do_crashsafety(Job("install:crashsafety", None, ["run"]))
            self.assertTrue(self.ins._state_crashsafety()["present"])
        self.assertEqual(self.ins.CRASH_SYSCTL.read_text(), self.ins.crash_sysctl_text())
        self.assertIn("server ntp.lab.example iburst", self.ins.CHRONY_SOURCES.read_text())
        self.assertIn("# rtcsync", self.ins.CHRONY_CONF.read_text())
        self.assertIn(["apt", "chrony"], calls)
        self.assertIn(["sysctl", "-p", str(self.ins.CRASH_SYSCTL)], calls)
        self.assertIn(["systemctl", "restart", "chrony"], calls)


if __name__ == "__main__":
    unittest.main()
