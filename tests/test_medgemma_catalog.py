"""Tests for the MedGemma 2 card (Unsloth's GGUFs of Google's medical Gemma 4 on llama.cpp b12973): the Medical label,
the builds Options… offers, the thinking switch, the llama-server command and the not-for-clinical-use notes.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import hardware  # noqa: E402
import memplan  # noqa: E402
from engine import Engine  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"
CATALOG = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
CARD = CATALOG["models"]["medgemma2"]


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


class MedGemmaTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="swapper-medgemma-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        self.eng = Engine(cfg, tmp / "state", catalog_path=CATALOG_PATH, conf_dir=tmp)

    def test_the_card_carries_the_medical_label(self):
        self.assertEqual(CARD["category"], "medical")
        summary = self.eng.model_summary("medgemma2", self.eng.models["medgemma2"], False, False, None, {})
        self.assertEqual(summary["category"], "medical")
        js = (ROOT / "swapper" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn('const CATEGORY_LABEL = { medical: "Medical" };', js)

    def test_the_server_command(self):
        args = self.eng.docker_args(self.eng.models["medgemma2"])
        self.assertIn("swapper/llama-cpp-cuda:b12973", args)
        model = args[args.index("--model") + 1]
        self.assertTrue(model.endswith("/medgemma-2-26B-A4B-it-UD-Q8_K_XL.gguf"))
        self.assertTrue(args[args.index("--mmproj") + 1].endswith("/mmproj-F16.gguf"))
        for flag, v in (("--temp", "1.0"), ("--top-p", "0.95"), ("--top-k", "64"), ("--min-p", "0.0"),
                        ("--ctx-size", "131072"), ("--chat-template-kwargs", '{"enable_thinking":false}')):
            self.assertEqual(args[args.index(flag) + 1], v)
        self.assertIn("--jinja", args)
        on = self.eng.docker_args(self.eng.preview("medgemma2", None, {"thinking": True}))
        self.assertEqual(on[on.index("--chat-template-kwargs") + 1], '{"enable_thinking":true}')

    def test_the_builds_options_offers(self):
        builds = Engine.builds_of(CARD)
        self.assertEqual(set(builds), {"q8", "q4", "bf16", "e4b"})
        e4b = self.eng.docker_args(self.eng.preview("medgemma2", None, {}, build="e4b")) \
            if "build" in Engine.preview.__code__.co_varnames else None
        for name, b in builds.items():
            if b.get("own"):
                continue
            f = b["fields"]
            self.assertIn("--model", f["arg_slots"]["model"])
            snap = next(s for s in f["install"]["steps"] if s["do"] == "hf_snapshot")
            self.assertRegex(snap["revision"], r"^[0-9a-f]{40}$")
            self.assertIn(snap["revision"], f["arg_slots"]["model"][1])
            m = {**CARD, **{k: v for k, v in f.items() if k != "install"}}
            for c in CARD["contexts"]:
                self.assertFalse(memplan.memory_plan(m, hardware.NVIDIA_GB10, c["tokens"])["over"], (name, c["label"]))
        if e4b is not None:
            self.assertTrue(e4b[e4b.index("--model") + 1].endswith("/medgemma-2-E4B-it-UD-Q8_K_XL.gguf"))

    def test_the_notes_say_it_is_not_for_clinical_use(self):
        notes = " ".join(CARD["notes"])
        self.assertIn("Not for clinical use", notes)
        self.assertIn("Health AI Developer Foundations", notes)


if __name__ == "__main__":
    unittest.main()
