"""Tests for the Windows edition (AMD Strix Halo PCs): its platform layer, the process runner that stands in for
systemd, its catalog and engine, the MSI updater and the page server.

They run on Linux too (CI): the Windows-only calls (registry, kernel32) only happen on Windows, and the edition is
switched on per test with winplat.IS_WINDOWS, or SWAPPER_EDITION=windows for the page server (a subprocess).

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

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
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import fetch  # noqa: E402
import procs  # noqa: E402
import storage  # noqa: E402
import updater  # noqa: E402
import winplat  # noqa: E402
from engine import Engine  # noqa: E402

GIB = 2 ** 30
SLEEPER = [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(120)"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def end(pid: int):
    """Clean up a test's sleeper, if it's still that sleeper (never a pid reused by something else)."""
    if winplat.same_exe(winplat.process_image(pid), sys.executable):
        winplat.terminate(pid)


def wait_for(cond, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.1)
    return False


class TempDir(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="swapper-win-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ─────────────────────────────── the platform layer ───────────────────────────────

STRIX = {"name": "AMD Radeon(TM) 8060S Graphics", "pci": r"PCI\VEN_1002&DEV_1586&SUBSYS_00000000",
         "driver": "32.0.21025.1024", "provider": "Advanced Micro Devices, Inc.", "dedicated_bytes": 96 * GIB}
BASIC = {"name": "Microsoft Basic Display Adapter", "pci": "", "driver": "", "provider": "Microsoft",
         "dedicated_bytes": 0}
RX6800 = {"name": "AMD Radeon RX 6800 XT", "pci": r"PCI\VEN_1002&DEV_73BF", "driver": "32.0.21025.1024",
          "provider": "Advanced Micro Devices, Inc.", "dedicated_bytes": 16 * GIB}


class WinplatTests(unittest.TestCase):
    def test_a_strix_halo_is_known_by_its_cpu_or_its_gpu(self):
        self.assertEqual(winplat.is_strix_halo("AMD RYZEN AI MAX+ 395 w/ Radeon 8060S", []),
                         (True, "AMD RYZEN AI MAX+ 395 w/ Radeon 8060S"))
        self.assertEqual(winplat.is_strix_halo("", [BASIC, STRIX]), (True, STRIX["name"]))
        ok, what = winplat.is_strix_halo("AMD Ryzen 7 5800 8-Core Processor", [RX6800])
        self.assertFalse(ok)
        self.assertEqual(what, "AMD Ryzen 7 5800 8-Core Processor")
        self.assertEqual(winplat.amd_adapter([BASIC, RX6800, STRIX])["name"], STRIX["name"], "the 8060S first")
        self.assertEqual(winplat.amd_adapter([BASIC, RX6800])["name"], RX6800["name"])
        self.assertIsNone(winplat.amd_adapter([BASIC]))

    def test_the_gpu_may_use_its_dedicated_memory_and_half_of_windows(self):
        # 96 GB of Variable Graphics Memory on a 128 GB Strix Halo leaves Windows 32 GB, half of which it lends the GPU
        gpu = winplat.gpu_memory(STRIX, {"total": 32 * GIB, "available": 20 * GIB})
        self.assertEqual((gpu["vram_gib"], gpu["shared_gib"], gpu["total_gib"]), (96.0, 16.0, 112.0))
        self.assertEqual(gpu["adapter"], STRIX["name"])
        self.assertIsNone(winplat.gpu_memory(STRIX, None) if not winplat.ON_WINDOWS else None)
        # the registry keeps qwMemorySize as a QWORD, sometimes as 8 raw bytes
        self.assertEqual(winplat._as_int((96 * GIB).to_bytes(8, "little")), 96 * GIB)
        self.assertEqual(winplat._as_int(512 * 2 ** 20), 512 * 2 ** 20)
        self.assertEqual(winplat._as_int("junk"), 0)

    def test_the_app_lives_in_local_app_data_unless_moved(self):
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": r"C:\Users\pat\AppData\Local"}, clear=False):
            os.environ.pop("SWAPPER_HOME", None)
            self.assertEqual(winplat.app_home(), Path(r"C:\Users\pat\AppData\Local") / "Spark Swapper")
        with mock.patch.dict(os.environ, {"SWAPPER_HOME": "/srv/swapper"}):
            self.assertEqual(winplat.app_home(), Path("/srv/swapper"))

    @unittest.skipIf(winplat.ON_WINDOWS, "off Windows only")
    def test_off_windows_the_windows_calls_answer_nothing(self):
        self.assertEqual(winplat.display_adapters(), [])
        self.assertEqual(winplat.cpu_name(), "")
        self.assertIsNone(winplat.memory_status())
        self.assertEqual(winplat.meminfo()["total"], 0.0)
        winplat.message_box("no desktop here")   # does nothing, raises nothing

    def test_a_process_is_known_by_its_pid_and_executable(self):
        self.assertTrue(winplat.same_exe(winplat.process_image(os.getpid()), sys.executable))
        self.assertIsNone(winplat.process_image(0))
        self.assertIsNone(winplat.process_image(-5))
        self.assertIsNone(winplat.process_image("12"))
        self.assertFalse(winplat.terminate(0))
        self.assertFalse(winplat.same_exe(None, sys.executable))


class ProcessRunnerTests(TempDir):
    def test_a_started_server_is_found_again_and_stopped(self):
        runner = procs.ProcessRunner(self.tmp)
        unit = "swapper-llama-test"
        pid = runner.start(unit, SLEEPER)
        try:
            self.assertEqual(runner.active(), {unit})
            self.assertEqual(runner.pid(unit), pid)
            self.assertTrue(wait_for(lambda: "ready" in runner.log_lines(unit)), runner.log_lines(unit))
            # a restarted Spark Swapper finds it in processes.json
            again = procs.ProcessRunner(self.tmp)
            self.assertEqual(again.active(), {unit})
            self.assertTrue(again.stop(unit, timeout=20))
            self.assertEqual(again.active(), set())
            # Linux shows an exiting process for a moment (no executable any more, not yet a zombie)
            self.assertTrue(wait_for(lambda: winplat.process_image(pid) is None), winplat.process_image(pid))
            self.assertEqual(json.loads((self.tmp / "processes.json").read_text()), {})
        finally:
            end(pid)

    def test_a_pid_that_runs_another_program_now_is_left_alone(self):
        # Windows reuses pids: a record whose pid now runs something else (here: this test) must never be ended
        (self.tmp / "processes.json").write_text(json.dumps(
            {"swapper-llama-gone": {"pid": os.getpid(), "exe": str(self.tmp / "llama-server.exe"), "started": 1}}))
        runner = procs.ProcessRunner(self.tmp)
        self.assertEqual(runner.active(), set())
        self.assertEqual(json.loads((self.tmp / "processes.json").read_text()), {}, "the stale record is dropped")
        self.assertTrue(runner.stop("swapper-llama-gone"))
        self.assertIsNotNone(winplat.process_image(os.getpid()), "and this process is still here")

    def test_starting_a_unit_again_replaces_its_process(self):
        runner = procs.ProcessRunner(self.tmp)
        first = runner.start("u", SLEEPER)
        second = runner.start("u", SLEEPER)
        try:
            self.assertNotEqual(first, second)
            self.assertTrue(wait_for(lambda: winplat.process_image(first) is None))
            self.assertEqual(runner.pid("u"), second)
        finally:
            runner.stop("u")
            end(first)


# ─────────────────────────────── the engine, as the Windows edition ───────────────────────────────

def windows_site(tmp: Path, **extra) -> dict:
    """What app.py writes on the Windows edition's first start (_windows_site)."""
    base = {"api_port": free_port(), "api_key": "sk-local-test", "public_host": "127.0.0.1", "boot_autostart": True,
            "platform": "auto", "hidden_models": [], "runtime_dir": str(tmp / "runtime"),
            "openclaw": {"enabled": False, "user": "pat", "home": str(tmp / "home"), "bin": "", "unit": ""},
            "credential_sources": [], "models": {}}
    base.update(extra)
    return base


