"""Tests for how releases are named: by the day they ship, YYYY.M.D, plus .N for another release that day
(2026.12.8, 2026.12.8.1). Installed copies compare versions to decide whether to update, the page shows the day a
version came out, and DEMO mode must offer a newer release (sparkctl's end-to-end test expects one).

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import engine  # noqa: E402
import updater  # noqa: E402

VERSION = (ROOT / "swapper" / "VERSION").read_text().strip()
RELEASES_2X = ("2.0.0", "2.0.1", "2.2.0", "2.3.0", "2.3.1", "2.4.0", "2.4.1", "2.5.0", "2.6.0", "2.7.0", "2.8.0")


def newer_2x(candidate: str | None, current: str | None) -> bool:
    """updater.newer as every release from 2.0.0 to 2.8.0 has it: three numbers, a fourth ignored. Those copies
    decide with it whether a dated release is newer than their own."""
    def parse_version(v):
        nums = re.findall(r"\d+", (v or "").lstrip("vV").split("-")[0].split("+")[0])[:3]
        nums += ["0"] * (3 - len(nums))
        return tuple(int(n) for n in nums)
    return bool(candidate) and parse_version(candidate) > parse_version(current)


class FakeEngine:
    """What Updater needs from the engine: its version and the state file."""
    def __init__(self, version: str, state_dir: Path):
        self.version = version
        self.state_dir = state_dir
        self.cfg: dict = {}
        self.windows_edition = False
        self.job = None
        self._state: dict = {}

    def load_state(self) -> dict:
        return json.loads(json.dumps(self._state))

    def update_state(self, key, fn):
        self._state[key] = fn(self._state.get(key))


class VersionTests(unittest.TestCase):
    def test_versions_parse_into_three_or_four_numbers(self):
        cases = {"2.8.0": (2, 8, 0), "v2.10.3": (2, 10, 3), "2.1": (2, 1, 0), "2.0.0-rc1": (2, 0, 0), "": (0, 0, 0),
                 None: (0, 0, 0), "2026.12.8": (2026, 12, 8), "v2026.12.8": (2026, 12, 8),
                 "2026.12.8.1": (2026, 12, 8, 1), "2026.12.8.12": (2026, 12, 8, 12),
                 "2026.12.8.0": (2026, 12, 8),            # the same release as 2026.12.8
                 "2026.12.8.1.7": (2026, 12, 8, 1),       # a fifth number doesn't count
                 "2026.12.8.2-rc1": (2026, 12, 8, 2), "2026.12.8.1+abc": (2026, 12, 8, 1)}
        for v, want in cases.items():
            self.assertEqual(updater.parse_version(v), want, v)

    def test_each_release_is_newer_than_the_ones_before(self):
        chain = ["2.0.0", "2.7.0", "2.8.0", "2026.12.8", "2026.12.8.1", "2026.12.8.2", "2026.12.9", "2026.12.10",
                 "2026.12.31.4", "2027.1.1"]
        for i, old in enumerate(chain):
            self.assertFalse(updater.newer(old, old), old)
            for new in chain[i + 1:]:
                self.assertTrue(updater.newer(new, old), f"{new} after {old}")
                self.assertFalse(updater.newer(old, new), f"{old} isn't after {new}")
        self.assertTrue(updater.newer("2026.12.10", "2026.12.9.3"), "numbers, not text: the 10th is after the 9th")
        self.assertTrue(updater.newer("2026.12.8.10", "2026.12.8.9"))
        self.assertFalse(updater.newer("2.9.0", "2026.12.8"), "a numbered release can't follow a dated one")
        self.assertFalse(updater.newer("2026.12.8.0", "2026.12.8"), "the same release")
        self.assertFalse(updater.newer(None, "2026.12.8"))
        self.assertFalse(updater.newer("", "2026.12.8"))

    def test_copies_up_to_2_8_0_update_to_dated_releases(self):
        for old in RELEASES_2X:
            for new in (VERSION, "2026.12.8", "2026.12.8.1", "2026.12.9", "2027.1.1"):
                self.assertTrue(newer_2x(new, old), f"a {old} copy must see {new} as newer")
        # Why the fourth number had to come with the first dated release: the old comparison can't tell a second
        # release that day from the first, so a 2026.12.8 copy with it would never get 2026.12.8.1.
        self.assertFalse(newer_2x("2026.12.8.1", "2026.12.8"))
        self.assertTrue(updater.newer("2026.12.8.1", "2026.12.8"))
        # Where both look at three numbers, they agree.
        pairs = [(a, b) for a in RELEASES_2X + ("2026.12.8", "2026.12.9") for b in RELEASES_2X + ("2026.12.8",)]
        for a, b in pairs:
            self.assertEqual(updater.newer(a, b), newer_2x(a, b), (a, b))

    def test_the_release_date_is_read_from_the_version(self):
        for v, day in (("2026.12.8", "2026-12-08"), ("2026.12.8.1", "2026-12-08"), ("2026.12.8.12", "2026-12-08"),
                       ("v2027.1.5", "2027-01-05"), ("2028.2.29", "2028-02-29"), (" 2026.12.8\n", "2026-12-08")):
            self.assertEqual(updater.release_date(v), day, v)
        for v in ("2.8.0", "0.0.1", "0.0.0", "1999.12.31", "2026.13.1", "2026.0.1", "2026.2.30", "2026.12.0",
                  "2026.12", "2026", "2026-12-08", "2026.12.8-rc1", "20260.1.1", "", None):
            self.assertIsNone(updater.release_date(v), v)

    def test_this_release_is_named_by_its_date(self):
        # release.yml takes one spelling per version: no leading zeros and no ".0".
        self.assertRegex(VERSION, r"^[1-9][0-9]*\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(\.[1-9][0-9]?)?$")
        self.assertIsNotNone(updater.release_date(VERSION), f"swapper/VERSION {VERSION} isn't a date (YYYY.M.D)")
        self.assertEqual(engine.app_version(), VERSION)
        self.assertTrue(updater.newer(VERSION, "2.8.0"))
        self.assertTrue(newer_2x(VERSION, "2.8.0"), "copies on 2.8.0 must update to it")

    def test_the_msi_version_sorts_like_the_releases(self):
        """Windows Installer versions stop at 255.255.65535, so build-msi.ps1 stamps a dated release's MSI with
        (YYYY-2000).M.(D*100+N) (`build-msi.ps1 -SelfTest` checks its PowerShell). Windows Installer upgrades by those
        three numbers: they must rise with every release, fit, and stay above 2.8.0, the MSI they replace."""
        def msi(v):
            y, m, d, n = (updater.parse_version(v) + (0,))[:4]
            return (y - 2000, m, d * 100 + n)
        releases = []
        day = date(2026, 12, 8)
        while day <= date(2030, 12, 31):
            base = f"{day.year}.{day.month}.{day.day}"
            releases += [base, f"{base}.1", f"{base}.2", f"{base}.99"]
            day += timedelta(days=1)
        self.assertEqual(sorted(releases, key=updater.parse_version), releases, "versions sort by date")
        last = (2, 8, 0)
        for v in releases:
            self.assertLess(last, msi(v), v)
            self.assertTrue(msi(v)[0] <= 255 and msi(v)[1] <= 255 and msi(v)[2] <= 65535, v)
            last = msi(v)
        self.assertEqual((msi("2026.12.8"), msi("2026.12.8.1"), msi("2255.12.31.99")),
                         ((26, 12, 800), (26, 12, 801), (255, 12, 3199)))


class DemoUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="swapper-version-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_the_demo_release_is_newer_whatever_the_version(self):
        for cur, want in (("2026.12.8", "2026.12.8.1"), ("2026.12.8.1", "2026.12.8.2"), ("2027.1.31", "2027.1.31.1"),
                          ("2.8.0", "2.9.0"), ("0.0.0", "0.1.0"), (VERSION, updater.demo_release(VERSION))):
            self.assertEqual(updater.demo_release(cur), want, cur)
            self.assertTrue(updater.newer(want, cur), cur)

    def test_a_demo_check_offers_it(self):
        eng = FakeEngine(VERSION, self.tmp)
        upd = updater.Updater(eng)
        with mock.patch.object(updater, "DEMO", True):
            info = upd.check()
        self.assertTrue(info["available"], "sparkctl's end-to-end test asks to install it")
        self.assertEqual((info["current"], info["latest"]), (VERSION, updater.demo_release(VERSION)))
        self.assertEqual(info["released"], updater.release_date(VERSION))

    def test_updates_say_when_this_version_came_out(self):
        upd = updater.Updater(FakeEngine("2026.12.8.1", self.tmp))
        self.assertEqual((upd.released, upd.info()["released"]), ("2026-12-08", "2026-12-08"))
        upd.engine.version = "2.8.0"
        self.assertIsNone(upd.info()["released"], "a numbered version has no date to show")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class PageTests(unittest.TestCase):
    """The page server in DEMO mode, as sparkctl's end-to-end test runs it."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="swapper-version-page-"))
        cls.port = free_port()
        env = {**os.environ, "SWAPPER_DEMO": "1", "SWAPPER_DEMO_HTTP": "1", "SWAPPER_BIND": "127.0.0.1",
               "SWAPPER_PORT": str(cls.port), "SWAPPER_CONF": str(cls.tmp / "conf"),
               "SWAPPER_STATE": str(cls.tmp / "state")}
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "swapper" / "app.py")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = f"http://127.0.0.1:{cls.port}"
        for _ in range(200):
            try:
                urllib.request.urlopen(cls.base + "/api/session", timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def call(self, path, body=None, cookie=None):
        h = {"X-Swapper": "1", "Content-Type": "application/json", **({"Cookie": cookie} if cookie else {})}
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None,
                                     headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}"), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}"), e.headers

    def test_the_page_shows_the_version_and_the_day_it_came_out(self):
        code, s, _ = self.call("/api/session")
        self.assertEqual(code, 200)
        self.assertEqual(s["version"], VERSION, "exactly swapper/VERSION: deploy/update.sh compares it as text")
        self.assertEqual(s["released"], updater.release_date(VERSION))
        self.assertIsNotNone(s["released"])
        code, _, headers = self.call("/api/login", {"username": "admin", "password": "admin"})
        self.assertEqual(code, 200)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        code, info, _ = self.call("/api/updates", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertEqual((info["current"], info["released"]), (VERSION, s["released"]))
        code, info, _ = self.call("/api/updates/check", {}, cookie=cookie)
        self.assertEqual(code, 200)
        self.assertTrue(info["available"])
        self.assertEqual(info["latest"], updater.demo_release(VERSION))
        self.assertEqual(info["released"], s["released"])


if __name__ == "__main__":
    unittest.main()
