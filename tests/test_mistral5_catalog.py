"""Tests for the Mistral 5 Nano card (Mistral's NemoChonk-Nano-95B-A7B-Preview in loom-fun's MXFP4_MOE GGUF, on a
llama.cpp built from the commit that added the architecture): the pinned files and build, the llama-server command,
the reasoning-effort and MTP switches, the windows, the memory figures and the license note. Mistral 5 Flash has no
card: its smallest published quantization (196 GiB) doesn't fit one Spark.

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
CARD = CATALOG["models"]["mistral5nano"]
BUILD = CATALOG["builds"]["llamacpp-nemochonk"]

REPO = "loom-fun/NemoChonk-Nano-95B-A7B-Preview-GGUF"
REV = "64d2042e3ac9b91ec9b0db412442d1ec0706d785"
MAIN = "NemoChonk-Nano-95B-A7B-Preview-MXFP4_MOE.gguf"
MTP = "mtp-NemoChonk-Nano-95B-A7B-Preview-MXFP4_MOE.gguf"
MMPROJ = "mmproj-NemoChonk-Nano-95B-A7B-Preview-BF16.gguf"
LLAMA_COMMIT = "80ca635e13fe0baadbb82861e5937b0400ce7ba2"   # ggml-org/llama.cpp#35028's merge: the nemochonk arch
IMAGE = "swapper/llama-cpp-cuda:nemochonk-80ca635"


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


class MistralFiveNanoTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="swapper-mistral5-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        self.eng = Engine(cfg, tmp / "state", catalog_path=CATALOG_PATH, conf_dir=tmp)

    def test_the_card_and_where_it_goes(self):
        models = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        self.assertIn("mistral5nano", models)
        self.assertNotIn("mistral5nano", config.merge(site(), CATALOG, hardware.AMD_STRIX_HALO)["models"])
        self.assertNotIn("mistral5flash", CATALOG["models"], "Flash's smallest quant (196 GiB) doesn't fit a Spark")
        m = models["mistral5nano"]
        self.assertEqual((m["kind"], m["container"], m["served_id"]),
                         ("docker", "swapper-mistral-5-nano", "mistral-5-nano"))
        self.assertIs(m["experimental"], True)
        self.assertIs(m["vision"], True)
        self.assertEqual(m["inputs"], ["images"])
        self.assertTrue(memplan.llama_cpp(m), "the memory view counts it as llama.cpp (allocates what it loads)")
        orders = [x["order"] for x in CATALOG["models"].values() if "order" in x]
        self.assertEqual(orders.count(CARD["order"]), 1)

    def test_the_build_is_the_commit_that_added_the_architecture(self):
        self.assertEqual(BUILD["image"], IMAGE)
        self.assertEqual(BUILD["args"]["LLAMA_COMMIT"], LLAMA_COMMIT)
        self.assertRegex(BUILD["args"]["LLAMA_SRC_SHA256"], r"^[0-9a-f]{64}$")
        df = "\n".join(BUILD["dockerfile"])
        self.assertIn('sha256sum -c -', df, "the source is checked before it's unpacked")
        self.assertIn("test -f /src/src/models/nemochonk.cpp", df, "the source really has the architecture")
        self.assertIn("-DCMAKE_CUDA_ARCHITECTURES=121a-real", df, "the GB10 alone, with its Blackwell FP4 path")
        self.assertIn("-j 8", df, "bounded compile jobs: the build mustn't starve a model that's serving")
        self.assertIn("-DLLAMA_USE_PREBUILT_UI=OFF", df, "no unpinned web-UI download inside the build")
        # libggml-cuda calls the driver (cuMem*), and a docker build has no libcuda.so.1: link as llama.cpp's own
        # CUDA Dockerfile does and let --gpus all provide it at run time
        self.assertIn("-DCMAKE_EXE_LINKER_FLAGS=-Wl,--allow-shlib-undefined", df)
        for base in re.findall(r"^FROM (\S+)", df, re.M):
            self.assertRegex(base, r"@sha256:[0-9a-f]{64}$", "base images pinned by digest")
        self.assertGreaterEqual(BUILD["mem_gb"], 16, "the build refuses to start without free memory")
        self.assertEqual(df.count("ENTRYPOINT"), 1)
        self.assertIn('"/app/llama-server"', df)
        # the shared llama.cpp build is untouched: every other card keeps its image
        self.assertEqual(CATALOG["builds"]["llamacpp-cuda"]["args"]["LLAMA_TAG"], "b12973")

    def test_the_install_downloads_only_the_pinned_files(self):
        inst = CARD["install"]
        self.assertEqual(inst["requires"], ["docker"])
        snap = next(s for s in inst["steps"] if s["do"] == "hf_snapshot")
        self.assertEqual((snap["repo"], snap["revision"]), (REPO, REV))
        self.assertEqual(sorted(snap["include"]), sorted([MAIN, MMPROJ, MTP]))
        self.assertIn({"do": "docker_build", "build": "llamacpp-nemochonk"}, inst["steps"])
        self.assertIn({"docker_image_or_container": IMAGE, "container": CARD["container"]}, inst["ready"])
        self.assertIn({"hf_snapshot": REPO, "revision": REV, "include": snap["include"]}, inst["ready"])
        self.assertEqual(Engine.model_hf_repos(CARD), [REPO])
        self.assertEqual(CARD["footprint"]["hf"], [REPO])

    def test_the_server_command(self):
        args = self.eng.docker_args(self.eng.models["mistral5nano"])
        self.assertIn(IMAGE, args)
        snap = f"/root/.cache/huggingface/hub/models--loom-fun--NemoChonk-Nano-95B-A7B-Preview-GGUF/snapshots/{REV}/"
        self.assertEqual(args[args.index("--model") + 1], snap + MAIN)
        self.assertEqual(args[args.index("--mmproj") + 1], snap + MMPROJ)
        # Mistral's sampling: temperature 1.0, top_p 1.0, min_p 0.005 (llama.cpp's default top_k 40 turned off)
        for flag, v in (("--temp", "1.0"), ("--top-p", "1.0"), ("--top-k", "0"), ("--min-p", "0.005"),
                        ("--ctx-size", "262144"), ("--parallel", "4"), ("--alias", "mistral-5-nano"),
                        ("--chat-template-kwargs", '{"reasoning_effort":"high"}'), ("--api-key", "sk-test"),
                        ("--host", "127.0.0.1")):
            self.assertEqual(args[args.index(flag) + 1], v, flag)
        for flag in ("--jinja", "--kv-unified", "--no-webui"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("-ub") + 1], "2048")
        self.assertEqual((args[args.index("--ctx-checkpoints") + 1], args[args.index("--cache-ram") + 1]), ("8", "4096"),
                         "llama-server's host-side caches are bounded: they live in the same unified memory")
        self.assertEqual(args.count("-ub"), 1)
        one_m = self.eng.docker_args(self.eng.preview("mistral5nano", 1048576, {}))
        self.assertEqual(one_m[one_m.index("-ub") + 1], "512",
                         "at 1M the sparse-attention index buffers grow with the window times the batch")
        self.assertNotIn("--spec-type", args, "no drafts unless the MTP switch is on")

    def test_the_switches(self):
        by = {s["name"]: s for s in CARD["switches"]}
        self.assertEqual(set(by), {"thinking", "mtp"})
        quick = self.eng.docker_args(self.eng.preview("mistral5nano", None, {"thinking": False}))
        self.assertEqual(quick[quick.index("--chat-template-kwargs") + 1], '{"reasoning_effort":"low"}',
                         "the template accepts only low, high or max")
        self.assertIs(by["mtp"]["default"], False)
        mtp = self.eng.docker_args(self.eng.preview("mistral5nano", None, {"mtp": True}))
        self.assertEqual(mtp[mtp.index("--spec-type") + 1], "draft-mtp")
        self.assertTrue(mtp[mtp.index("--spec-draft-model") + 1].endswith("/" + MTP),
                        "the merged code loads the MTP head only as a separate draft model")
        self.assertEqual(mtp[mtp.index("--spec-draft-n-max") + 1], "1", "one draft: deeper slows prose")
        self.assertEqual(mtp[mtp.index("--spec-draft-n-ubatch") + 1], "512")
        self.assertEqual(by["mtp"]["memory"], {"draft_gib": 3.6})
        # the speed check's request: the template ignores enable_thinking, so it asks for the least reasoning there is
        self.assertEqual(CARD["template_kwargs"], {"reasoning_effort": "low"})
        detail = by["thinking"]["detail"]
        self.assertNotIn("turns reasoning off", detail)
        self.assertIn("none or off is taken as high", detail)

    def test_the_windows(self):
        self.assertEqual([c["tokens"] for c in CARD["contexts"]], [131072, 262144, 1048576])
        self.assertEqual(CARD["context"], 262144)
        self.assertIn(CARD["context"], [c["tokens"] for c in CARD["contexts"]])
        one_m = CARD["contexts"][-1]
        self.assertIn("verified", one_m["detail"])
        self.assertIs(one_m["pictures"], False)
        self.assertEqual(CARD["openclaw_context"], CARD["context"])

    def test_the_memory_figures(self):
        mem = CARD["memory"]
        self.assertEqual((mem["weights_gib"], mem["mmproj_gib"]), (49.72, 3.14))
        self.assertAlmostEqual(53382550176 / 2 ** 30, mem["weights_gib"], places=2)
        self.assertEqual(mem["kv_bytes_per_token"], 10240, "8 attention blocks x (256 K + 256 V + 128 index) x 2 B")
        self.assertEqual((mem["state_mib"], mem["streams"], mem["kv_shared"]), (54, 4, True),
                         "four chats of linear-attention state, one shared KV window")
        self.assertEqual(CARD["contexts"][-1]["add_free_gib"], 14)
        self.assertEqual(CARD["speed_model"]["read_gb_per_token"], 5.5)
        for tokens in (131072, 262144, 1048576):
            m = self.eng.preview("mistral5nano", tokens, {"mtp": True})
            plan = memplan.memory_plan(m, hardware.NVIDIA_GB10, tokens)
            self.assertFalse(plan["over"], tokens)
            self.assertLessEqual(plan["need_gib"], 121 - 30, "leaves the host a wide margin, even at 1M with drafts")

    def test_the_notes_say_what_matters(self):
        notes = " ".join(CARD["notes"])
        for words in ("Mistral 5 Ecosystem Open-Weight License", "Model-as-a-Service", "1 billion",
                      "35028", "80ca635e", "193K", "Flash", "doesn't fit one Spark", "KLD", "min_p 0.005",
                      "24 GiB of free memory", "FP8-grid master", "none or off runs at high"):
            self.assertIn(words, notes)


if __name__ == "__main__":
    unittest.main()