class WindowsEdition(TempDir):
    def setUp(self):
        super().setUp()
        self._was = winplat.IS_WINDOWS
        winplat.IS_WINDOWS = True
        os.environ.pop("SWAPPER_PLATFORM", None)

    def tearDown(self):
        winplat.IS_WINDOWS = self._was
        super().tearDown()

    def make(self, **extra) -> Engine:
        cfg = self.tmp / "config" / "models.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps(windows_site(self.tmp, **extra)))
        return Engine(cfg, self.tmp / "state", catalog_path=ROOT / "swapper" / "catalog.json", conf_dir=cfg.parent)


class WindowsEngineTests(WindowsEdition):
    def test_it_offers_the_strix_halo_llama_cpp_cards_only(self):
        eng = self.make()
        self.assertEqual(eng.platform, "amd-strix-halo", "whatever the PC: llama.cpp on Vulkan")
        self.assertTrue(eng.windows_edition)
        self.assertEqual(eng.llama_runner, "process")
        self.assertIn("haloqwen4", eng.models)
        self.assertEqual({m["kind"] for m in eng.models.values()}, {"llamacpp"})
        self.assertEqual({v["kind"] for v in eng.cfg["voices"].values()}, {"builtin", "hf-transducer"},
                         "no speech NIM (a container); a downloaded recognizer comes as plain files")
        self.assertIn("parakeet-v3", eng.cfg["voices"])
        kinds = {"kokoro": {"kind": "builtin"}, "magpie": {"kind": "nim"}, "parakeet-v3": {"kind": "hf-transducer"}}
        self.assertEqual(set(eng._for_edition({**eng.cfg, "voices": kinds})["voices"]), {"kokoro", "parakeet-v3"})
        self.assertEqual(set(eng.cfg["profiles"]), {"llamacpp-gguf"}, "Add from Hugging Face: GGUFs only")
        self.assertEqual(eng.runtime_dir, self.tmp / "runtime")
        self.assertFalse(eng.openclaw_in_use())

    def test_a_downloaded_recognizer_is_plain_files_in_a_rooted_folder(self):
        import installer as installer_mod
        eng = self.make()
        eng.status = lambda fresh=False: {"active": None, "loading": None}
        repo = eng.cfg["voices"]["parakeet-v3"]["repo_id"]
        files = ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt")

        def download(url, dest, size=None, **kw):
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(b"x" * size)
        ins = installer_mod.Installer(eng)
        with mock.patch.object(fetch, "hf_listing", return_value={f: {"size": 4, "sha256": None} for f in files}), \
                mock.patch.object(fetch, "download", side_effect=download):
            job = eng.voice.begin_install(ins, "parakeet-v3")
            self.assertTrue(wait_for(lambda: job.state != "running"))
        self.assertEqual(job.state, "done", job.error)
        hear = eng.voice.for_vision()["hear"]
        self.assertEqual((hear["kind"], hear["ready"]), ("sherpa-transducer", True))
        folder = Path(hear["folder"])
        self.assertTrue(folder.is_absolute(), "Vision Server refuses a relative folder")
        self.assertEqual(folder, self.tmp / "runtime" / "models" / repo)
        for f in files:
            self.assertTrue((folder / f).is_file() and not (folder / f).is_symlink(), f)
        self.assertFalse(eng.hf_hub().exists(), "nothing in the Hugging Face cache")
        job = eng.voice.begin_remove(ins, "parakeet-v3")
        self.assertTrue(wait_for(lambda: job.state != "running"))
        self.assertEqual(job.state, "done", job.error)
        self.assertFalse(folder.exists())
        self.assertEqual(eng.voice.for_vision()["hear"]["kind"], "builtin", "Vision Server hears with its own again")

    def test_the_model_api_is_this_pcs_own(self):
        eng = self.make()
        port = eng.api_port
        info = eng.connect_info(self.tmp / "no.crt", 8999)
        self.assertEqual(info["edition"], "windows")
        self.assertEqual(info["swapper_url"], "http://127.0.0.1:8999")
        self.assertEqual(info["api_base"], f"http://127.0.0.1:{port}/v1")
        self.assertIsNone(info["fingerprint"], "plain HTTP on 127.0.0.1: no certificate to pin")
        self.assertEqual(info["api_key"], "sk-local-test")
        creds = eng.credentials()
        self.assertTrue(creds["windows"])
        self.assertEqual(creds["api"]["base_url"], f"http://127.0.0.1:{port}/v1")
        front = eng.front_state()
        self.assertEqual((front["up"], front["local"], front["port"], front["enforces_key"]), (False, True, port, True))

    def test_the_qwen4_card_runs_each_quantization_window_and_mtp_choice(self):
        eng = self.make()
        exe = self.tmp / "runtime" / "llama.cpp" / "b12966-mix-e49c75f" / "llama-server.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        eng.save_state(llamacpp={"bin": str(exe), "tag": "b12966-mix-e49c75f"})
        eng._mtp_cache[str(exe)] = True
        base = dict(eng.models["haloqwen4"])
        quants = {None: ("UD-Q5_K_M", 36), "q4": ("UD-Q4_K_XL", 34), "q6": ("UD-Q6_K", 38), "q8": ("UD-Q8_K_XL", 49)}
        self.assertEqual({b["name"] for b in eng.status()["models"]["haloqwen4"]["builds"]}, {"q4", "q5", "q6", "q8"})
        for build, (quant, gpu) in quants.items():
            for tokens, more in ((131072, 0), (262144, 3), (524288, 8), (1048576, 19)):
                for mtp in (True, False):
                    m = eng.preview("haloqwen4", tokens, {"mtp": mtp}, build=build)
                    eng.models["haloqwen4"] = m
                    argv = eng.llama_argv("haloqwen4")
                    what = f"{quant} {tokens} mtp={mtp}"
                    self.assertTrue(Path(argv[argv.index("--model") + 1]).as_posix().endswith(
                        f"unsloth/Qwen4-35B-A3B-GGUF/{quant}/Qwen4-35B-A3B-{quant}-00001-of-00002.gguf"), what)
                    self.assertEqual(argv[argv.index("--ctx-size") + 1], str(tokens), what)
                    self.assertEqual("--spec-type" in argv, mtp, what)
                    self.assertNotIn("{{", " ".join(argv), what)
                    self.assertEqual(argv[argv.index("--host") + 1], "127.0.0.1")
                    self.assertEqual(argv[argv.index("--api-key") + 1], "sk-local-test")
                    self.assertEqual(m["gpu_gib"], gpu + more, what)
                    self.assertEqual({f["path"].split("/")[0] for f in m["files"]}, {quant, "mmproj-BF16.gguf"})
                    self.assertEqual(m["model_file"], f"unsloth/Qwen4-35B-A3B-GGUF/{m['files'][0]['path']}")
        eng.models["haloqwen4"] = base

    def test_stopping_the_model_keeps_it_stopped(self):
        eng = self.make()
        unit = eng.models["haloqwen4"]["unit"]
        pid = eng.procs.start(unit, SLEEPER)
        try:
            eng.save_state(desired="haloqwen4")
            self.assertEqual(eng.status(fresh=True)["loading"], "haloqwen4", "running, not answering yet")
            self.assertEqual(eng.stop_serving(), eng.models["haloqwen4"]["title"])
            self.assertEqual(eng.procs.active(), set())
            self.assertIsNone(winplat.process_image(pid))
            self.assertIsNone(eng.load_state()["desired"], "not brought back when Spark Swapper next starts")
            with self.assertRaisesRegex(ValueError, "No model is running"):
                eng.stop_serving()
        finally:
            end(pid)

    def test_storage_has_no_docker_on_windows(self):
        eng = self.make()
        st = storage.Storage(eng)
        labels = {r["label"] for d in st.disks() for r in d["roles"]}
        self.assertNotIn("Docker images", labels)
        self.assertIn("Swapper downloads (GGUF files, llama.cpp)", labels)
        with mock.patch.object(storage, "sh", side_effect=AssertionError("no docker on Windows")):
            self.assertEqual(st.docker_images(), [])
            self.assertEqual(st.docker_usage(), {})
            self.assertEqual(st.container_images(), {})
            self.assertIsNone(st.docker_root())

    def test_llama_cpp_comes_as_the_windows_vulkan_zip(self):
        import installer as installer_mod
        eng = self.make()
        ins = installer_mod.Installer(eng)
        self.assertEqual(ins.infra_actions, ["vulkan", "llamacpp", "gpumem"])
        release = {"tag_name": "b12966-mix-e49c75f", "assets": [
            {"name": "app-b12966-mix-e49c75f-linux-x64-vulkan.tar.gz", "browser_download_url": "https://x/l"},
            {"name": "app-b12966-mix-e49c75f-windows-x64-vulkan.zip", "browser_download_url": "https://x/w",
             "size": 10},
            {"name": "llama-prebuilt-sha256.json", "browser_download_url": "https://x/sums"}]}
        got = {}

        def download(url, dest, **kw):
            got["url"] = url
            raise fetch.FetchError("stop here")
        with mock.patch.object(fetch, "machine", return_value="x64"), \
                mock.patch.object(fetch, "gh_latest_release", return_value=release), \
                mock.patch.object(fetch, "get_json", return_value={"artifacts": {
                    "app-b12966-mix-e49c75f-windows-x64-vulkan.zip": {"sha256": "ab" * 32}}}), \
                mock.patch.object(fetch, "download", side_effect=download):
            job = mock.Mock()
            with self.assertRaisesRegex(fetch.FetchError, "stop here"):
                ins._do_llamacpp(job)
        self.assertEqual(got["url"], "https://x/w")


