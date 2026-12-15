"""Tests for the 3D tab (media.py's "threed" section, DGX Spark): Sandflow's Dust cards, the executor build, the prompt
Dust's card describes, and a whole job — the program from a stand-in vLLM, the GLB from a stand-in executor — with the
warmer retry when a program doesn't build.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import http.server
import json
import re
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))
sys.path.insert(0, str(ROOT / "tests"))

import config  # noqa: E402
import hardware  # noqa: E402
import installer as installer_mod  # noqa: E402
import media as media_mod  # noqa: E402
from test_media import MediaBase, site  # noqa: E402

CATALOG = json.loads((ROOT / "swapper" / "catalog.json").read_text(encoding="utf-8"))
DUST = {k: v for k, v in CATALOG["threed"].items() if isinstance(v, dict)}
PNG = "data:image/png;base64,iVBORw0KGgo="


class ThreeDCatalogTests(unittest.TestCase):
    def test_the_cards(self):
        self.assertEqual(set(DUST), {"dust-9b", "dust-4b", "dust-2b"})
        self.assertIn("127.0.0.1:8896", CATALOG["threed"]["_comment"])
        for key, e in DUST.items():
            with self.subTest(key):
                self.assertEqual((e["kind"], e["platforms"], e["mode"]), ("docker", ["nvidia-gb10"], "either"))
                self.assertEqual(set(e["tasks"]), {"text-to-3d", "image-to-3d"})
                self.assertFalse(e["license"]["commercial"], "CC BY-NC 4.0")
                self.assertTrue(e["license"]["ack"])
                self.assertEqual(e["executor"], CATALOG["builds"]["dust-exec"]["image"])
                self.assertEqual(e["install"]["requires"], ["docker", "amd64"], "the executor is x86-64, under QEMU")
                run = e["docker_run"]
                self.assertEqual([v for f, v in zip(run, run[1:]) if f == "-p"], ["127.0.0.1:{{PORT}}:8000"])
                self.assertIn("--gpu-memory-utilization", run, "vLLM keeps to its share of unified memory")
                util = float(run[run.index("--gpu-memory-utilization") + 1])
                self.assertLess(util * 121, e["need_gib"], "its reservation fits the start gate")
                snap = next(s for s in e["install"]["steps"] if s["do"] == "hf_snapshot")
                self.assertRegex(snap["revision"], r"^[0-9a-f]{40}$")
                self.assertIn(snap["revision"], " ".join(run))
                media_mod.Media(type("E", (), {"cfg": {"threed": {key: {**e, "key": key}}}})(), "threed").docker_args(
                    {**e, "key": key})

    def test_the_executor_build(self):
        b = CATALOG["builds"]["dust-exec"]
        text = "\n".join(b["dockerfile"])
        self.assertRegex(b["dockerfile"][0], r"^FROM --platform=linux/amd64 python:3\.13-slim-bookworm@sha256:[0-9a-f]{64}$")
        self.assertRegex(b["args"]["DUST_COMMIT"], r"^[0-9a-f]{40}$")
        self.assertIn("--require-hashes -r /opt/comfyui-dust/execute/requirements.lock", text)
        self.assertIn("USER dust", text, "programs never run as root")

    def test_only_the_spark_gets_them_and_its_provisioning_offers_emulation(self):
        self.assertEqual(len(config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["threed"]), 3)
        self.assertEqual(config.merge(site(), CATALOG, hardware.AMD_STRIX_HALO)["threed"], {})
        self.assertIn("amd64", installer_mod.INFRA)
        self.assertIn("amd64", installer_mod.ORDER)

    def test_the_prompt_dusts_card_describes(self):
        tab = media_mod.Media(type("E", (), {"cfg": {}})(), "threed")
        self.assertEqual(tab.dust_header("parts", False, None),
                         '{"task":"generate","lang":"sand3d","version":"1.x.x","form":"parts","joints":false}')
        self.assertTrue(tab.dust_header("flat", True, 250.0).endswith('"joints":true,"largest_dimension":250}'))
        words = tab.dust_messages("a chair", [], "parts", False, None)
        self.assertEqual(words[0], {"role": "system", "content": "You are a Sandflow 3D model."})
        self.assertTrue(words[1]["content"].endswith('"joints":false}\n\na chair'))
        pics = tab.dust_messages("", [PNG, PNG], "parts", False, None)[1]["content"]
        self.assertEqual([p["type"] for p in pics], ["text", "image_url", "text", "image_url"])
        self.assertTrue(pics[0]["text"].endswith("}\n\n"))
        glb = media_mod.demo_glb()
        self.assertEqual(glb[:4], b"glTF")
        self.assertEqual(int.from_bytes(glb[8:12], "little"), len(glb))


class FakeVllm(http.server.BaseHTTPRequestHandler):
    seen: list = []
    served = "dust-2b"

    def log_message(self, *a):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {})
        if self.path == "/v1/models":
            return self._send(200, {"data": [{"id": FakeVllm.served}]})
        self._send(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        FakeVllm.seen.append(body)
        self._send(200, {"choices": [{"message": {"content": f"def build():\n    pass  # try {len(FakeVllm.seen)}\n"}}]})


class ThreeDJobTests(MediaBase):
    def setUp(self):
        super().setUp()
        self.eng = self.make()
        self.tab = self.eng.threed
        FakeVllm.seen = []
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeVllm)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.tab.port = self.srv.server_address[1]
        self.runs: list = []
        self.fail_first = 0
        real = media_mod.sh

        def sh(cmd, *a, **kw):
            if cmd[:2] == ["docker", "run"] and "linux/amd64" in cmd:
                self.runs.append(cmd)
                work = Path(cmd[cmd.index("-v") + 1].split(":")[0])
                assert (work / "program.py").is_file()
                if len(self.runs) <= self.fail_first:
                    (work / "result.json").write_text(json.dumps({"ok": False, "status": "ERR_EXEC", "error": "boom"}))
                else:
                    (work / "mesh.glb").write_bytes(media_mod.demo_glb())
                    (work / "result.json").write_text(json.dumps({"ok": True, "status": "OK"}))
                return 0, ""
            return real(cmd, *a, **kw)
        self.patch(media_mod, "sh", sh)

    def run_job(self, body: dict) -> dict:
        self.mark(self.tab, "dust-2b")
        self.tab.start("dust-2b")
        for _ in range(200):
            self.tab._probe = self.tab._health = None
            if self.tab.ready(fresh=True):
                break
            time.sleep(0.01)
        r = self.tab.begin_3d({"section": "threed", **body}, by="a test")
        for _ in range(500):
            job = self.tab.video_job(r["id"])
            if job["state"] in ("done", "failed"):
                return job
            time.sleep(0.01)
        self.fail("the job never finished")

    def test_words_to_a_glb(self):
        job = self.run_job({"prompt": "a mug with a handle", "largest_dimension": 120})
        self.assertEqual(job["state"], "done", job["error"])
        f, mime = self.tab.job_content(job["id"])
        self.assertEqual(mime, "model/gltf-binary")
        self.assertEqual(f.read_bytes()[:4], b"glTF")
        self.assertIn("def build", job["program"])
        req = FakeVllm.seen[0]
        self.assertEqual((req["model"], req["temperature"], req["max_tokens"]), ("dust-2b", 0.0, 15000))
        self.assertIn('"largest_dimension":120', req["messages"][1]["content"])
        run = self.runs[0]
        for flag in (["--network", "none"], ["--cap-drop", "ALL"], ["--platform", "linux/amd64"]):
            self.assertIn(flag[1], run[run.index(flag[0]) + 1:run.index(flag[0]) + 2])
        self.assertEqual(run[run.index("--memory") + 1], "8g")
        self.assertFalse(list(self.tab.jobs_dir.glob("*-work")), "the work folder is removed")

    def test_a_program_that_fails_is_retried_warmer(self):
        self.fail_first = 2
        job = self.run_job({"images": [PNG], "form": "flat"})
        self.assertEqual(job["state"], "done", job["error"])
        self.assertEqual([r["temperature"] for r in FakeVllm.seen], [0.0, 0.2, 0.6])
        self.assertEqual(job["attempts"], 3)
        self.assertEqual(FakeVllm.seen[0]["messages"][1]["content"][1]["type"], "image_url")

    def test_three_failures_fail_the_job(self):
        self.fail_first = 9
        job = self.run_job({"prompt": "a lamp"})
        self.assertEqual(job["state"], "failed")
        self.assertIn("after 3 tries", job["error"])

    def test_requests_it_refuses(self):
        self.mark(self.tab, "dust-2b")
        FakeVllm.served = "dust-2b"
        self.tab.start("dust-2b")
        self.tab._probe = self.tab._health = None
        for body, why in (({"prompt": "x", "images": [PNG]}, "not both"), ({}, "Describe"),
                          ({"images": [PNG] * 5}, "4 pictures at most"), ({"images": ["data:text/html,x"]}, "PNG"),
                          ({"prompt": "x", "form": "blob"}, "parts or flat"),
                          ({"prompt": "x", "largest_dimension": "big"}, "millimetres")):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, why):
                self.tab.begin_3d(body)


if __name__ == "__main__":
    unittest.main()
