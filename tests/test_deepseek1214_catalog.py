"""Tests for the DeepSeek V4.1 Flash 1214 card (Unsloth's UD-IQ1_S GGUF on llama.cpp b12973, as their guide at
unsloth.ai/docs/models/deepseek-v4.1-flash runs it): the pinned download, the llama-server command (experts on the CPU
side, the Engram table read on demand), the windows, the DSpark switch and the memory figures.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import re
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
CARD = CATALOG["models"]["deepseek1214"]
REPO, REV = "unsloth/DeepSeek-V4.1-Flash-1214-GGUF", "d84dcdef7b153330554f89c54070152486b12b8f"


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


class DeepSeek1214Tests(unittest.TestCase):
    def test_where_it_goes_and_how_it_runs(self):
        models = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        self.assertNotIn("deepseek1214", config.merge(site(), CATALOG, hardware.AMD_STRIX_HALO)["models"])
        m = models["deepseek1214"]
        self.assertEqual((m["kind"], m["served_id"], m["context"]), ("docker", "deepseek-v4.1-flash-1214", 131072))
        run = m["docker_run"]
        self.assertIn("swapper/llama-cpp-cuda:b12973", run, "the llama.cpp build this box already makes")
        model = run[run.index("--model") + 1]
        self.assertIn(f"models--unsloth--DeepSeek-V4.1-Flash-1214-GGUF/snapshots/{REV}/UD-IQ1_S/", model)
        self.assertTrue(model.endswith("-00001-of-00005.gguf"), "llama.cpp finds the other shards, the Engram table too")
        # the guide's Engram handling, and the routed experts mapped on the CPU side so the page cache holds them
        for flag in ("--cpu-moe", "--jinja", "--flash-attn"):
            self.assertIn(flag, run)
        self.assertEqual(run[run.index("--load-mode") + 1], "mmap")
        self.assertEqual(run[run.index("--lazy-mode") + 1], "on")
        self.assertEqual(run[run.index("--override-tensor") + 1], "per_layer_token_embd.weight=CPU")
        # DeepSeek's sampling: temperature 1.0, top_p 1.0, no top-k or min-p
        for flag, v in (("--temp", "1.0"), ("--top-p", "1.0"), ("--top-k", "0"), ("--min-p", "0.0")):
            self.assertEqual(run[run.index(flag) + 1], v)
        self.assertEqual(run[run.index("--api-key") + 1], "sk-test")
        self.assertEqual(run[run.index("--host") + 1], "127.0.0.1")
        self.assertIs(m["own_key"], True)

    def test_the_pinned_download_has_only_what_it_runs(self):
        inst = CARD["install"]
        snap = next(s for s in inst["steps"] if s["do"] == "hf_snapshot")
        self.assertEqual((snap["repo"], snap["revision"]), (REPO, REV))
        self.assertEqual(snap["include"], ["UD-IQ1_S/*", "mmproj-BF16.gguf", "dspark-DeepSeek-V4.1-Flash-1214-Q8_0.gguf"])
        self.assertIn({"do": "docker_build", "build": "llamacpp-cuda"}, inst["steps"])
        self.assertGreaterEqual(inst["size_gb"], 242)
        ready = next(r for r in inst["ready"] if "hf_snapshot" in r)
        self.assertEqual(ready["include"], snap["include"])

    def test_windows_and_the_dspark_switch(self):
        tmp = Path(tempfile.mkdtemp(prefix="swapper-ds1214-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        eng = Engine(cfg, tmp / "state", catalog_path=CATALOG_PATH, conf_dir=tmp)
        args = eng.docker_args(eng.models["deepseek1214"])
        self.assertEqual(args[args.index("--ctx-size") + 1], "131072")
        self.assertNotIn("--spec-type", args, "DSpark is off by default")
        big = eng.docker_args(eng.preview("deepseek1214", 1048576, {"dspark": True}))
        self.assertEqual(big[big.index("--ctx-size") + 1], "1048576")
        self.assertEqual(big[big.index("--spec-type") + 1], "draft-dspark")
        self.assertTrue(big[big.index("-md") + 1].endswith("/dspark-DeepSeek-V4.1-Flash-1214-Q8_0.gguf"),
                        "the 1214 drafter, never 1017's")
        self.assertFalse([a for a in args + big if re.search(r"\{\{", a)])

    def test_the_memory_plan_fits(self):
        mem = CARD["memory"]
        self.assertEqual(mem["weights_gib"], 95.0, "what the page cache keeps of the ~114 GiB of mapped experts")
        self.assertIn("113.98 GiB", mem["source"])
        self.assertNotIn("kv_basis", mem, "llama.cpp allocates a window for each chat")
        drafter = {**CARD, "memory": {**mem, **CARD["switches"][0]["memory"]}}
        for c in CARD["contexts"]:
            for card in (CARD, drafter):
                plan = memplan.memory_plan(card, hardware.NVIDIA_GB10, c["tokens"])
                self.assertFalse(plan["over"], c["label"])

    def test_the_notes(self):
        notes = " ".join(CARD["notes"])
        for words in ("1214", "UD-IQ1_S", "--cpu-moe", "enable_thinking", "1017", "b12973"):
            self.assertIn(words, notes)


if __name__ == "__main__":
    unittest.main()