class WindowsFetchTests(TempDir):
    def test_zip_archives_unpack_and_refuse_paths_outside(self):
        good = self.tmp / "llama.zip"
        with zipfile.ZipFile(good, "w") as zf:
            zf.writestr("llama-server.exe", b"MZ")
            zf.writestr("ggml-vulkan.dll", b"MZ")
        fetch.safe_extract(good, self.tmp / "out")
        self.assertEqual((self.tmp / "out" / "llama-server.exe").read_bytes(), b"MZ")
        for name in ("../evil.txt", "/abs.txt", "dir/../../evil2.txt"):
            bad = self.tmp / "bad.zip"
            with zipfile.ZipFile(bad, "w") as zf:
                zf.writestr(name, b"x")
            with self.assertRaises(fetch.FetchError, msg=name):
                fetch.safe_extract(bad, self.tmp / "out2")
        self.assertFalse((self.tmp / "evil.txt").exists())
        self.assertFalse((self.tmp / "evil2.txt").exists())


# ─────────────────────────────── updates: the MSI ───────────────────────────────

class WindowsUpdaterTests(WindowsEdition):
    def test_the_windows_edition_updates_from_the_release_msi(self):
        eng = self.make()
        upd = updater.Updater(eng)
        self.assertEqual(upd.package_name("2.8.0"), "SparkSwapper-2.8.0-win-x64.msi")
        rel = {"tag_name": "v9999.12.31", "html_url": "https://github.com/x/y/releases/v9999.12.31", "body": "notes",
               "assets": [{"name": "spark-swapper-9999.12.31.tar.gz", "browser_download_url": "https://x/tgz",
                           "size": 1},
                          {"name": "SparkSwapper-9999.12.31-win-x64.msi", "browser_download_url": "https://x/msi",
                           "size": 2},
                          {"name": "SHA256SUMS", "browser_download_url": "https://x/sums"}]}
        with mock.patch.object(updater.fetch, "gh_latest_release", return_value=rel):
            info = upd.check()
        self.assertTrue(info["available"])
        asset = eng.load_state()["updates"]["asset"]
        self.assertEqual((asset["url"], asset["size"], asset["sums"]), ("https://x/msi", 2, "https://x/sums"))
        with mock.patch.object(winplat, "ON_WINDOWS", True):
            ok, why = upd.can_install()
        self.assertFalse(ok, "a checkout isn't the MSI's install folder")
        self.assertIn("win-x64.msi", why)
        with mock.patch.object(winplat, "ON_WINDOWS", False):
            ok, why = upd.can_install()
        self.assertFalse(ok)
        self.assertIn("on Windows only", why)

    def test_the_linux_edition_still_takes_the_tarball(self):
        winplat.IS_WINDOWS = False
        eng = self.make()
        self.assertEqual(updater.Updater(eng).package_name("2.8.0"), "spark-swapper-2.8.0.tar.gz")

    def test_the_update_script_installs_quietly_and_reports_back(self):
        ps = updater.WIN_UPDATE_PS1
        for want in ("'/qn'", "'/norestart'", "SPARKSWAPPER_UPDATE=1", "update-result", "Invoke-WebRequest",
                     "[IO.File]::WriteAllText", "Stop-Process -Id $AppPid"):
            self.assertIn(want.replace("update-result", "$Result"), ps)
        self.assertNotIn("{{", ps)


