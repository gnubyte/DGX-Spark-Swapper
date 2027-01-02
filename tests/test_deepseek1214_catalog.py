"""DeepSeek V4.1 Flash 1214 on MiaAI-Lab's one-DGX-Spark TensorFold recipe v2.0.0.

The card keeps the old llama.cpp card's model/provider IDs but changes the engine completely:
pinned EXL3 weights, all preparation at install, a dedicated headless host with spark-attic,
and a full 1M shared KV pool with DSpark and native CUDA Vision.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import config  # noqa: E402
import engine as engine_mod  # noqa: E402
import fetch  # noqa: E402
import hardware  # noqa: E402
import memplan  # noqa: E402
from engine import Engine  # noqa: E402
from storage import Storage  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"
CATALOG = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
CARD = CATALOG["models"]["deepseek1214"]
RECIPE = "https://github.com/MiaAI-Lab/DeepSeek-V4.1-Flash-1214-One-DGX-Spark"
RECIPE_REV = "6616215d1fa7adffe036d8bb5404448e3537d066"
MODEL_REPO = "Mia-AiLab/DeepSeek-V4.1-Flash-1214-One-DGX-Spark"
MODEL_REV = "79cfc0c795b7a4035e0ea4f74bc79d8fd47cb7a0"
ENGRAM_REPO = "deepseek-ai/DeepSeek-V4.1-Flash-1214"
ENGRAM_REV = "1589ebaad349c28fa53ee02584ff0b48c1728522"
ENGRAM_INCLUDE = ["config.json", "model.safetensors.index.json",
                  "model-00047-of-00048.safetensors", "model-00048-of-00048.safetensors"]


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


class DeepSeek1214Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="swapper-ds1214-tf-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cfg = self.tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        self.eng = Engine(cfg, self.tmp / "state", catalog_path=CATALOG_PATH, conf_dir=self.tmp)
        self.m = self.eng.models["deepseek1214"]

    def test_the_card_keeps_its_ids_but_runs_the_new_engine(self):
        models = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        self.assertNotIn("deepseek1214", config.merge(site(), CATALOG, hardware.AMD_STRIX_HALO)["models"])
        m = models["deepseek1214"]
        self.assertEqual((m["kind"], m["served_id"], m["context"]),
                         ("recipe-script", "deepseek-v4.1-flash-1214", 1048576))
        self.assertEqual((m["container"], m["openclaw_provider"]),
                         ("dsv41-1017-exl3-tf", "deepseek1214"))
        self.assertEqual(m["legacy_containers"], ["swapper-deepseek-v41-flash-1214"])
        self.assertEqual(m["repo"], RECIPE)
        self.assertEqual(m["start"], ["bash", "./start.sh", "--allowed-host", "127.0.0.1"])
        self.assertEqual(m["stop"], ["bash", "./stop.sh"])
        self.assertEqual(m["run_as"], "user")
        self.assertEqual(m["host_preflight"], "dsv41")
        self.assertEqual(m["inputs"], ["images"])
        self.assertTrue(m["vision"])
        self.assertTrue(m["anthropic_api"])
        self.assertFalse(m["own_key"], "loopback plus the keyed HTTPS front, like the 1017 card")
        self.assertIs(m["experimental"], True)
        self.assertFalse(m.get("contexts"), "the recipe's one fully prepared configuration")
        self.assertFalse(m.get("switches"), "VISION=0 / DRAFTS=0 would need another preparation")
        self.assertGreaterEqual(m["min_free_gib"], 110)
        self.assertGreaterEqual(m["start_timeout_s"], 2400)

    def test_launch_is_offline_loopback_prepared_and_attic_required(self):
        env = self.m["env"]
        expected = {
            "HOST": "127.0.0.1", "SERVED_NAME": "deepseek-v4.1-flash-1214",
            "MODEL_REPO": MODEL_REPO, "MODEL_DIR": "/home/pat/models/hf/" + MODEL_REPO.rsplit("/", 1)[1],
            "ENGRAM_ID": ENGRAM_REPO, "ENGRAM_REVISION": ENGRAM_REV,
            "ENGRAM_SOURCE_DIR": "/home/pat/models/hf/DeepSeek-V4.1-Flash-1214",
            "AUTO_DOWNLOAD": "0", "HF_HUB_OFFLINE": "1", "PREPARE": "0",
            "CONTEXT": "1048576", "POOL_TOKENS": "1048576", "MAX_TOKENS": "131072",
            "PARALLEL": "4", "DRAFTS": "0", "VISION": "1", "VISION_NATIVE": "1", "ATTIC": "1",
            "DROP_CACHES": "auto", "COMPACT_MEMORY": "auto",
        }
        for key, value in expected.items():
            self.assertEqual(env.get(key), value, key)
        self.assertNotIn("API_KEY", env, "the recipe must not generate a second, unknown API key")
        self.assertEqual(re.findall(r"\{\{[A-Z_]+\}\}", json.dumps(self.m)), [])

    def test_the_pinned_downloads_and_all_preparation_happen_at_install(self):
        inst = CARD["install"]
        self.assertEqual(inst["requires"], ["git", "docker", "dsv41_host", "ssl"])
        self.assertGreaterEqual(inst["size_gb"], 600)
        self.assertIn("600 GiB", inst["note"])
        steps = inst["steps"]
        git = steps[0]
        self.assertEqual((git["do"], git["url"], git["ref"]), ("git", RECIPE + ".git", RECIPE_REV))
        self.assertEqual(steps[1]["do"], "run", "the full disk budget is checked before either large download")
        self.assertIn("600 * 2**30", steps[1]["cmd"][2])
        self.assertIn("st.st_ino", steps[1]["cmd"][2])
        self.assertIn("remaining = free + used", steps[1]["cmd"][2])
        self.assertIn("os.path.islink", steps[1]["cmd"][2])
        self.assertIn("nvcr.io/nvidia/pytorch:26.07-py3", steps[1]["cmd"][2])
        model, engram = steps[2:4]
        self.assertEqual((model["repo"], model["revision"]), (MODEL_REPO, MODEL_REV))
        self.assertNotIn("include", model, "the checkpoint's dense, routed, native, vision and DSpark files are all needed")
        self.assertEqual((engram["repo"], engram["revision"], engram["include"]),
                         (ENGRAM_REPO, ENGRAM_REV, ENGRAM_INCLUDE))
        link = steps[4]["cmd"][2]
        self.assertIn("ln -f", link)
        self.assertIn(MODEL_REV, link)
        self.assertIn(ENGRAM_REV, link)
        self.assertNotIn("hf download", " ".join(json.dumps(s) for s in steps))
        prep = steps[5]
        self.assertEqual(prep["cmd"], ["bash", "scripts/prepare-tp1.sh"])
        self.assertEqual(prep["cwd"], CARD["dir"])
        self.assertEqual(prep["as"], "user")
        self.assertIs(prep["model_env"], True)
        self.assertGreaterEqual(prep["timeout"], 43200)

    def test_disk_gate_resumes_and_counts_hard_links_once(self):
        command = CARD["install"]["steps"][1]["cmd"][2]
        home = self.tmp / "home"
        linked = home / "models/hf/checkpoint/model.safetensors"
        linked.parent.mkdir(parents=True)
        with linked.open("wb") as fh:
            fh.truncate(100 * 2**30)             # sparse fixture: no large real allocation
        external = self.tmp / "external/model-repo"
        blob = external / "blobs/sha256"
        blob.parent.mkdir(parents=True)
        os.link(linked, blob)
        repo_link = home / ".cache/huggingface/hub/models--Mia-AiLab--DeepSeek-V4.1-Flash-1214-One-DGX-Spark"
        repo_link.parent.mkdir(parents=True)
        repo_link.symlink_to(external, target_is_directory=True)
        packed = home / ".cache/dsv41-tensorfold/engram/packed.bin"
        packed.parent.mkdir(parents=True)
        with packed.open("wb") as fh:
            fh.truncate(50 * 2**30)
        self.assertEqual(os.stat(linked).st_ino, os.stat(blob).st_ino)

        def run(free_gib):
            answer = types.SimpleNamespace(stdout="", returncode=1)
            with mock.patch.dict(os.environ, {"HOME": str(home)}), \
                    mock.patch.object(sys, "argv", ["disk-check", str(home / "models/hf")]), \
                    mock.patch.object(shutil, "disk_usage", return_value=types.SimpleNamespace(free=free_gib * 2**30)), \
                    mock.patch.object(subprocess, "run", return_value=answer):
                exec(compile(command, "deepseek-disk-check", "exec"), {"__name__": "__main__"})

        run(460)                                # 460 free + 150 unique already present: resume fits
        with self.assertRaisesRegex(SystemExit, "remaining DeepSeek 1214 work"):
            run(400)                            # 550 total, still short; never a fresh 600 GiB demand

    def test_ready_checks_cover_checkout_weights_engram_assets_image_and_marker(self):
        ready = CARD["install"]["ready"]
        git = next(r for r in ready if "git_head" in r)
        self.assertEqual(git["ref"], RECIPE_REV)
        snaps = {(r["hf_snapshot"], r.get("revision")) for r in ready if "hf_snapshot" in r}
        self.assertEqual(snaps, {(MODEL_REPO, MODEL_REV), (ENGRAM_REPO, ENGRAM_REV)})
        files = {r["file"] for r in ready if "file" in r}
        engram_dir = f".cache/dsv41-tensorfold/engram-{ENGRAM_REV[:8]}-r0of1"
        for suffix in (
            f"{engram_dir}/engram-l1-r0of1.bin",
            f"{engram_dir}/engram-l14-r0of1.bin",
            "assets-DeepSeek-V4.1-Flash-1214-One-DGX-Spark-tp1-ctx1048576-pf2048/engram-token-map.bin",
            "assets-DeepSeek-V4.1-Flash-1214-One-DGX-Spark-tp1-ctx1048576-pf2048/rope.bin",
            "assets-DeepSeek-V4.1-Flash-1214-One-DGX-Spark-tp1-ctx1048576-pf2048/aot/aot.json",
            ".local/state/dsv41-tensorfold/prepared-tp1",
        ):
            self.assertTrue(any(f.endswith(suffix) for f in files), suffix)
        image = next(r for r in ready if "recipe_image" in r)
        self.assertEqual(image["recipe_image"], "tensorfold-dsv41")
        self.assertEqual(image["tag_prefix"], "dsv41-mul1-tp1-")
        self.assertEqual(image["label"], "tf.hash")
        self.assertIn("image_hash", image["label_cmd"][-1])

    def test_the_image_ready_check_uses_the_recipes_full_tag(self):
        d = self.tmp / "recipe"
        (d / ".git").mkdir(parents=True)
        (d / ".git" / "HEAD").write_text(RECIPE_REV + "\n")
        check = {**next(r for r in self.m["install"]["ready"] if "recipe_image" in r), "dir": str(d)}
        seen = []

        def fake_sh(cmd, **kwargs):
            seen.append(cmd)
            if cmd[0] == "bash":
                return 0, "1ae9b1367760"
            if cmd[:3] == ["docker", "image", "inspect"]:
                self.assertEqual(cmd[-1], "tensorfold-dsv41:dsv41-mul1-tp1-1ae9b1367760")
                return 0, "1ae9b1367760"
            return 1, ""

        with mock.patch.object(engine_mod, "sh", fake_sh):
            self.assertEqual(self.eng.recipe_image_ready(check, self.m), (True, ""))
        self.assertEqual(sum(1 for cmd in seen if cmd[0] == "bash"), 1)
        self.assertEqual(sum(1 for cmd in seen if cmd[0] == "docker"), 1)

    def test_memory_speed_and_storage_describe_what_this_recipe_does(self):
        mem = CARD["memory"]
        self.assertEqual(mem["weights_gib"], 104.7)
        self.assertEqual((mem["kv_pool_tokens"], mem["kv_bytes_per_token"], mem["streams"]),
                         (1048576, 1790, 4))
        self.assertNotIn("kv_basis", mem, "kv_pool_tokens marks the shared pool directly")
        plan = memplan.memory_plan(CARD, hardware.NVIDIA_GB10, CARD["context"])
        self.assertEqual(plan["kv_basis"], "pool")
        self.assertFalse(plan["over"])
        kv = next(p for p in plan["parts"] if p["part"] == "kv")
        self.assertAlmostEqual(kv["gib"], 1790 * 1048576 / 2**30, places=1)
        self.assertEqual(memplan.holds(CARD, plan), 110)
        self.assertEqual(CARD["perf"]["decode"], 29.0)
        self.assertNotIn("decode_concurrent", CARD["perf"], "the recipe publishes no no-DSpark concurrency figure")
        self.assertIsNotNone(memplan.speed_plan(CARD, hardware.NVIDIA_GB10, CARD["context"]))
        fp = Storage(self.eng).footprint(self.m)
        self.assertEqual(set(fp["hf"]), {MODEL_REPO, ENGRAM_REPO})
        for path in ("/home/pat/models/hf/DeepSeek-V4.1-Flash-1214-One-DGX-Spark",
                     "/home/pat/models/hf/DeepSeek-V4.1-Flash-1214",
                     "/home/pat/.cache/dsv41-tensorfold", "/home/pat/.local/state/dsv41-tensorfold",
                     "/home/pat/DeepSeek-V4.1-Flash-1214-One-DGX-Spark"):
            self.assertIn(path, fp["dirs"])
        self.assertIn("tensorfold-dsv41", fp["images"])
        self.assertIn("nvcr.io/nvidia/pytorch:26.07-py3", fp["images"])

    def test_storage_attributes_a_hard_linked_hf_blob_only_to_the_hf_part(self):
        home = self.tmp / "home"
        hub = home / ".cache/huggingface/hub"
        blob = hub / ("models--" + MODEL_REPO.replace("/", "--")) / "blobs/sha256"
        blob.parent.mkdir(parents=True)
        payload = b"x" * 12345
        blob.write_bytes(payload)
        linked_dir = home / "models/hf/checkpoint"
        linked_dir.mkdir(parents=True)
        os.link(blob, linked_dir / blob.name)
        self.m["footprint"]["dirs"] = [str(linked_dir)]
        store = Storage(self.eng)
        holders = {f"hf:{MODEL_REPO}": {"deepseek1214", "deepseek"},
                   f"dir:{linked_dir}": {"deepseek1214"}}
        with mock.patch.object(self.eng, "hf_hubs", return_value=[hub]), \
                mock.patch.object(store, "_installed", return_value=True):
            parts = store._model_parts("deepseek1214", self.m, [], holders)
        by_id = {p["id"]: p for p in parts}
        self.assertEqual(by_id[f"hf:{MODEL_REPO}"]["bytes"], len(payload))
        self.assertEqual(by_id[f"dir:{linked_dir}"]["bytes"], 0)
        self.assertEqual(sum(p["bytes"] for p in parts), len(payload))
        self.assertFalse(by_id[f"hf:{MODEL_REPO}"]["exclusive"])

    def test_an_unreadable_hf_repo_is_skipped_by_the_inode_prescan(self):
        with mock.patch.object(fetch.Path, "is_symlink", side_effect=PermissionError("private cache")):
            self.assertEqual(fetch.hf_repo_bytes(Path("/root/private-repo"), set()), 0)

    def test_the_notes_describe_the_host_disk_quality_and_api_boundaries(self):
        notes = " ".join(CARD["notes"])
        for words in ("6616215", "TensorFold", "1.55bpw", "DSpark", "native", "headless", "kho=off",
                      "spark-attic", "600 GiB", "PREPARE=0", "AUTO_DOWNLOAD=0", "reboot", "55.5", "103.8",
                      "50 images", "OpenAI", "Anthropic", "HTTPS front", "trusted root code"):
            self.assertIn(words, notes)


if __name__ == "__main__":
    unittest.main()
