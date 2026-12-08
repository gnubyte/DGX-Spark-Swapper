"""Request lengths the page server must not wait on (2026.12.8).

A Content-Length that isn't a plain count of bytes ("-1", "abc", "1_0") used to reach int() and then rfile.read(), and
read(-1) reads until the client hangs up: past the 64 KB limit on a request body (32 MB for a picture to start a video
from), before anyone has signed in. Now such a body is never read. The request gets an empty one, and the one route that
needs a body, POST /api/media/generate, answers 400.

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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ANSWER_WITHIN = 5.0      # seconds; the handler's own socket timeout is 30, so a server still reading would miss this


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RequestLengthTests(unittest.TestCase):
    """The demo page server, run as its own process, sent a Content-Length by hand over a socket kept open."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="swapper-http-"))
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

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def login(self) -> str:
        req = urllib.request.Request(self.base + "/api/login", method="POST",
                                     data=json.dumps({"username": "admin", "password": "admin"}).encode(),
                                     headers={"X-Swapper": "1", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.status, 200)
            return r.headers["Set-Cookie"].split(";", 1)[0]

    def post(self, path: str, length: str, cookie: str | None = None) -> tuple[int, dict]:
        """POST with this Content-Length and no body, the connection left open: the status and JSON answered.

        A server reading the body until the client hangs up never answers, so this fails after ANSWER_WITHIN."""
        head = [f"POST {path} HTTP/1.1", f"Host: 127.0.0.1:{self.port}", "X-Swapper: 1",
                "Content-Type: application/json", f"Content-Length: {length}"]
        if cookie:
            head.append(f"Cookie: {cookie}")
        got = b""
        with socket.create_connection(("127.0.0.1", self.port), timeout=ANSWER_WITHIN) as s:
            s.sendall(("\r\n".join(head) + "\r\n\r\n").encode())
            try:
                while chunk := s.recv(65536):       # the server answers HTTP/1.0: it hangs up after one reply
                    got += chunk
            except TimeoutError:
                self.fail(f"no answer to Content-Length: {length} in {ANSWER_WITHIN:.0f}s "
                          f"(the server is waiting for the client to hang up)")
        self.assertTrue(got, f"the server hung up without answering Content-Length: {length}")
        status = int(got.split(b"\r\n", 1)[0].split()[1])
        body = got.split(b"\r\n\r\n", 1)[1]
        return status, json.loads(body or b"{}")

    def test_signed_out_requests_with_a_length_that_is_not_a_count_are_answered_at_once(self):
        for length in ("-1", "abc", "1_0"):
            with self.subTest(length=length):
                status, _ = self.post("/api/logout", length)
                self.assertEqual(status, 200)

    def test_a_login_with_a_length_that_is_not_a_count_is_a_wrong_login(self):
        status, body = self.post("/api/login", "-1")
        self.assertEqual(status, 401)
        self.assertIn("error", body)

    def test_a_picture_request_with_a_length_that_is_not_a_count_is_refused(self):
        cookie = self.login()
        for length in ("-1", "abc"):
            with self.subTest(length=length):
                status, body = self.post("/api/media/generate", length, cookie)
                self.assertEqual(status, 400)
                self.assertIn("length", body["error"])

    def test_a_picture_request_too_big_to_read_is_refused_unread(self):
        cookie = self.login()
        status, body = self.post("/api/media/generate", str(64 * 1024 * 1024), cookie)
        self.assertEqual(status, 413)
        self.assertIn("too big", body["error"])

    def test_an_ordinary_request_still_reads_its_body(self):
        cookie = self.login()
        req = urllib.request.Request(self.base + "/api/media/generate", method="POST",
                                     data=json.dumps({"section": "nowhere"}).encode(),
                                     headers={"X-Swapper": "1", "Content-Type": "application/json", "Cookie": cookie})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=10)
        with caught.exception as e:
            self.assertEqual(e.code, 400)
            self.assertIn("tab", json.loads(e.read())["error"])


if __name__ == "__main__":
    unittest.main()