# ─────────────────────────────── the page server ───────────────────────────────

class WindowsPageTests(unittest.TestCase):
    """app.py as the Windows edition: plain HTTP on 127.0.0.1, its own config on the first start, one at a time."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="swapper-win-page-"))
        cls.port = free_port()
        cls.env = {**os.environ, "SWAPPER_EDITION": "windows", "SWAPPER_HOME": str(cls.tmp),
                   "SWAPPER_PORT": str(cls.port)}
        for k in ("SWAPPER_DEMO", "SWAPPER_CONF", "SWAPPER_STATE", "SWAPPER_BIND", "SWAPPER_PLATFORM",
                  "SWAPPER_RUNTIME"):
            cls.env.pop(k, None)
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "swapper" / "app.py")], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = f"http://127.0.0.1:{cls.port}"
        wait_for(lambda: cls._up(), 30)

    @classmethod
    def _up(cls) -> bool:
        try:
            urllib.request.urlopen(cls.base + "/api/session", timeout=1).close()
            return True
        except OSError:
            return False

    @classmethod
    def tearDownClass(cls):
        if cls.proc.poll() is None:
            cls.proc.terminate()
            cls.proc.wait(timeout=10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def call(self, path, body=None, cookie=None):
        h = {"X-Swapper": "1", "Content-Type": "application/json"}
        if cookie:
            h["Cookie"] = cookie
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None,
                                     headers=h)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read() or b"{}"), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}"), e.headers

    def test_1_it_serves_this_pc_over_plain_http_with_a_config_of_its_own(self):
        code, s, _ = self.call("/api/session")
        self.assertEqual(code, 200)
        self.assertEqual((s["edition"], s["platform"], s["setup_needed"]), ("windows", "amd-strix-halo", True))
        site = json.loads((self.tmp / "config" / "models.json").read_text(encoding="utf-8"))
        self.assertTrue(site["api_key"].startswith("sk-local-") and len(site["api_key"]) > 30,
                        "a key of its own: any web page could reach 127.0.0.1 with a known one")
        self.assertIs(site["openclaw"]["enabled"], False)
        self.assertEqual(Path(site["runtime_dir"]), self.tmp / "runtime")
        self.assertTrue((self.tmp / "state" / "logs").is_dir())

    def test_2_the_admin_signs_in_with_a_cookie_for_http(self):
        code, _, headers = self.call("/api/setup", {"username": "admin", "password": "correct horse"})
        self.assertEqual(code, 200)
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Secure", cookie, "a Secure cookie isn't kept over plain HTTP")
        type(self).cookie = cookie.split(";", 1)[0]
        code, info, _ = self.call("/api/connect", cookie=self.cookie)
        self.assertEqual(code, 200)
        self.assertEqual(info["swapper_url"], f"http://127.0.0.1:{self.port}")
        self.assertTrue(info["api_base"].startswith("http://127.0.0.1:"))
        code, st, _ = self.call("/api/status", cookie=self.cookie)
        self.assertEqual(code, 200)
        self.assertEqual({m["kind"] for m in st["models"].values()}, {"llamacpp"})
        code, err, _ = self.call("/api/stop", {}, cookie=self.cookie)
        self.assertEqual((code, err["error"]), (409, "No model is running."))
        code, test, _ = self.call("/api/connect/test", cookie=self.cookie)
        self.assertEqual((code, test["local"]), (200, True), "llama-server itself, on 127.0.0.1")

    def test_3_a_second_start_leaves_the_running_one_alone(self):
        p = subprocess.run([sys.executable, str(ROOT / "swapper" / "app.py")], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.call("/api/session")[0], 200)

    def test_4_quit_ends_it(self):
        code, _, _ = self.call("/api/quit", {}, cookie=getattr(self, "cookie", None))
        self.assertEqual(code, 200)
        self.assertEqual(self.proc.wait(timeout=15), 0)


class StopModelsTests(TempDir):
    def test_the_uninstaller_stops_the_models_it_started(self):
        runner = procs.ProcessRunner(self.tmp / "state")
        pid = runner.start("swapper-llama-haloqwen4", SLEEPER)
        try:
            env = {**os.environ, "SWAPPER_EDITION": "windows", "SWAPPER_HOME": str(self.tmp)}
            env.pop("SWAPPER_STATE", None)
            p = subprocess.run([sys.executable, str(ROOT / "swapper" / "app.py"), "--stop-models"], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(wait_for(lambda: winplat.process_image(pid) is None))
            self.assertEqual(runner.active(), set())
        finally:
            end(pid)


if __name__ == "__main__":
    unittest.main()
