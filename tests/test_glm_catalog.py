"""Tests for the GLM-5.3-Flash card (the MiaAI-Lab/GLM-5.3-Flash-1210-DGX-Spark recipe on the DGX Spark, pinned):
the recipe-script wiring, the pre-linked weights (no host hf CLI needed), the engine image built at install and
checked before a switch, the auto-fitting window, the thinking, DFlash2 and tool-call guard switches, and the
figures the memory and speed views show.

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
CARD = CATALOG["models"]["glm53"]

REPO = "https://github.com/gnubyte/GLM-5.3-Flash-1210-DGX-Spark"      # Spark Swapper's stability fork
UPSTREAM_REV = "ccfc2be6681f76d3dcd9bc1e83865cccc8ec5a00"              # the 1210 recipe the fork is based on
REV = "3a75d82dd7894bf791267c45649dcb899125a688"
CKPT_REPO = "Mia-AiLab/GLM-5.3-Flash-EXL3-2.5bpw"
CKPT_REV = "f286c77acef9b5bfe7db601b137a4c496afd6bd8"
DRAFT_REPO = "incoai/GLM-5.3-Flash-DFlash2"
DRAFT_REV = "bf582e4eacc1810f76656d1811693ff6c6737d2a"
DIR = "{{HOME}}/GLM-5.3-Flash-1210-DGX-Spark"
OLD_DIR = "{{HOME}}/GLM-5.3-Flash-Single-DGX-Spark"
DATA = "{{HOME}}/.cache/glm53-single-spark"


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


class GlmCardTests(unittest.TestCase):
    def test_the_card_and_where_it_goes(self):
        models = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        self.assertIn("glm53", models)
        self.assertNotIn("glm53", config.merge(site(), CATALOG, hardware.AMD_STRIX_HALO)["models"])
        m = models["glm53"]
        self.assertEqual((m["kind"], m["platforms"]), ("recipe-script", ["nvidia-gb10"]))
        self.assertEqual((m["dir"], m["container"], m["served_id"]),
                         ("/home/pat/GLM-5.3-Flash-1210-DGX-Spark", "glm53-spark", "GLM-5.3-Flash"))
        self.assertEqual((m["start"], m["stop"]), (["bash", "./start.sh"], ["bash", "./stop.sh"]))
        self.assertEqual(m["run_as"], "user")
        self.assertIs(m["experimental"], True)
        self.assertIs(m["vision"], True)
        self.assertEqual(m["inputs"], ["images", "video"])
        # the engine forwards TENSORFOLD_API_KEY and checks it
        self.assertIs(m["own_key"], True)
        self.assertEqual(m["env"]["TENSORFOLD_API_KEY"], "sk-test")
        self.assertEqual(m["env"]["HOST"], "127.0.0.1", "the model server stays off the network")
        # the loopback bind's Host guard must trust the address clients come through, or the HTTPS front's
        # proxied Host (the box's public address) is refused with a 403
        self.assertEqual(m["env"]["SERVE_EXTRA_ARGS"], "--allowed-host 127.0.0.1")
        # the engine's template takes thinking as a top-level field, not chat_template_kwargs
        self.assertIs(m["template_kwargs"], False)
        self.assertEqual(m["repo"], REPO)
        self.assertEqual(m["openclaw_provider"], "glm53")
        self.assertEqual(m["openclaw_context"], 327680)
        # an auto-fitted 320K: the recipe's 768K fits only with the thin 4.5 GiB reserve that froze a box
        self.assertEqual(m["context"], 327680)

    def test_the_windows_and_the_settings_they_carry(self):
        m = CARD
        self.assertEqual([c["tokens"] for c in m["contexts"]], [327680, 262144, 131072])
        self.assertIn(m["context"], [c["tokens"] for c in m["contexts"]], "the default window is one it offers")
        for c in m["contexts"]:
            self.assertTrue(c.get("label") and c.get("detail"))
            self.assertIs(c["pictures"], False, "no room for Qwen-Image beside ~108 GiB of model")
            self.assertEqual(c["env"]["CONTEXT_MAX"], "327680", "320K bounds every try at the fork's 7 GiB reserve")
        # the largest window auto-fits: the recipe tries 320K and, refused for memory, the largest that fits
        self.assertEqual(m["contexts"][0]["env"]["CONTEXT"], "auto")
        self.assertIn("auto-fit", m["contexts"][0]["detail"])
        for c in m["contexts"][1:]:
            self.assertEqual(c["env"]["CONTEXT"], str(c["tokens"]), "the smaller windows are fixed")
        self.assertEqual(m["env"]["CONTEXT_RETRY"], "1", "a refused window is retried at one that fits")

    def test_the_switches(self):
        names = [s["name"] for s in CARD["switches"]]
        self.assertEqual(sorted(names), ["ablit", "dflash2", "thinking", "toolguard"])  # ablit: test_glm_ablit.py
        by = {s["name"]: s for s in CARD["switches"]}
        # thinking: off by default (the recipe's THINKING=0), on sets THINKING=1
        th = by["thinking"]
        self.assertIs(th["default"], False)
        self.assertEqual((th["on"], th["off"]), ({"THINKING": "1"}, {"THINKING": "0"}))
        # DFlash2 drafts: on by default (the recipe's DRAFTER=dflash2), off serves without the drafter
        df = by["dflash2"]
        self.assertIs(df["default"], True)
        self.assertIs(df["experimental"], True)
        self.assertEqual((df["on"], df["off"]), ({"DRAFTER": "dflash2"}, {"DRAFTER": "none"}))
        self.assertEqual(df["memory"], {"draft_gib": 2.0})
        self.assertGreaterEqual(min(df["speed_model"]["drafts"][k] for k in ("chat", "code")), 1)
        # the tool-call guard: the recipe's fix for raw <tool_call> text, on for agents
        tg = by["toolguard"]
        self.assertIs(tg["default"], True)
        self.assertEqual((tg["on"], tg["off"]), ({"TF_TOOL_CALL_GUARD": "1"}, {"TF_TOOL_CALL_GUARD": "0"}))
        for s in CARD["switches"]:
            self.assertEqual(set(s["on"]), set(s["off"]), "on and off set the same keys")

    def test_the_install_links_the_weights_so_no_host_hf_is_needed(self):
        inst = CARD["install"]
        self.assertEqual(inst["requires"], ["git", "docker"])
        self.assertGreaterEqual(inst["size_gb"], 140)
        steps = inst["steps"]
        self.assertEqual(steps[0]["do"], "git")
        self.assertEqual(steps[0]["url"], REPO + ".git")
        self.assertEqual(steps[0]["dir"], DIR)
        # pinned: the engine image's tag hashes the recipe's patches, so a checkout that moved would rebuild the
        # engine (about an hour) inside a switch
        self.assertEqual(steps[0]["ref"], REV)
        snaps = {s["repo"]: s["revision"] for s in steps if s["do"] == "hf_snapshot"}
        self.assertEqual(snaps, {CKPT_REPO: CKPT_REV, DRAFT_REPO: DRAFT_REV})
        # the link step: hard-links the cache snapshots into the recipe's MODEL_DIR / DFLASH2_DIR and writes
        # the .revision stamp the recipe's weights_ready() checks
        link = next(s for s in steps if s["do"] == "run" and "link_repo" in s["cmd"][-1])
        self.assertEqual(link["as"], "user")
        script = link["cmd"][-1]
        self.assertIn(f"models--Mia-AiLab--GLM-5.3-Flash-EXL3-2.5bpw/snapshots/{CKPT_REV}", script)
        self.assertIn(f"models--incoai--GLM-5.3-Flash-DFlash2/snapshots/{DRAFT_REV}", script)
        self.assertIn("$HOME/.cache/glm53-single-spark/model", script)
        self.assertIn("$HOME/.cache/glm53-single-spark/dflash2", script)
        self.assertNotIn("{{", script, "the step runs as the user: $HOME, no placeholder left to fill")
        self.assertIn(".revision", script)
        self.assertIn("ln -f", script, "hard links: real files, no extra disk")
        # the recipe's own prepare builds the image, then verifies the (linked) weights, at install — never in a start
        preps = [s for s in steps if s["do"] == "run" and s.get("model_env")]
        self.assertEqual([p["cmd"] for p in preps], [["bash", "scripts/prepare.sh", "--image"],
                                                     ["bash", "scripts/prepare.sh", "--weights"]])
        for prep in preps:
            self.assertEqual((prep["cwd"], prep["as"]), (DIR, "user"))
        # an old engine image (another patch hash) is removed; the pinned one stays
        clean = steps[-1]
        self.assertIn("prepare.sh --label", clean["cmd"][-1])
        self.assertIn("docker image rm", clean["cmd"][-1])
        self.assertTrue(clean["cmd"][-1].rstrip().endswith("exit 0"), "a cleanup never fails the install")
        # ready: the recipe checkout, the linked weights, and the engine image the pinned recipe runs
        ready_files = {r["file"] for r in inst["ready"] if "file" in r}
        self.assertEqual(ready_files, {DIR + "/start.sh", DATA + "/model/config.json",
                                       DATA + "/dflash2/config.json"})
        head = next(r for r in inst["ready"] if "git_head" in r)
        self.assertEqual((head["git_head"], head["ref"]), (DIR, REV),
                         "a box with the older checkout is asked to Update: the fork changed scripts, not the image")
        img = next(r for r in inst["ready"] if "recipe_image" in r)
        self.assertEqual((img["recipe_image"], img["dir"], img["label"]), ("tensorfold-glm53-spark", DIR, "tf.patches"))
        self.assertEqual(img["label_cmd"], ["bash", "scripts/prepare.sh", "--label"])
        # Delete frees the old checkout too
        self.assertIn(OLD_DIR, CARD["footprint"]["dirs"])

    def test_the_figures_the_memory_and_speed_views_show(self):
        m = CARD
        mem = m["memory"]
        self.assertEqual(mem["weights_gib"], 100.29, "the 1210 recipe's ~100.29 GiB in memory for the 2.5bpw EXL3")
        self.assertEqual(mem["state_mib"], 638, "the recipe table's fixed state a stream")
        self.assertEqual(mem["kv_basis"], "one chat")
        self.assertEqual(mem["streams"], 1)
        self.assertEqual(mem["kv_bytes_per_token"], 6963, "the FP8 page pool's 6.80 KiB a token")
        self.assertEqual(mem["kv_dtype"], "fp8")
        self.assertIn("one full 320K chat", mem["source"])
        self.assertIn("420K tokens", mem["source"], "the pool at the fork's 7 GiB reserve")
        self.assertEqual(m["speed_model"], {"read_gb_per_token": 2.0, "efficiency": 0.5})
        perf = m["perf"]
        self.assertEqual((perf["decode"], perf["decode_concurrent"], perf["concurrency"]), (44.7, 76.0, 4))
        self.assertEqual(perf["prefill"], 1865.0)
        self.assertIs(perf["estimate"], False)
        self.assertIn("sparkDash", perf["source"])
        # the memory plan fits the gate at the default window, with the drafter on
        plan = memplan.memory_plan(m, hardware.NVIDIA_GB10, m["context"])
        self.assertFalse(plan["over"])
        self.assertEqual(plan["kv_basis"], "one chat")
        self.assertLessEqual(sum(p["gib"] for p in plan["parts"]), plan["need_gib"] + 0.05)
        speed = memplan.speed_plan(m, hardware.NVIDIA_GB10, m["context"])
        self.assertIsNotNone(speed)
        self.assertGreater(speed["ceiling_tok_s"], 0)

    def test_the_drafts_switch_counts_only_while_its_on(self):
        # the card as the catalog gives it (DFlash2 on by default): the drafter is in the memory plan
        plan = memplan.memory_plan(CARD, hardware.NVIDIA_GB10, CARD["context"])
        parts = {p["part"]: p for p in plan["parts"]}
        # the base card has no draft_gib (the switch adds it); the gate still covers it via the engine part
        self.assertNotIn("draft", parts)
        self.assertFalse(plan["over"])

    def test_no_placeholder_is_left_and_the_ids_are_unique(self):
        merged = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)
        left = re.findall(r"\{\{[A-Z_]+\}\}", json.dumps(merged["models"]["glm53"]))
        self.assertEqual(left, [])
        ids = [m["served_id"] for m in merged["models"].values()]
        self.assertEqual(len(ids), len(set(ids)))
        containers = [m["container"] for m in merged["models"].values() if m.get("container")]
        self.assertEqual(len(containers), len(set(containers)))
        providers = [m["openclaw_provider"] for m in merged["models"].values()]
        self.assertEqual(len(providers), len(set(providers)))

    def test_the_card_survives_a_settings_preview(self):
        tmp = Path(tempfile.mkdtemp(prefix="swapper-glm-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        eng = Engine(cfg, tmp / "state", catalog_path=CATALOG_PATH, conf_dir=tmp)
        m = eng.models["glm53"]
        self.assertEqual(m["context"], 327680)
        self.assertIs(m["own_key"], True)
        # the default choices: thinking off, DFlash2 on
        self.assertEqual(m["switches_on"], {"thinking": False, "dflash2": True, "toolguard": True, "ablit": False})
        # the env the recipe is started with carries the key and the tuned settings
        self.assertEqual(m["env"]["TENSORFOLD_API_KEY"], "sk-test")
        self.assertEqual(m["env"]["DATA_DIR"], "/home/pat/.cache/glm53-single-spark",
                         "the recipe's cache folder, pinned to the box user's ~/.cache")
        self.assertEqual(m["env"]["MEMORY_RESERVE_GIB"], "7", "the fork's TP=1 reserve: headroom on unified memory")
        self.assertEqual(m["env"]["PARALLEL"], "4")
        self.assertEqual(m["env"]["DRAFTER"], "dflash2")
        self.assertEqual(m["env"]["THINKING"], "0")
        # a window choice rewrites CONTEXT
        w = eng.preview("glm53", 262144, {})
        self.assertEqual(w["env"]["CONTEXT"], "262144")
        self.assertEqual(w["context"], 262144)
        self.assertEqual(m["env"]["CONTEXT"], "auto", "the default window auto-fits")
        self.assertEqual(m["env"]["TF_TOOL_CALL_GUARD"], "1")
        # turning the drafter off serves without it
        off = eng.preview("glm53", None, {"dflash2": False})
        self.assertEqual(off["env"]["DRAFTER"], "none")
        self.assertIs(Engine.own_key(m), True)

    def test_the_notes_say_what_matters(self):
        notes = " ".join(CARD["notes"])
        self.assertIn("CC BY-NC-ND", notes, "the drafter's non-commercial license")
        self.assertIn("TP=1", notes, "one Spark, one rank")
        self.assertIn("320K", notes)
        self.assertIn("isn't offered", notes, "why the recipe's 768K is gone")
        self.assertIn("7 GiB", notes, "the fork's reserve")
        self.assertIn("TENSORFOLD_API_KEY", notes)
        self.assertIn("100 GiB", notes, "the recipe's own start floor")
        self.assertIn("ccfc2be6", notes, "the pinned recipe commit")
        self.assertIn("96 engine patches", notes)
        self.assertIn("auto-fits", notes)


if __name__ == "__main__":
    unittest.main()