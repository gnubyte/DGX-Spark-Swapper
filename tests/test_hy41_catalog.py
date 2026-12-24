"""Tests for the Hy4.1 Flash card (Xylolabs' Q4_K_M GGUF on llama.cpp's b13681 release): the pinned download, its own
image, the llama-server command, the windows, the thinking switch and the memory figures.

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

import config  # noqa: E402
import hardware  # noqa: E402
import memplan  # noqa: E402
from engine import Engine  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"
CATALOG = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
CARD = CATALOG["models"]["hy41flash"]
BUILD = CATALOG["builds"]["llamacpp-cuda-b13681"]
REPO, REV = "Xylolabs/Hy4.1-flash-GGUF", "4c5855438e436c1d61fecad91c765da255725965"
IMAGE = "swapper/llama-cpp-cuda:b13681"
FILES = ["Hy4.1-flash-Q4_K_M-00001-of-00002.gguf", "Hy4.1-flash-Q4_K_M-00002-of-00002.gguf",
         "mmproj-Hy4.1-flash-BF16.gguf"]
GIB = 2 ** 30


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


class Hy41FlashTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="swapper-hy41-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        self.eng = Engine(cfg, tmp / "state", catalog_path=CATALOG_PATH, conf_dir=tmp)

    def test_where_it_goes(self):
        self.assertIn("hy41flash", config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"])
        self.assertNotIn("hy41flash", config.merge(site(), CATALOG, hardware.AMD_STRIX_HALO)["models"])
        self.assertIs(CARD["experimental"], True)
        self.assertEqual(CARD["inputs"], ["images"])

    def test_it_has_its_own_image_and_the_other_cards_keep_theirs(self):
        shared = CATALOG["builds"]["llamacpp-cuda"]
        self.assertEqual(shared["args"]["LLAMA_TAG"], "b12973")
        self.assertEqual((BUILD["image"], BUILD["args"]["LLAMA_TAG"]), (IMAGE, "b13681"))
        self.assertEqual(BUILD["dockerfile"], shared["dockerfile"])
        for k in ("LLAMA_SHA256", "CUDART_SHA256"):
            self.assertRegex(BUILD["args"][k], r"^[0-9a-f]{64}$")
            self.assertNotEqual(BUILD["args"][k], shared["args"][k])
        self.assertEqual([k for k, m in CATALOG["models"].items() if IMAGE in (m.get("docker_run") or [])], ["hy41flash"])

    def test_the_pinned_download(self):
        inst = CARD["install"]
        snap = next(s for s in inst["steps"] if s["do"] == "hf_snapshot")
        self.assertEqual((snap["repo"], snap["revision"], snap["include"]), (REPO, REV, FILES))
        self.assertIn({"do": "docker_build", "build": "llamacpp-cuda-b13681"}, inst["steps"])
        self.assertIn({"hf_snapshot": REPO, "revision": REV, "include": FILES}, inst["ready"])
        self.assertIn({"docker_image_or_container": IMAGE, "container": CARD["container"]}, inst["ready"])
        self.assertGreater(inst["size_gb"], 135)
        self.assertEqual(Engine.model_hf_repos(CARD), [REPO])

    def test_the_server_command(self):
        args = self.eng.docker_args(self.eng.models["hy41flash"])
        self.assertIn(IMAGE, args)
        snap = f"/root/.cache/huggingface/hub/models--Xylolabs--Hy4.1-flash-GGUF/snapshots/{REV}/"
        for flag, v in (("--model", snap + FILES[0]), ("--mmproj", snap + FILES[2]), ("--ctx-size", "131072"),
                        ("--lazy-mode", "on"), ("--load-mode", "dio"), ("--parallel", "1"), ("--cache-ram", "2048"),
                        ("--temp", "0.9"), ("--top-p", "1.0"), ("--top-k", "0"), ("--min-p", "0.0"),
                        ("--alias", "hy4.1-flash"), ("--api-key", "sk-test"), ("--host", "127.0.0.1")):
            self.assertEqual(args[args.index(flag) + 1], v, flag)
        self.assertFalse([a for a in args if "{{" in a])

    def test_thinking_takes_only_the_two_efforts_the_template_knows(self):
        for on, effort in ((True, "high"), (False, "no_think")):
            args = self.eng.docker_args(self.eng.preview("hy41flash", None, {"thinking": on}))
            self.assertEqual(json.loads(args[args.index("--chat-template-kwargs") + 1]), {"reasoning_effort": effort})
        self.assertEqual(CARD["template_kwargs"], {"reasoning_effort": "no_think"}, "the speed check's request")

    def test_the_windows_fit(self):
        mem = CARD["memory"]
        self.assertAlmostEqual(97812945920 / GIB, mem["weights_gib"], places=2)
        self.assertAlmostEqual(1044397760 / GIB, mem["mmproj_gib"], places=2)
        self.assertEqual(mem["kv_bytes_per_token"], 12 * (576 + 256) * 2, "12 full-window layers: latent and index rows")
        self.assertEqual([c["tokens"] for c in CARD["contexts"]], [65536, 131072, 262144])
        for c in CARD["contexts"]:
            m = self.eng.preview("hy41flash", c["tokens"], {})
            args = self.eng.docker_args(m)
            self.assertEqual(args[args.index("--ctx-size") + 1], str(c["tokens"]))
            plan = memplan.memory_plan(m, hardware.NVIDIA_GB10, c["tokens"])
            self.assertFalse(plan["over"], c["label"])
            engine = next(p["gib"] for p in plan["parts"] if p["part"] == "engine")
            self.assertGreater(engine, 8, "room for the compute buffers and the host")
            self.assertLessEqual(plan["need_gib"], 110, "a Spark with nothing else loaded has this much free")

    def test_the_notes(self):
        notes = " ".join(CARD["notes"])
        for words in ("not yet run on a Spark", "Tencent Hy License", "US$50 million", "b13681", "DFly2.1", "no_think"):
            self.assertIn(words, notes)


if __name__ == "__main__":
    unittest.main()
