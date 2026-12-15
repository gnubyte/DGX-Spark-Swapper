"""Tests for the YoungAi DeepSeek V4.1 Flash card (wenzhouwu/YoungAi-DeepSeek-V4.1-Flash on the DGX Spark): the card's
wiring, the pinned download its install runs (swapper/recipes/youngai_fetch.py, whose text the catalog carries) — run
here against a small fake Hugging Face — and the figures the memory and speed views show.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import config  # noqa: E402
import hardware  # noqa: E402
import memplan  # noqa: E402
from engine import Engine  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"
CATALOG = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
CARD = CATALOG["models"]["youngai"]
FETCH = ROOT / "swapper" / "recipes" / "youngai_fetch.py"
YD = "{{HOME}}/.cache/youngai-deepseek-v41-flash"


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


def load_fetch():
    spec = importlib.util.spec_from_file_location("youngai_fetch_under_test", FETCH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class YoungAiCardTests(unittest.TestCase):
    def test_the_card_and_where_it_goes(self):
        models = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        self.assertNotIn("youngai", config.merge(site(), CATALOG, hardware.AMD_STRIX_HALO)["models"])
        m = models["youngai"]
        self.assertEqual((m["kind"], m["platforms"], m["served_id"]), ("docker", ["nvidia-gb10"], "deepseek-v4-flash"))
        self.assertEqual(m["container"], "swapper-youngai-deepseek-v41-flash")
        self.assertIs(m["own_key"], False, "ds4-server has no key: the HTTPS front checks it")
        self.assertIs(m["vision"], True)
        self.assertEqual(m["context"], 1048576)
        self.assertIsInstance(m["order"], int)
        run = m["docker_run"]
        # the release's own server, run inside NVIDIA's CUDA 13 runtime image pinned by digest
        image = next(a for a in run if a.startswith("nvidia/cuda:"))
        self.assertRegex(image, r"^nvidia/cuda:13\.0\.0-runtime-ubuntu24\.04@sha256:[0-9a-f]{64}$")
        self.assertEqual(run[run.index("--entrypoint") + 1], "/youngai/model/bin/ds4-server")
        self.assertIn("/home/pat/.cache/youngai-deepseek-v41-flash:/youngai:ro", run)
        for flag in ("--cuda", "--engram-dir", "--vision-gguf", "--mem-budget-mb"):
            self.assertIn(flag, run)
        self.assertNotIn("--ctx", run, "the engine refuses --ctx: the model's metadata sets the window")
        self.assertEqual(run[run.index("--host") + 1], "127.0.0.1")
        self.assertEqual(run[run.index("--port") + 1], "8888")
        self.assertIn("seccomp=/home/pat/.cache/youngai-deepseek-v41-flash/seccomp/seccomp.json", run)

    def test_the_sidecar_switch_fills_its_slot(self):
        tmp = Path(tempfile.mkdtemp(prefix="swapper-youngai-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        eng = Engine(cfg, tmp / "state", catalog_path=CATALOG_PATH, conf_dir=tmp)
        on = eng.docker_args(eng.models["youngai"])
        self.assertIn("--zchain", on)
        self.assertTrue(on[on.index("--zchain") + 1].endswith("-grrb-code_fit_n15360-engine"))
        off = eng.docker_args(eng.preview("youngai", None, {"sidecar": False}))
        self.assertNotIn("--zchain", off)
        self.assertFalse(any("{{" in a for a in on + off))

    def test_the_install_runs_the_pinned_fetch(self):
        inst = CARD["install"]
        self.assertEqual(inst["requires"], ["docker"])
        self.assertGreaterEqual(inst["size_gb"], 318)
        run = next(s for s in inst["steps"] if s["do"] == "run" and s["cmd"][0] == "python3")
        self.assertEqual(run["cmd"][:3], ["python3", "-I", "-c"])
        self.assertEqual(run["cmd"][3], FETCH.read_text(encoding="utf-8"),
                         "the catalog carries youngai_fetch.py as it is in the repository")
        self.assertEqual(run["cmd"][4], YD)
        self.assertEqual(run["as"], "user")
        # the seccomp profile: the same as the 1017 card's, at this card's own path
        mine = next(s for s in inst["steps"] if s["do"] == "run" and "SWAPPER-SECCOMP" in s["cmd"][-1])["cmd"][-1]
        theirs = next(s for s in CATALOG["models"]["deepseek"]["install"]["steps"]
                      if s["do"] == "run" and "SWAPPER-SECCOMP" in s["cmd"][-1])["cmd"][-1]
        body = lambda t: t.split("<<'SWAPPER-SECCOMP'\n", 1)[1]  # noqa: E731
        self.assertEqual(body(mine), body(theirs))
        self.assertIn(YD + "/seccomp", mine)
        ready = {r.get("file") for r in inst["ready"]}
        self.assertIn(YD + "/.youngai-complete", ready)

    def test_the_pins(self):
        mod = load_fetch()
        self.assertEqual(mod.REV, "d35da1132ccb3245b6081bfd27935192e3928c34")
        self.assertEqual(mod.BASE_REV, "314113f8a7dadb388215396ba5fbee2c610a04d6")
        self.assertEqual(mod.GGUF_BYTES, mod.parts_len(mod.NPART), "the 40 parts add up to the base")
        for _, size, sha in mod.FILES + mod.SHARDS:
            self.assertGreater(size, 0)
            self.assertTrue(sha is None or re.fullmatch(r"[0-9a-f]{64}", sha))
        self.assertTrue(re.fullmatch(r"[0-9a-f]{64}", mod.GGUF_SHA))

    def test_the_figures_the_memory_and_speed_views_show(self):
        mem = CARD["memory"]
        self.assertEqual(mem["weights_gib"], 105.76)
        self.assertEqual(mem["kv_basis"], "one chat")
        self.assertIn("one full 1M chat", mem["source"])
        plan = memplan.memory_plan(CARD, hardware.NVIDIA_GB10, CARD["context"])
        self.assertFalse(plan["over"])
        self.assertEqual((CARD["perf"]["decode"], CARD["perf"]["prefill"]), (45.5, 1055.0))

    def test_the_notes_say_what_matters(self):
        notes = " ".join(CARD["notes"])
        for words in ("1017", "318 GB", "sha256", "deepseek-v4-flash", "one request at a time", "MIT"):
            self.assertIn(words, notes)


class FakeHub(http.server.BaseHTTPRequestHandler):
    """/<repo>/resolve/<rev>/<path> with Range, and /api/models/<repo>/tree/<rev>/<dir>."""
    files: dict = {}          # "repo@rev/path" -> bytes
    hits: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        m = re.fullmatch(r"/api/models/(.+?/.+?)/tree/([0-9a-f]+)/(.+)", self.path)
        if m:
            repo, rev, d = m.groups()
            pre = f"{repo}@{rev}/{d}/"
            listing = [{"type": "file", "path": k[len(f"{repo}@{rev}/"):],
                        "size": len(v), "lfs": {"oid": hashlib.sha256(v).hexdigest()}}
                       for k, v in self.files.items() if k.startswith(pre)]
            body = json.dumps(listing).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        m = re.fullmatch(r"/(.+?/.+?)/resolve/([0-9a-f]+)/(.+)", self.path)
        data = self.files.get(f"{m.group(1)}@{m.group(2)}/{m.group(3)}") if m else None
        if data is None:
            self.send_response(404)
            self.end_headers()
            return
        self.hits.append(self.path)
        start = 0
        rng = re.fullmatch(r"bytes=(\d+)-", self.headers.get("Range") or "")
        if rng:
            start = int(rng.group(1))
            self.send_response(206)
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(len(data) - start))
        self.end_headers()
        self.wfile.write(data[start:])


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_fetch()
        self.tmp = Path(tempfile.mkdtemp(prefix="youngai-fetch-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        m = self.mod
        # a tiny repository with the same layout: 4 parts (the first one byte longer), the files, a sidecar, 2 shards
        m.NPART, m.PART_BASE, m.PART_EXTRA = 4, 100, 1
        base = bytes(range(256)) * 2
        base = base[:m.parts_len(4)]
        parts = []
        pos = 0
        for i in range(1, 5):
            n = m.part_bytes(i)
            parts.append(base[pos:pos + n])
            pos += n
        m.GGUF_BYTES, m.GGUF_SHA = len(base), hashlib.sha256(base).hexdigest()
        sums = "".join(f"{hashlib.sha256(p).hexdigest()}  {m.part_name(i + 1)}\n" for i, p in enumerate(parts))
        vision, server = b"vision" * 50, b"\x7fELF" + b"x" * 300
        shard1, shard2 = b"a" * 700, b"b" * 900
        m.FILES = [("SHA256SUMS", len(sums), None),
                   ("DeepSeek-V4.1-Flash.vision.gguf", len(vision), hashlib.sha256(vision).hexdigest()),
                   ("bin/ds4-server", len(server), hashlib.sha256(server).hexdigest())]
        m.SHARDS = [("model-00047-of-00048.safetensors", len(shard1), hashlib.sha256(shard1).hexdigest()),
                    ("model-00048-of-00048.safetensors", len(shard2), hashlib.sha256(shard2).hexdigest())]
        r, b = f"{m.REPO}@{m.REV}", f"{m.BASE_REPO}@{m.BASE_REV}"
        files = {f"{r}/SHA256SUMS": sums.encode(), f"{r}/DeepSeek-V4.1-Flash.vision.gguf": vision,
                 f"{r}/bin/ds4-server": server, f"{r}/{m.SIDECAR}/manifest.txt": b"manifest",
                 f"{r}/{m.SIDECAR}/gr_L00.bin": b"g" * 64,
                 f"{b}/model-00047-of-00048.safetensors": shard1, f"{b}/model-00048-of-00048.safetensors": shard2}
        for i, p in enumerate(parts):
            files[f"{r}/{m.part_name(i + 1)}"] = p
        FakeHub.files, FakeHub.hits = files, []
        self.base, self.server_bin = base, server
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeHub)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        m.EP = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        # the module's own names only: never the process-wide time, shutil or os
        m.time = types.SimpleNamespace(sleep=lambda s: None, strftime=time.strftime)
        m.shutil = types.SimpleNamespace(disk_usage=lambda p: shutil._ntuple_diskusage(10 ** 12, 0, 10 ** 12),
                                         copyfileobj=shutil.copyfileobj)
        self.hub = self.tmp / "hub"
        old = os.environ.get("HF_HUB_CACHE")
        os.environ["HF_HUB_CACHE"] = str(self.hub)
        self.addCleanup(lambda: os.environ.pop("HF_HUB_CACHE") if old is None else os.environ.update(HF_HUB_CACHE=old))

    def run_fetch(self) -> str:
        out = io.StringIO()
        old = sys.argv
        sys.argv = ["youngai_fetch.py", str(self.tmp / "dl")]
        try:
            with redirect_stdout(out), redirect_stderr(out):
                self.mod.main()
        finally:
            sys.argv = old
        return out.getvalue()

    def test_a_whole_download_joins_and_checks_everything(self):
        log = self.run_fetch()
        d = self.tmp / "dl"
        self.assertEqual((d / "model" / self.mod.GGUF).read_bytes(), self.base)
        self.assertFalse(list((d / "model").glob("*.part*-of-*")), "each part is deleted once it's appended")
        self.assertTrue((d / "model" / "bin" / "ds4-server").stat().st_mode & 0o111, "the server is executable")
        self.assertTrue((d / "model" / self.mod.SIDECAR / "gr_L00.bin").is_file())
        self.assertEqual((d / "deepseek-engram" / "model-00048-of-00048.safetensors").stat().st_size, 900)
        self.assertTrue((d / ".youngai-complete").is_file())
        self.assertIn("base model assembled", log)
        # a second run fetches nothing and hashes nothing it stamped
        FakeHub.hits.clear()
        self.run_fetch()
        self.assertEqual([h for h in FakeHub.hits if "/resolve/" in h], [])

    def test_a_corrupted_part_is_refused_and_deleted(self):
        name = self.mod.part_name(2)
        key = next(k for k in FakeHub.files if k.endswith(name))
        FakeHub.files[key] = b"z" * len(FakeHub.files[key])
        with self.assertRaises(SystemExit):
            self.run_fetch()
        d = self.tmp / "dl" / "model"
        self.assertFalse((d / name).exists())
        self.assertEqual((d / ".merge-progress").read_text().strip(), "1", "part 1 stays appended for the next run")

    def test_a_join_that_lost_its_last_parts_goes_on_from_what_is_there(self):
        # a crash after recording progress but before the data reached the disk: progress says 3, the file holds 1
        d = self.tmp / "dl" / "model"
        d.mkdir(parents=True)
        (d / (self.mod.GGUF + ".merging")).write_bytes(self.base[:self.mod.parts_len(1) + 40])
        (d / ".merge-progress").write_text("3\n")
        log = self.run_fetch()
        self.assertEqual((d / self.mod.GGUF).read_bytes(), self.base)
        self.assertIn("holds 1 whole parts", log)

    def test_the_disk_check_counts_shards_linked_from_the_cache_as_there(self):
        snap = self.hub / "models--deepseek-ai--DeepSeek-V4.1-Flash/snapshots/abc"
        snap.mkdir(parents=True)
        for name, size, _ in self.mod.SHARDS:
            key = next(k for k in FakeHub.files if k.endswith(name))
            (snap / name).write_bytes(FakeHub.files[key])
        need = []
        real = self.mod.disk_check
        self.mod.disk_check = lambda dest: (need.append(sum(
            os.path.getsize(os.path.join(dest, "deepseek-engram", n)) for n, _, _ in self.mod.SHARDS
            if os.path.exists(os.path.join(dest, "deepseek-engram", n)))), real(dest))
        self.run_fetch()
        self.assertEqual(need, [700 + 900], "the shards were linked before the disk was checked")

    def test_an_interrupted_download_resumes(self):
        d = self.tmp / "dl" / "model" / "bin"
        d.mkdir(parents=True)
        (d / "ds4-server.partial").write_bytes(self.server_bin[:100])
        self.run_fetch()
        self.assertEqual((d / "ds4-server").read_bytes(), self.server_bin)
        self.assertTrue(any(h.endswith("bin/ds4-server") for h in FakeHub.hits))

    def test_shards_in_the_hugging_face_cache_are_linked(self):
        snap = self.hub / "models--deepseek-ai--DeepSeek-V4.1-Flash/snapshots/abc"
        snap.mkdir(parents=True)
        for name, size, _ in self.mod.SHARDS:
            key = next(k for k in FakeHub.files if k.endswith(name))
            (snap / name).write_bytes(FakeHub.files[key])
        self.run_fetch()
        self.assertFalse([h for h in FakeHub.hits if "safetensors" in h], "nothing downloaded for the shards")
        got = self.tmp / "dl" / "deepseek-engram" / "model-00047-of-00048.safetensors"
        self.assertEqual(got.stat().st_ino, (snap / "model-00047-of-00048.safetensors").stat().st_ino)


if __name__ == "__main__":
    unittest.main()
