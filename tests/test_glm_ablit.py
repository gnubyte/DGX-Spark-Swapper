"""Tests for GLM-5.3-Flash's Abliterated switch (the glm53 card's "ablit"): its catalog wiring, the overlay builder it
runs before the first start (swapper/recipes/glm53_ablit.py, whose text the catalog carries) — run end to end against
a fake gated Hugging Face — and the engine's switch fetch step, which recipe-script cards now run too.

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
import struct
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
from engine import Engine, Job, SwapFailed  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"
CATALOG = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
CARD = CATALOG["models"]["glm53"]
BUILDER = ROOT / "swapper" / "recipes" / "glm53_ablit.py"
DATA = "{{HOME}}/.cache/glm53-single-spark"


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


def load_builder():
    spec = importlib.util.spec_from_file_location("glm53_ablit_under_test", BUILDER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def switch() -> dict:
    return next(s for s in CARD["switches"] if s["name"] == "ablit")


def write_st(path: Path, tensors: dict, gap: int = 0) -> None:
    """A safetensors file: `tensors` name -> (dtype, shape, bytes), in order, `gap` unnamed bytes after each."""
    header, blob, pos = {}, b"", 0
    for name, (dtype, shape, data) in tensors.items():
        header[name] = {"dtype": dtype, "shape": shape, "data_offsets": [pos, pos + len(data)]}
        blob += data + b"\xee" * gap
        pos += len(data) + gap
    text = json.dumps({"__metadata__": {"format": "pt"}, **header}).encode()
    text += b" " * (-len(text) % 8)
    path.write_bytes(struct.pack("<Q", len(text)) + text + blob)


def read_st(path: Path) -> tuple[int, dict, bytes]:
    raw = path.read_bytes()
    n = struct.unpack("<Q", raw[:8])[0]
    return n, json.loads(raw[8:8 + n]), raw


def tensor_bytes(path: Path, name: str) -> bytes:
    n, header, raw = read_st(path)
    a, b = header[name]["data_offsets"]
    return raw[8 + n + a:8 + n + b]


# ── the card ──

class AblitSwitchCatalogTests(unittest.TestCase):
    def test_the_switch(self):
        s = switch()
        mod = load_builder()
        self.assertIs(s["default"], False, "stock weights unless an admin turns it on")
        self.assertIs(s["admin_only"], True)
        self.assertIs(s["experimental"], True)
        self.assertIs(s["needs_hf_token"], True)
        self.assertEqual(s["gated_repo"], mod.DONOR)
        self.assertEqual(s["name_suffix"], " · abliterated")
        self.assertEqual(s["on"], {"MODEL_SOURCE": "local", "MODEL_DIR": DATA + "/model-ablit"})
        self.assertEqual(s["off"], {"MODEL_SOURCE": "download", "MODEL_DIR": DATA + "/model"},
                         "off is the recipe's own default checkpoint folder")
        self.assertEqual(CARD["env"]["MODEL_SOURCE"], "download")
        for words in ("refusals removed", "Responsible Use", "token", "Experimental", "2.3 GiB"):
            self.assertIn(words, s["warn"])
        for words in ("15–43", "o_proj", "164 GiB", "two Sparks", "sha256", "0.5 GiB"):
            self.assertIn(words, s["detail"])

    def test_the_fetch_runs_the_builder_the_repository_has(self):
        f = switch()["fetch"]
        mod = load_builder()
        self.assertEqual(f["cmd"][:3], ["python3", "-I", "-c"])
        self.assertEqual(f["cmd"][3], BUILDER.read_text(encoding="utf-8"),
                         "the catalog carries glm53_ablit.py as it is in the repository")
        self.assertEqual(f["cmd"][4:], [DATA + "/model", DATA + "/model-ablit"])
        self.assertEqual(f["done"], DATA + "/model-ablit/" + mod.DONE, "the engine's done check is the builder's stamp")
        self.assertNotIn("{{", f["cmd"][3], "no catalog placeholder inside the script")
        self.assertGreaterEqual(f["timeout"], 3600)

    def test_the_pins_match_the_card(self):
        mod = load_builder()
        snap = next(st for st in CARD["install"]["steps"]
                    if st["do"] == "hf_snapshot" and st["repo"] == "Mia-AiLab/GLM-5.3-Flash-EXL3-2.5bpw")
        self.assertEqual(mod.PARENT_REV, snap["revision"], "the parent is the checkpoint the card installs")
        self.assertEqual(mod.DONOR_REV, "57edefd2f5d9b371c8345883304d5af68b52fa24",
                         "the Ablit revision the recipe's scripts/config.sh pins")
        self.assertEqual(list(mod.LAYERS), list(range(15, 44)))
        self.assertTrue(re.fullmatch(r"[0-9a-f]{40}", mod.META_BLOB))
        self.assertEqual(mod.LAYER15_SHA, "1b46d7388815c0d7")

    def test_the_preview_with_the_switch_on(self):
        tmp = Path(tempfile.mkdtemp(prefix="swapper-glm-ablit-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        eng = Engine(cfg, tmp / "state", catalog_path=CATALOG_PATH, conf_dir=tmp)
        self.assertIs(eng.models["glm53"]["switches_on"]["ablit"], False)
        on = eng.preview("glm53", None, {"ablit": True})
        self.assertEqual(on["env"]["MODEL_SOURCE"], "local")
        self.assertEqual(on["env"]["MODEL_DIR"], "/home/pat/.cache/glm53-single-spark/model-ablit")
        self.assertTrue(on["openclaw_model_name"].endswith(" · abliterated"))
        self.assertTrue(eng.needs_hf_token(on))
        self.assertFalse(eng.needs_hf_token(eng.models["glm53"]))
        off = eng.preview("glm53", None, {"ablit": False})
        self.assertEqual(off["env"]["MODEL_DIR"], "/home/pat/.cache/glm53-single-spark/model")
        # memory: a little more weight, and the default 768K window still fits the gate
        self.assertEqual(on["memory"]["weights_gib"], 100.76)
        self.assertEqual(off["memory"]["weights_gib"], 100.29)
        plan = memplan.memory_plan(on, hardware.NVIDIA_GB10, on["context"])
        self.assertFalse(plan["over"])
        # no token saved: the switch says where to put one
        eng.hf_token = lambda: None
        why = eng.switch_blocker(on, switch())
        self.assertIn("Settings tab", why)
        self.assertIn(load_builder().DONOR, why)

    def test_the_note_offers_it(self):
        notes = " ".join(CARD["notes"])
        self.assertIn("Abliterated switch", notes)
        self.assertNotIn("gated abliterated weights need more than this box", notes)


# ── ABLIT_META.json, however it is laid out ──

class ReadMetaTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_builder()
        self.h15, self.h16 = "a" * 64, "B" * 64

    def test_a_list_of_records(self):
        doc = {"tensors": [{"tensor": "model.language_model.layers.15.self_attn.o_proj.weight",
                            "shard": "model-00011-of-00083.safetensors", "offset": 12, "sha256": self.h15},
                           {"name": "model.language_model.layers.16.self_attn.o_proj.weight", "sha256": self.h16}],
               "parent": {"repo": "x/y", "sha256": "c" * 64}}
        hashes, shards = self.mod.read_meta(doc)
        self.assertEqual(hashes[15], {self.h15})
        self.assertEqual(hashes[16], {self.h16.lower()})
        self.assertEqual(shards[15], {"model-00011-of-00083.safetensors"})
        self.assertNotIn(None, hashes)

    def test_a_map_keyed_by_tensor_name_with_nested_records(self):
        doc = {"edited": {"model.language_model.layers.15.self_attn.o_proj.weight": {"after": {"sha256": self.h15}},
                          "layers.16.self_attn.o_proj.weight": self.h16}}
        hashes, _ = self.mod.read_meta(doc)
        self.assertEqual((hashes[15], hashes[16]), ({self.h15}, {self.h16.lower()}))

    def test_integer_layers_and_records_that_name_several_layers(self):
        doc = [{"layer": 15, "sha256": self.h15},
               {"summary": ["layers.15.self_attn.o_proj", "layers.16.self_attn.o_proj"], "sha256": "d" * 64}]
        hashes, _ = self.mod.read_meta(doc)
        self.assertEqual(hashes[15], {self.h15}, "a record naming two layers says nothing about either")
        self.assertNotIn(16, hashes)


# ── the builder, end to end ──

N = 16                                       # the hidden size of this toy GLM
KIND = {15: 64, 16: 32, 17: 32}              # the edited layers' o_proj inputs (MLA wider than KDA)
DONOR_SHARDS = ("model-00001-of-00002.safetensors", "model-00002-of-00002.safetensors")
TOKEN = "hf_test_token"


class FakeGatedHub(http.server.BaseHTTPRequestHandler):
    files: dict = {}        # path -> bytes, the donor at its revision
    rev = ""
    repo = ""
    seen: list = []         # (path, Authorization, Range)
    refuse: int | None = None
    fail_ranges: set = set()

    def log_message(self, *a):
        pass

    def _send(self, code: int, body: bytes = b"", headers: dict | None = None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        auth, rng = self.headers.get("Authorization"), self.headers.get("Range")
        self.seen.append((self.path, auth, rng))
        m = re.fullmatch(r"/(.+?/.+?)/resolve/([0-9a-f]+)/(.+)", self.path)
        if m:
            if m.group(1) != self.repo or m.group(2) != self.rev:
                return self._send(404)
            if self.refuse:
                return self._send(self.refuse)
            if auth != f"Bearer {TOKEN}":
                return self._send(401)
            path = m.group(3)
            if path not in self.files:
                return self._send(404)
            if path.endswith(".safetensors"):        # gated LFS files: a redirect to a signed address
                return self._send(302, headers={"Location": f"/cdn/{path}?sig=1"})
            return self._serve(self.files[path], rng)
        m = re.fullmatch(r"/cdn/(.+)\?sig=1", self.path)
        if m and m.group(1) in self.files:
            if rng in self.fail_ranges:
                return self._send(500)
            return self._serve(self.files[m.group(1)], rng)
        self._send(404)

    def _serve(self, data: bytes, rng: str | None):
        r = re.fullmatch(r"bytes=(\d+)-(\d+)", rng or "")
        if r:
            a, b = int(r.group(1)), int(r.group(2)) + 1
            return self._send(206, data[a:b])
        self._send(200, data)


class BuilderTests(unittest.TestCase):
    def setUp(self):
        self.mod = m = load_builder()
        self.tmp = Path(tempfile.mkdtemp(prefix="glm53-ablit-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        m.LAYERS = range(15, 18)
        m.time = types.SimpleNamespace(sleep=lambda s: None, strftime=time.strftime)
        rnd = lambda seed, n: hashlib.shake_256(seed.encode()).digest(n)  # noqa: E731

        # the parent: 20 layers over 4 shards (the edited ones in the 2nd and 3rd), EXL3 o_proj, with unnamed bytes
        self.parent = self.tmp / "data" / "model"
        self.parent.mkdir(parents=True)
        def layer(i):
            k = KIND.get(i, 32)
            o = m.MODULE % i
            return {f"model.language_model.layers.{i}.input_layernorm.weight": ("BF16", [N], rnd(f"ln{i}", N * 2)),
                    o + ".mul1": ("I32", [1], rnd(f"mul{i}", 4)),
                    o + ".suh": ("F16", [k], rnd(f"suh{i}", k * 2)),
                    o + ".svh": ("F16", [N], rnd(f"svh{i}", N * 2)),
                    o + ".trellis": ("I16", [k // 16, N // 16, 80], rnd(f"tr{i}", k // 16 * N // 16 * 80 * 2)),
                    f"model.language_model.layers.{i}.mlp.experts.0.gate_proj.trellis":
                        ("I16", [2, 4, 32], rnd(f"ex{i}", 2 * 4 * 32 * 2))}
        groups = {"model-00001-of-00004.safetensors": range(0, 10), "model-00002-of-00004.safetensors": range(10, 17),
                  "model-00003-of-00004.safetensors": range(17, 20)}
        wm = {}
        for shard, layers in groups.items():
            tensors = {}
            for i in layers:
                tensors.update(layer(i))
            write_st(self.parent / shard, tensors, gap=3)
            wm.update({k: shard for k in tensors})
        last = {"model.language_model.embed_tokens.weight": ("BF16", [64, N], rnd("emb", 64 * N * 2)),
                "lm_head.weight": ("BF16", [64, N], rnd("head", 64 * N * 2))}
        write_st(self.parent / "model-00004-of-00004.safetensors", last)
        wm.update({k: "model-00004-of-00004.safetensors" for k in last})
        (self.parent / m.INDEX).write_text(json.dumps({"metadata": {"total_size": 123456}, "weight_map": wm}))
        (self.parent / "config.json").write_text('{"model_type": "glm5_next"}')
        (self.parent / "tokenizer.json").write_text("{}")
        (self.parent / "quantization_config.json").write_text('{"quant_method": "exl3"}')
        (self.parent / ".revision").write_text(m.PARENT_REV + "\n")
        self.parent_digest = self.digest(self.parent)

        # the donor: BF16 o_proj for layers 14-17 over two shards, and its ABLIT_META.json
        self.donor_o = {i: rnd(f"ablit{i}", N * KIND.get(i, 32) * 2) for i in range(14, 18)}
        files, records = {}, []
        for j, (shard, layers) in enumerate(zip(DONOR_SHARDS, ((14, 15), (16, 17)))):
            tensors = {f"model.language_model.layers.{i}.mlp.gate_proj.weight": ("BF16", [8, N], rnd(f"g{i}", 8 * N * 2))
                       for i in layers}
            for i in layers:
                tensors[(m.MODULE % i) + ".weight"] = ("BF16", [N, KIND.get(i, 32)], self.donor_o[i])
            p = self.tmp / shard
            write_st(p, tensors)
            files[shard] = p.read_bytes()
            for i in layers:
                records.append({"tensor": (m.MODULE % i) + ".weight", "shard": shard,
                                "sha256": hashlib.sha256(self.donor_o[i]).hexdigest()})
        meta = json.dumps({"edited": records, "parent": {"repo": "Mia-AiLab/GLM-5.3-Flash-EXL3-4bpw-TensorFold"}}).encode()
        files[m.META] = meta
        files[m.INDEX] = json.dumps({"weight_map": {(m.MODULE % i) + ".weight": DONOR_SHARDS[0 if i < 16 else 1]
                                                    for i in range(14, 18)}}).encode()
        m.META_BYTES, m.META_BLOB = len(meta), m.git_blob(meta)
        m.LAYER15_SHA = hashlib.sha256(self.donor_o[15]).hexdigest()[:16]
        self.files = files
        FakeGatedHub.files, FakeGatedHub.repo, FakeGatedHub.rev = files, m.DONOR, m.DONOR_REV
        FakeGatedHub.seen, FakeGatedHub.refuse, FakeGatedHub.fail_ranges = [], None, set()
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGatedHub)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        m.EP = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.out = self.tmp / "data" / "model-ablit"
        old = os.environ.get("HF_TOKEN")
        os.environ["HF_TOKEN"] = TOKEN
        self.addCleanup(lambda: os.environ.pop("HF_TOKEN", None) if old is None else os.environ.update(HF_TOKEN=old))

    @staticmethod
    def digest(d: Path) -> dict:
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(d.iterdir()) if p.is_file()}

    def build(self) -> str:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            self.mod.main(str(self.parent), str(self.out))
        return out.getvalue()

    def build_fails(self) -> str:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out), self.assertRaises(SystemExit):
            self.mod.main(str(self.parent), str(self.out))
        self.assertFalse((self.out / self.mod.DONE).exists())
        return out.getvalue()

    def test_a_build_replaces_the_layers_o_proj_and_keeps_everything_else(self):
        m = self.mod
        log = self.build()
        self.assertTrue((self.out / m.DONE).is_file())
        self.assertFalse(Path(str(self.out) + ".partial").exists())
        self.assertIn("built", log)
        self.assertEqual(self.digest(self.parent), self.parent_digest, "the parent is untouched")
        wm = json.loads((self.out / m.INDEX).read_text())["weight_map"]
        old = json.loads((self.parent / m.INDEX).read_text())["weight_map"]
        for i in range(15, 18):
            o = m.MODULE % i
            self.assertEqual(wm[o + ".weight"], m.NEW_SHARD)
            for part in (".trellis", ".suh", ".svh", ".mul1"):
                self.assertNotIn(o + part, wm)
            self.assertEqual(tensor_bytes(self.out / m.NEW_SHARD, o + ".weight"), self.donor_o[i])
            self.assertEqual(read_st(self.out / m.NEW_SHARD)[1][o + ".weight"]["shape"], [N, KIND[i]])
        self.assertEqual(wm[(m.MODULE % 14) + ".trellis"], old[(m.MODULE % 14) + ".trellis"], "layer 14 stays")
        self.assertEqual({k: v for k, v in wm.items() if v != m.NEW_SHARD},
                         {k: v for k, v in old.items() if not any(k.startswith((m.MODULE % i) + ".")
                                                                   for i in range(15, 18))})
        # the rewritten shards: the parent's data bytes, each kept tensor at its old offset, the old ones unnamed
        for shard in ("model-00002-of-00004.safetensors", "model-00003-of-00004.safetensors"):
            pn, ph, praw = read_st(self.parent / shard)
            on, oh, oraw = read_st(self.out / shard)
            self.assertEqual((on, len(oraw)), (pn, len(praw)))
            self.assertEqual(oraw[8 + on:], praw[8 + pn:])
            self.assertFalse(os.path.samefile(self.parent / shard, self.out / shard))
            for k, v in oh.items():
                self.assertEqual(v, ph[k])
            self.assertFalse([k for k in oh if ".self_attn.o_proj." in k and int(k.split(".")[3]) in KIND])
        # the rest are the parent's files, hard-linked
        for name in ("model-00001-of-00004.safetensors", "model-00004-of-00004.safetensors", "config.json",
                     "tokenizer.json", "quantization_config.json"):
            self.assertTrue(os.path.samefile(self.parent / name, self.out / name), name)
        self.assertFalse((self.out / ".revision").exists(), "served as MODEL_SOURCE=local, not a download")
        # what TensorFold's loader checks: every shard the index names parses, no tensors overlap, every name
        # resolves, and no edited layer still has a .trellis anywhere in those files
        names = {}
        for shard in set(wm.values()):
            n, header, raw = read_st(self.out / shard)
            ends = sorted((v["data_offsets"] for k, v in header.items() if k != "__metadata__"))
            for (a1, b1), (a2, _) in zip(ends, ends[1:]):
                self.assertLessEqual(b1, a2)
            self.assertLessEqual(ends[-1][1], len(raw) - 8 - n)
            names.update({k: shard for k in header if k != "__metadata__"})
        for k, shard in wm.items():
            self.assertEqual(names[k], shard)
        for i in range(15, 18):
            self.assertNotIn((m.MODULE % i) + ".trellis", names)
        meta = json.loads((self.out / m.INDEX).read_text())["metadata"]
        self.assertNotEqual(meta["total_size"], 123456)
        # the token went to the Hugging Face side only; the signed addresses got the byte ranges without it
        for path, auth, rng in FakeGatedHub.seen:
            if path.startswith("/cdn/"):
                self.assertIsNone(auth, path)
                self.assertTrue(rng and rng.startswith("bytes="), path)
            else:
                self.assertEqual(auth, f"Bearer {TOKEN}")
        self.assertFalse([p for p, _, r in FakeGatedHub.seen if p.startswith("/cdn/") and r is None],
                         "never a whole shard")
        # a second run sees the stamp and fetches nothing
        FakeGatedHub.seen.clear()
        self.assertIn("already built", self.build())
        self.assertEqual(FakeGatedHub.seen, [])

    def test_no_token_or_a_refused_one_says_what_to_do(self):
        os.environ.pop("HF_TOKEN")
        self.assertIn("Responsible Use Agreement", self.build_fails())
        os.environ["HF_TOKEN"] = TOKEN
        FakeGatedHub.refuse = 403
        log = self.build_fails()
        self.assertIn("403", log)
        self.assertIn("accepted the terms", log)
        FakeGatedHub.refuse = 401
        self.assertIn("401", self.build_fails())

    def test_a_tensor_that_does_not_match_its_hash_is_refused(self):
        shard = DONOR_SHARDS[1]
        n, header, raw = read_st(self.tmp / shard)
        a, b = header[(self.mod.MODULE % 17) + ".weight"]["data_offsets"]
        bad = bytearray(raw)
        bad[8 + n + a] ^= 0xFF
        FakeGatedHub.files[shard] = bytes(bad)
        self.assertIn("layer 17's o_proj does not match", self.build_fails())

    def test_a_metadata_file_that_is_not_the_pinned_one_is_refused(self):
        FakeGatedHub.files[self.mod.META] = self.files[self.mod.META].replace(b"edited", b"editex")
        self.assertIn("is not the pinned file", self.build_fails())

    def test_another_parent_is_refused(self):
        (self.parent / ".revision").write_text("0" * 40)
        self.assertIn("is not the 2.5bpw checkpoint", self.build_fails())

    def test_a_donor_of_another_shape_is_refused(self):
        self.mod.LAYERS = range(15, 16)
        KIND_SAVED = KIND[15]
        try:
            KIND[15] = 32                    # the parent says 64 inputs; build a parent that disagrees
            self.setUp_parent_layer15_k32()
            self.assertIn("the parent's o_proj is", self.build_fails())
        finally:
            KIND[15] = KIND_SAVED

    def setUp_parent_layer15_k32(self):
        m = self.mod
        shard = self.parent / "model-00002-of-00004.safetensors"
        n, header, raw = read_st(shard)
        header[(m.MODULE % 15) + ".trellis"]["shape"] = [2, 1, 80]
        text = json.dumps(header).encode()
        text += b" " * (n - len(text)) if len(text) <= n else b""
        self.assertEqual(len(text), n)
        shard.write_bytes(raw[:8] + text + raw[8 + n:])

    def test_an_interrupted_build_resumes_where_it_stopped(self):
        m = self.mod
        # layer 17's range fails every time: layers 15 and 16 are kept, the run stops
        n, header, _ = read_st(self.tmp / DONOR_SHARDS[1])
        a, b = header[(m.MODULE % 17) + ".weight"]["data_offsets"]
        FakeGatedHub.fail_ranges = {f"bytes={8 + n + a}-{8 + n + b - 1}"}
        self.assertIn("layer 17", self.build_fails())
        progress = json.loads((Path(str(self.out) + ".partial") / ".ablit-progress.json").read_text())
        self.assertEqual(progress["tensors"], [15, 16])
        FakeGatedHub.fail_ranges, FakeGatedHub.seen = set(), []
        self.build()
        ranges = [r for p, _, r in FakeGatedHub.seen if p.startswith("/cdn/") and r]
        self.assertIn(f"bytes={8 + n + a}-{8 + n + b - 1}", ranges)
        n0, h0, _ = read_st(self.tmp / DONOR_SHARDS[0])
        a0, b0 = h0[(m.MODULE % 15) + ".weight"]["data_offsets"]
        self.assertNotIn(f"bytes={8 + n0 + a0}-{8 + n0 + b0 - 1}", ranges, "layer 15 is not fetched again")
        self.assertEqual(tensor_bytes(self.out / m.NEW_SHARD, (m.MODULE % 17) + ".weight"), self.donor_o[17])

    def test_a_shard_the_metadata_does_not_name_is_found_in_the_index(self):
        m = self.mod
        meta = json.loads(self.files[m.META])
        for r in meta["edited"]:
            r.pop("shard")
        raw = json.dumps(meta).encode()
        FakeGatedHub.files[m.META] = raw
        m.META_BYTES, m.META_BLOB = len(raw), m.git_blob(raw)
        self.assertIn(f"reading the Ablit repository's {m.INDEX}", self.build())
        self.assertEqual(tensor_bytes(self.out / m.NEW_SHARD, (m.MODULE % 16) + ".weight"), self.donor_o[16])


# ── the engine's switch fetch, for a recipe-script card ──

class SwitchFetchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="swapper-fetch-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cfg = self.tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        self.eng = Engine(cfg, self.tmp / "state", catalog_path=CATALOG_PATH, conf_dir=self.tmp)
        self.done = self.tmp / "overlay" / ".stamp"
        self.count = self.tmp / "runs"
        script = ("import pathlib, sys, os\n"
                  "c = pathlib.Path(sys.argv[2]); c.write_text(str(int(c.read_text() or 0) + 1) if c.exists() else '1')\n"
                  "assert os.environ.get('HF_TOKEN') == 'hf_x', 'the token reaches the fetch'\n"
                  "p = pathlib.Path(sys.argv[1]); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('ok')\n")
        self.card = {"key": "toy", "title": "Toy", "kind": "recipe-script", "dir": str(self.tmp), "run_as": "user",
                     "switches_on": {"ablit": True},
                     "switches": [{"name": "ablit", "label": "Abliterated", "needs_hf_token": True,
                                   "gated_repo": "x/y",
                                   "fetch": {"cmd": [sys.executable, "-I", "-c", script, str(self.done),
                                                     str(self.count)],
                                             "done": str(self.done), "what": "overlay build",
                                             "say": "building it", "said": "overlay built."}}]}

    def test_it_runs_once_as_the_recipe_user_and_says_so(self):
        job = Job("toy", None, ["start"])
        self.eng._fetch_switch_checkpoints(self.card, "/nowhere", {"HF_TOKEN": "hf_x"}, job)
        self.assertEqual(self.done.read_text(), "ok")
        said = " ".join(line for _, line in job.log)
        self.assertIn("Abliterated: building it", said)
        self.assertIn("Abliterated: overlay built.", said)
        self.eng._fetch_switch_checkpoints(self.card, "/nowhere", {"HF_TOKEN": "hf_x"}, job)
        self.assertEqual(self.count.read_text(), "1", "a built overlay is not built again")

    def test_without_a_token_it_stops_before_running(self):
        self.eng.hf_token = lambda: None
        with self.assertRaises(SwapFailed) as e:
            self.eng._fetch_switch_checkpoints(self.card, "/nowhere", {}, Job("toy", None, ["start"]))
        self.assertIn("token", str(e.exception))
        self.assertFalse(self.count.exists())

    def test_a_failed_build_says_what_failed(self):
        self.card["switches"][0]["fetch"]["cmd"] = [sys.executable, "-I", "-c", "import sys; print('nope'); sys.exit(3)"]
        with self.assertRaises(SwapFailed) as e:
            self.eng._fetch_switch_checkpoints(self.card, "/nowhere", {"HF_TOKEN": "hf_x"}, Job("toy", None, ["s"]))
        self.assertIn("the overlay build failed (exit 3)", str(e.exception))
        self.assertIn("nope", str(e.exception))
        self.assertIn("huggingface.co/x/y", str(e.exception))

    def test_the_recipe_script_start_runs_it_first(self):
        eng = self.eng
        key = "glm53"
        eng.models[key] = {**eng.preview(key, None, {"ablit": True})}
        calls = []

        def fetch(m, home, env, job):
            calls.append((m["switches_on"].get("ablit"), env.get("MODEL_DIR")))
            raise SwapFailed("stop here")
        eng._fetch_switch_checkpoints = fetch
        with self.assertRaises(SwapFailed):
            eng.start_model(key, Job(key, None, ["start"]))
        self.assertEqual(calls, [(True, "/home/pat/.cache/glm53-single-spark/model-ablit")])


if __name__ == "__main__":
    unittest.main()
