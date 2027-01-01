"""DeepSeek 1214's dedicated-host provisioning and start gates.

Covers the pure host probe, reversible boot-text edits, one-click staging for a desktop,
direct attic installation on an already-headless Spark, preflight before anything stops,
and root-only memory cleanup after the old model stops.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import dsv41  # noqa: E402
import engine as engine_mod  # noqa: E402
import installer as installer_mod  # noqa: E402
from engine import Engine, Job, SwapFailed  # noqa: E402
from installer import Installer  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


def write_sysctls(root: Path):
    for key, value in dsv41.SETTINGS.items():
        path = root / "proc/sys" / Path(*key.split("."))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n")


def make_attic(root: Path):
    run = root / "run/spark-attic"
    run.mkdir(parents=True, exist_ok=True)
    (run / "attic.sock").touch()
    key = root / "etc/spark-attic/key"
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_text("test-only\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="swapper-dsv41-host-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cfg = self.tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        self.eng = Engine(cfg, self.tmp / "state", catalog_path=CATALOG_PATH, conf_dir=self.tmp)
        self.ins = Installer(self.eng)
        self.ins.DSV41_ROOT = self.tmp / "host"
        self.root = self.ins.DSV41_ROOT
        self.root.mkdir()


class HostTextTests(Base):
    def test_grub_edit_is_idempotent_and_preserves_other_arguments(self):
        old = 'GRUB_CMDLINE_LINUX_DEFAULT="quiet splash ttm.pages_limit=1"\n'
        once = dsv41.grub_with_kho_off(old)
        self.assertEqual(once, 'GRUB_CMDLINE_LINUX_DEFAULT="quiet splash ttm.pages_limit=1 kho=off"\n')
        self.assertEqual(dsv41.grub_with_kho_off(once), once)
        self.assertNotIn("kho=on", dsv41.grub_with_kho_off('GRUB_CMDLINE_LINUX_DEFAULT="kho=on quiet"\n'))
        self.assertIn('GRUB_CMDLINE_LINUX_DEFAULT="kho=off"', dsv41.grub_with_kho_off(""))
        self.assertEqual(dsv41.settings(dsv41.sysctl_text()), dsv41.SETTINGS)

    def test_staged_desktop_setup_is_pending_not_ready(self):
        (self.root / dsv41.GRUB_FILE).parent.mkdir(parents=True)
        (self.root / dsv41.GRUB_FILE).write_text('GRUB_CMDLINE_LINUX_DEFAULT="quiet kho=off"\n')
        (self.root / dsv41.SYSCTL_FILE).parent.mkdir(parents=True)
        (self.root / dsv41.SYSCTL_FILE).write_text(dsv41.sysctl_text())
        (self.root / dsv41.BOOT_UNIT).parent.mkdir(parents=True)
        (self.root / dsv41.BOOT_UNIT).write_text("[Service]\n")
        write_sysctls(self.root)
        st = dsv41.host_state(self.root, default_target="multi-user.target", graphical_active=True)
        self.assertFalse(st["present"])
        self.assertTrue(st["pending_reboot"])
        self.assertIn("reboot", st["detail"])
        self.assertIn("desktop", st["detail"])

    def test_trusted_host_tuning_writes_only_the_expected_procfs_files(self):
        (self.root / "proc").mkdir()
        (self.root / "proc/meminfo").write_text("MemTotal: 128 GB\nMemAvailable: 110000000 kB\n")
        for name in ("drop_caches", "compact_memory"):
            path = self.root / "proc/sys/vm" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        with mock.patch.object(dsv41.subprocess, "run") as sync:
            said = dsv41.apply_host_tuning(self.root)
        sync.assert_called_once_with(["sync"], check=False, timeout=60)
        for key, value in dsv41.SETTINGS.items():
            self.assertEqual((self.root / "proc/sys" / Path(*key.split("."))).read_text().strip(), value)
        self.assertEqual((self.root / "proc/sys/vm/drop_caches").read_text(), "3\n")
        self.assertEqual((self.root / "proc/sys/vm/compact_memory").read_text(), "1\n")
        self.assertEqual((self.root / dsv41.SYSCTL_FILE).read_text(), dsv41.sysctl_text())
        self.assertIn("MemAvailable: 110000000 kB", said)

    def test_a_headless_attic_host_with_live_and_persistent_sysctls_is_ready(self):
        (self.root / "proc/cmdline").parent.mkdir(parents=True)
        (self.root / "proc/cmdline").write_text("quiet kho=off\n")
        write_sysctls(self.root)
        (self.root / dsv41.SYSCTL_FILE).parent.mkdir(parents=True)
        (self.root / dsv41.SYSCTL_FILE).write_text(dsv41.sysctl_text())
        make_attic(self.root)
        with mock.patch.object(dsv41.Path, "is_socket", return_value=True):
            st = dsv41.host_state(self.root, default_target="multi-user.target", graphical_active=False)
        self.assertTrue(st["present"], st)
        self.assertFalse(st["pending_reboot"])


class ProvisioningTests(Base):
    def test_one_click_desktop_install_stages_everything_for_the_next_boot(self):
        (self.root / dsv41.GRUB_FILE).parent.mkdir(parents=True)
        (self.root / dsv41.GRUB_FILE).write_text('GRUB_CMDLINE_LINUX_DEFAULT="quiet splash"\n')
        calls = []

        def fake_sh(cmd, **kwargs):
            calls.append(cmd)
            if cmd[0] == "sysctl":
                write_sysctls(self.root)
            return 0, ""

        def fake_systemctl(*args):
            if args[:1] == ("get-default",):
                return 0, "multi-user.target"
            if args[:3] == ("is-active", "--quiet", "graphical.target"):
                return 0, "active"       # the current desktop is still up until the reboot
            return 0, ""

        def fake_download(url, path, **kwargs):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text("pinned test fixture\n")

        job = Job("install:dsv41_host", None, ["run"])
        with mock.patch.object(installer_mod, "sh", fake_sh), \
                mock.patch.object(installer_mod.fetch, "download", fake_download), \
                mock.patch.object(dsv41, "_systemctl", fake_systemctl), \
                mock.patch.object(self.ins, "_install_dsv41_attic") as direct:
            self.ins._do_dsv41_host(job)
        direct.assert_not_called()
        self.assertIn(["systemctl", "set-default", "multi-user.target"], calls)
        self.assertIn("kho=off", (self.root / dsv41.GRUB_FILE).read_text())
        self.assertTrue((self.root / "etc/default/grub.spark-swapper-dsv41.bak").is_file())
        unit = (self.root / dsv41.BOOT_UNIT).read_text()
        self.assertIn("install.sh --from", unit)
        self.assertIn(installer_mod.ATTIC_TARBALL, unit)
        self.assertIn("WantedBy=multi-user.target", unit)
        self.assertTrue(dsv41.host_state(self.root, default_target="multi-user.target",
                                        graphical_active=True)["pending_reboot"])
        self.assertIn("Then press Switch", job.note)

    def test_already_headless_install_runs_attic_immediately(self):
        (self.root / "proc/cmdline").parent.mkdir(parents=True)
        (self.root / "proc/cmdline").write_text("quiet kho=off\n")
        (self.root / dsv41.GRUB_FILE).parent.mkdir(parents=True)
        (self.root / dsv41.GRUB_FILE).write_text('GRUB_CMDLINE_LINUX_DEFAULT="quiet kho=off"\n')

        def fake_sh(cmd, **kwargs):
            if cmd[0] == "sysctl":
                write_sysctls(self.root)
            return 0, ""

        def fake_systemctl(*args):
            if args[:1] == ("get-default",):
                return 0, "multi-user.target"
            if args[:3] == ("is-active", "--quiet", "graphical.target"):
                return 1, "inactive"
            return 0, ""

        def install(job, installer, tarball):
            make_attic(self.root)

        with mock.patch.object(installer_mod, "sh", fake_sh), \
                mock.patch.object(self.ins, "_download_dsv41_attic", return_value=("installer", "tarball")), \
                mock.patch.object(dsv41, "_systemctl", fake_systemctl), \
                mock.patch.object(dsv41.Path, "is_socket", return_value=True), \
                mock.patch.object(self.ins, "_check_dsv41_attic", return_value=(0, "all checks passed")), \
                mock.patch.object(self.ins, "_install_dsv41_attic", side_effect=install) as direct:
            self.ins._do_dsv41_host(Job("install:dsv41_host", None, ["run"]))
            self.assertTrue(self.ins._state_dsv41_host()["present"])
        direct.assert_called_once()

    def test_attics_display_probe_stages_reboot_even_when_systemd_looks_headless(self):
        # The install log's exact state: kho=off + multi-user.target, graphical.target inactive,
        # but spark-attic's more reliable probe still finds a live display.
        (self.root / "proc/cmdline").parent.mkdir(parents=True)
        (self.root / "proc/cmdline").write_text("quiet kho=off\n")
        (self.root / dsv41.GRUB_FILE).parent.mkdir(parents=True)
        (self.root / dsv41.GRUB_FILE).write_text('GRUB_CMDLINE_LINUX_DEFAULT="quiet kho=off"\n')

        def fake_sh(cmd, **kwargs):
            if cmd[0] == "sysctl":
                write_sysctls(self.root)
            return 0, ""

        def fake_systemctl(*args):
            if args[:1] == ("get-default",):
                return 0, "multi-user.target"
            if args[:3] == ("is-active", "--quiet", "graphical.target"):
                return 1, "inactive"
            return 0, ""

        job = Job("install:dsv41_host", None, ["run"])
        with mock.patch.object(installer_mod, "sh", fake_sh), \
                mock.patch.object(self.ins, "_download_dsv41_attic", return_value=("installer", "tarball")), \
                mock.patch.object(dsv41, "_systemctl", fake_systemctl), \
                mock.patch.object(self.ins, "_check_dsv41_attic", create=True,
                                  return_value=(1, "FAIL a display is in use: atticd lends nothing while one is")), \
                mock.patch.object(self.ins, "_install_dsv41_attic",
                                  side_effect=AssertionError("a display-busy direct install must not be attempted")):
            self.ins._do_dsv41_host(job)
        self.assertTrue((self.root / dsv41.BOOT_UNIT).is_file())
        self.assertIn("Then press Switch", job.note)
        self.assertTrue(dsv41.host_state(self.root, default_target="multi-user.target",
                                        graphical_active=False)["pending_reboot"])

    def test_attic_precheck_uses_the_installers_read_only_mode(self):
        with mock.patch.object(installer_mod, "sh", return_value=(0, "display idle")) as sh_mock:
            rc, out = self.ins._check_dsv41_attic(Job("install:dsv41_host", None, ["run"]),
                                                 Path("/checked/install.sh"), Path("/checked/attic.tar.gz"))
        self.assertEqual((rc, out), (0, "display idle"))
        sh_mock.assert_called_once_with(["bash", "/checked/install.sh", "--check", "--from",
                                         "/checked/attic.tar.gz", "--plain"], timeout=180)

    def test_attic_non_display_preflight_failure_is_not_hidden_by_a_reboot(self):
        (self.root / "proc/cmdline").parent.mkdir(parents=True)
        (self.root / "proc/cmdline").write_text("quiet kho=off\n")
        (self.root / dsv41.GRUB_FILE).parent.mkdir(parents=True)
        (self.root / dsv41.GRUB_FILE).write_text('GRUB_CMDLINE_LINUX_DEFAULT="quiet kho=off"\n')

        def fake_sh(cmd, **kwargs):
            if cmd[0] == "sysctl":
                write_sysctls(self.root)
            return 0, ""

        def fake_systemctl(*args):
            if args[:1] == ("get-default",):
                return 0, "multi-user.target"
            if args[:3] == ("is-active", "--quiet", "graphical.target"):
                return 1, "inactive"
            return 0, ""

        with mock.patch.object(installer_mod, "sh", fake_sh), \
                mock.patch.object(self.ins, "_download_dsv41_attic", return_value=("installer", "tarball")), \
                mock.patch.object(dsv41, "_systemctl", fake_systemctl), \
                mock.patch.object(self.ins, "_check_dsv41_attic",
                                  return_value=(1, "FAIL the artifact has no shim for this driver")), \
                mock.patch.object(self.ins, "_stage_dsv41_attic_boot") as stage:
            with self.assertRaisesRegex(installer_mod.InstallFailed, "preflight failed"):
                self.ins._do_dsv41_host(Job("install:dsv41_host", None, ["run"]))
        stage.assert_not_called()

    def test_model_install_continues_downloads_while_host_reboot_is_pending(self):
        job = Job("install:model:deepseek1214", None, ["requires", "fetch", "check"])
        seen = []
        self.ins.check = lambda action: {"present": action != "dsv41_host", "detail": "pending"}
        self.ins._do_dsv41_host = lambda j: (seen.append("host"), setattr(j, "note", "reboot"))
        for name in ("git", "run", "hf_snapshot"):
            setattr(self.ins, "_step_" + name, lambda j, m, s, name=name: seen.append(name))
        self.eng.install_state = lambda key, fresh=False: {"installed": True, "detail": ""}
        self.ins._do_model(job, "deepseek1214")
        self.assertEqual(seen, ["host", "git", "run", "hf_snapshot", "hf_snapshot", "run", "run"])
        self.assertEqual(job.note, "reboot")


class HttpsDependencyTests(Base):
    def test_model_install_provisions_the_https_front_for_the_keyless_server(self):
        job = Job("install:model:deepseek1214", None, ["requires", "fetch", "check"])
        seen = []
        self.ins.check = lambda action: {"present": action != "ssl", "detail": "missing"}
        self.ins._do_ssl = lambda j: seen.append("ssl")
        for name in ("git", "run", "hf_snapshot"):
            setattr(self.ins, "_step_" + name, lambda j, m, s: None)
        self.eng.install_state = lambda key, fresh=False: {"installed": True, "detail": ""}
        self.ins._do_model(job, "deepseek1214")
        self.assertIn("ssl", seen)


class EngineGateTests(Base):
    def setUp(self):
        super().setUp()
        self.m = self.eng.models["deepseek1214"]
        self.m["dir"] = str(self.tmp / "recipe")
        Path(self.m["dir"]).mkdir()
        (Path(self.m["dir"]) / "start.sh").write_text("#!/bin/bash\n")
        self.eng.install_state = lambda key, fresh=False: {"installed": True, "detail": ""}
        self.job = Job("deepseek1214", None, ["prepare"])

    def test_pending_reboot_is_refused_before_anything_stops(self):
        host = {"present": False, "pending_reboot": True, "detail": "staged"}
        with mock.patch.object(engine_mod.dsv41, "host_state", return_value=host), \
                mock.patch.object(self.eng, "stop_model") as stop:
            with self.assertRaisesRegex(SwapFailed, "Reboot.*current model has not been stopped"):
                self.eng.preflight("deepseek1214", self.job)
        stop.assert_not_called()

    def test_incomplete_host_names_the_one_button_repair(self):
        host = {"present": False, "pending_reboot": False, "detail": "missing spark-attic"}
        with mock.patch.object(engine_mod.dsv41, "host_state", return_value=host):
            with self.assertRaisesRegex(SwapFailed, "Install.*current model has not been stopped"):
                self.eng.preflight("deepseek1214", self.job)

    def test_verification_retries_a_transient_deepseek_503(self):
        prompts = []

        def fake_json(url, key=None, timeout=4, body=None):
            if url.endswith("/v1/models"):
                return {"data": [{"id": "deepseek-v4.1-flash-1214"}]}
            prompts.append(body)
            return {"choices": [{"message": {"content": "ready"}}]} if len(prompts) == 3 else None

        measured = {"tokens": 48, "decode": 50.0, "ttft": 0.2, "reply": "ready"}
        with mock.patch.object(engine_mod, "http_json", side_effect=fake_json), \
                mock.patch.object(self.eng, "front_state", return_value={"up": True, "enforces_key": True}), \
                mock.patch.object(self.eng, "measure", return_value=measured), \
                mock.patch.object(self.eng, "_save_measured"), \
                mock.patch.object(engine_mod.time, "sleep"):
            self.eng.verify("deepseek1214", self.job)
        self.assertEqual(len(prompts), 3, "two transient 503 responses, then the successful warmup")
        self.assertIn("memory-pressure", "\n".join(line for _, line in self.job.log))

    def test_ready_host_passes_and_launch_time_tuning_uses_trusted_root_code(self):
        host = {"present": True, "pending_reboot": False, "detail": "ready"}
        with mock.patch.object(engine_mod.dsv41, "host_state", return_value=host), \
                mock.patch.object(self.eng, "ensure_docker_group"), \
                mock.patch.object(self.eng, "front_state", return_value={"up": True, "enforces_key": True}), \
                mock.patch.object(engine_mod.dsv41, "apply_host_tuning", return_value="compacted") as tune:
            self.eng.preflight("deepseek1214", self.job)
            self.eng.tune_host("deepseek1214", self.job)
        tune.assert_called_once_with()
        self.assertIn("compacted", "\n".join(line for _, line in self.job.log))

    def test_legacy_llama_container_is_stopped_and_cannot_skip_the_tensorfold_load(self):
        legacy = "swapper-deepseek-v41-flash-1214"
        self.assertIn(legacy, self.m["legacy_containers"])
        job = Job("deepseek1214", "deepseek1214", ["prepare", "stop", "memory", "start", "verify", "openclaw"])
        self.eng._swap_lock.acquire()
        with mock.patch.object(self.eng, "preflight"), \
                mock.patch.object(self.eng, "running_containers", return_value={legacy}), \
                mock.patch.object(self.eng, "active_units", return_value=set()), \
                mock.patch.object(self.eng, "status", return_value={"active": "deepseek1214"}), \
                mock.patch.object(self.eng, "model_running", return_value=False), \
                mock.patch.object(self.eng, "stop_legacy_containers") as stop_legacy, \
                mock.patch.object(self.eng, "_media"), mock.patch.object(self.eng, "_voice"), \
                mock.patch.object(self.eng, "tune_host"), mock.patch.object(self.eng, "wait_memory"), \
                mock.patch.object(self.eng, "start_model") as start, mock.patch.object(self.eng, "verify"), \
                mock.patch.object(self.eng, "openclaw_installed", return_value=False):
            self.eng._run_swap(job)
        stop_legacy.assert_called_once_with("deepseek1214", job)
        start.assert_called_once_with("deepseek1214", job)
        self.assertEqual(job.state, "done")

    def test_legacy_container_stop_disables_restart_and_removes_it(self):
        calls = []
        with mock.patch.object(self.eng, "running_containers", return_value={"swapper-deepseek-v41-flash-1214"}), \
                mock.patch.object(engine_mod, "sh", side_effect=lambda cmd, **kw: calls.append(cmd) or (0, "")):
            self.eng.stop_legacy_containers("deepseek1214", self.job)
        self.assertEqual([c[:2] for c in calls], [["docker", "update"], ["docker", "stop"], ["docker", "rm"]])

    def test_switching_away_from_legacy_stops_it_as_the_running_source(self):
        legacy = "swapper-deepseek-v41-flash-1214"
        running = {legacy}
        self.assertTrue(self.eng.model_running("deepseek1214", running, set()))

        def fake_sh(cmd, **kwargs):
            if cmd[:2] == ["docker", "rm"]:
                running.clear()
            return 0, ""

        with mock.patch.object(self.eng, "running_containers", side_effect=lambda: set(running)), \
                mock.patch.object(self.eng, "active_units", return_value=set()), \
                mock.patch.object(engine_mod, "sh", side_effect=fake_sh) as sh_mock:
            self.eng.stop_model("deepseek1214", self.job)
        commands = [call.args[0] for call in sh_mock.call_args_list]
        self.assertIn(["bash", "./stop.sh"], commands)
        self.assertIn(["docker", "stop", "-t", "60", legacy], commands)
        self.assertIn(["docker", "rm", "-f", legacy], commands)
        self.assertFalse(self.eng.model_running("deepseek1214", running, set()))

    def test_failed_launch_time_tuning_is_not_ignored(self):
        with mock.patch.object(engine_mod.dsv41, "apply_host_tuning", side_effect=OSError("could not compact")):
            with self.assertRaisesRegex(SwapFailed, "host tuning failed"):
                self.eng.tune_host("deepseek1214", self.job)


if __name__ == "__main__":
    unittest.main()
