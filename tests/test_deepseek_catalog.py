"""Tests for the DeepSeek V4.1 Flash 1017 card (the DeepSeek-V4.1-Flash-1017-DGX-Spark recipe on the DGX Spark):
the ds4-dfm-rs build, the pinned download, the io_uring seccomp profile, the fixed 1M window and the figures the
memory and speed views show.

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
import engine as engine_mod  # noqa: E402
import hardware  # noqa: E402
import memplan  # noqa: E402
from engine import Engine  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"
CATALOG = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
CARD = CATALOG["models"]["deepseek"]
BUILD = CATALOG["builds"]["ds4-dfm-rs"]

DS4_COMMIT = "f6404ddbdbe917d9f1c0ceb65fc5e69380183a10"
MODEL_REV = "f81ee2e9801fcc58fd51ae75dd827467ffc0b9e5"
MODEL_ID = "Baekpica/DeepSeek-V4.1-Flash-1017-VQ-GGUF"
BASE = "DeepSeek-V4.1-Flash-vq8sh14-q4k-mtpnative.gguf"
SIDECAR = "DeepSeek-V4.1-Flash.vision.gguf"
ENGRAM = "deepseek-engram"
IMAGE = "swapper/ds4-dfm-rs:f6404dd"
MODEL_DIR = "/home/pat/.cache/deepseek-v41-flash-1017"
# the recipe's own pins: the engine commit and the weights commit the download checks against
RECIPE_REPO = "https://github.com/dedene/DeepSeek-V4.1-Flash-1017-DGX-Spark"


def site() -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


class DeepSeekCardTests(unittest.TestCase):
    def test_the_card_and_where_it_goes(self):
        models = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        self.assertIn("deepseek", models)
        self.assertNotIn("deepseek", config.merge(site(), CATALOG, hardware.AMD_STRIX_HALO)["models"])
        m = models["deepseek"]
        self.assertEqual((m["kind"], m["platforms"]), ("docker", ["nvidia-gb10"]))
        self.assertEqual((m["container"], m["served_id"], m["openclaw_provider"]),
                         ("swapper-deepseek-v41-flash-1017", "deepseek-v4.1-flash-1017", "deepseek"))
        self.assertIs(m["experimental"], True)
        self.assertIs(m["vision"], True)
        self.assertEqual(m["inputs"], ["images"])
        # the engine sets the window itself and serves one sequence: no windows to choose, one stream
        self.assertEqual(m["context"], 1048576)
        self.assertFalse(m.get("contexts"), "ds4-server refuses --ctx: the window is the model's own")
        self.assertEqual(m["openclaw_context"], 1048576)
        # ds4-server has no API key of its own (the pinned source has no auth): the HTTPS front enforces it
        self.assertIs(m["own_key"], False)
        # the engine's template ignores chat_template_kwargs (thinking is a top-level "thinking" field)
        self.assertIs(m["template_kwargs"], False)
        self.assertEqual(m["repo"], RECIPE_REPO)
        # the start gate: the recipe measures 111–113 GB used once loaded, ~5 GB free at the busiest point
        self.assertGreaterEqual(m["min_free_gib"], 115)
        self.assertGreaterEqual(m["start_timeout_s"], 1200)

    def test_the_build_is_the_engine_at_its_pinned_commit(self):
        self.assertTrue(BUILD["image"].startswith("swapper/"))
        self.assertEqual(BUILD["image"], f"swapper/ds4-dfm-rs:{DS4_COMMIT[:7]}")
        self.assertEqual(BUILD["args"], {"DS4_COMMIT": DS4_COMMIT})
        dockerfile = "\n".join(BUILD["dockerfile"])
        self.assertRegex(dockerfile, r"FROM nvidia/cuda:13\.0\.0-devel-ubuntu24\.04@sha256:[0-9a-f]{64}",
                         "the base image is pinned by digest")
        self.assertIn('make -j"$(nproc)" cuda-spark', dockerfile, "built for the GB10 (sm_121a), as the recipe's Dockerfile does")
        self.assertIn("test -x ./ds4-server", dockerfile)
        self.assertEqual(BUILD["dockerfile"][0].split("@")[0],
                         "FROM nvidia/cuda:13.0.0-devel-ubuntu24.04")

    def test_the_install_builds_the_image_and_runs_the_recipes_download(self):
        inst = CARD["install"]
        self.assertEqual(inst["requires"], ["docker"])
        self.assertGreaterEqual(inst["size_gb"], 360, "about 318 GB of files, plus the image and the joined parts")
        steps = inst["steps"]
        self.assertEqual(steps[0]["do"], "mkdirs")
        self.assertEqual(steps[0]["paths"], ["{{HOME}}/.cache/deepseek-v41-flash-1017"])
        self.assertEqual(steps[1], {"do": "docker_build", "build": "ds4-dfm-rs"})
        # the recipe's own download.sh, inside the engine image: the pinned revision, VISION=on (the sidecar the
        # card's docker_run always passes), four parallel streams
        run = steps[2]
        self.assertEqual(run["do"], "run")
        self.assertEqual(run["as"], "root")
        cmd = run["cmd"][2]
        self.assertIn("docker run --rm", cmd)
        self.assertIn('-v "{{HOME}}/.cache/deepseek-v41-flash-1017:/models"', cmd)
        self.assertIn("-e MODEL_ID=" + MODEL_ID, cmd)
        self.assertIn("-e MODEL_REVISION=" + MODEL_REV, cmd)
        self.assertIn("-e VISION=on", cmd)
        self.assertIn("--entrypoint bash " + IMAGE + " /download.sh", cmd)
        # the io_uring seccomp profile the serving container runs with, written to the host path docker_run names
        write = steps[3]
        self.assertEqual(write["do"], "run")
        wcmd = write["cmd"][2]
        self.assertIn(MODEL_DIR.replace("/home/pat", "{{HOME}}") + "/seccomp/seccomp.json", wcmd)
        self.assertIn("io_uring_setup", wcmd, "the profile allows the three io_uring syscalls")
        # the ready checks: the image, the joined base, both 1017 Engram shards and the vision sidecar
        ready = inst["ready"]
        self.assertIn({"docker_image_or_container": IMAGE, "container": CARD["container"]}, ready)
        files = {r["file"] for r in ready if "file" in r}
        self.assertEqual(files, {
            "{{HOME}}/.cache/deepseek-v41-flash-1017/" + BASE,
            "{{HOME}}/.cache/deepseek-v41-flash-1017/" + ENGRAM + "/model-00047-of-00048.safetensors",
            "{{HOME}}/.cache/deepseek-v41-flash-1017/" + ENGRAM + "/model-00048-of-00048.safetensors",
            "{{HOME}}/.cache/deepseek-v41-flash-1017/" + SIDECAR})

    def test_the_container_runs_the_engine_as_the_recipe_does(self):
        run = CARD["docker_run"]
        self.assertIn(IMAGE, run)
        self.assertEqual(run[run.index("--network") + 1], "host")
        self.assertEqual(run[run.index("--ipc") + 1], "host")
        self.assertEqual(run[run.index("--gpus") + 1], "all")
        # no memory limit: the base is memory-mapped and a cgroup cap evicts exactly those pages
        self.assertFalse([a for a in run if a in ("-m", "--memory")], "no container memory limit")
        self.assertIn("memlock=-1", run)
        self.assertIn("stack=67108864", run)
        # Docker's default profile plus io_uring, from the host path the install writes
        sec = run[run.index("--security-opt") + 1]
        self.assertTrue(sec.startswith("seccomp="), sec)
        self.assertTrue(sec.endswith("/seccomp/seccomp.json"), sec)
        self.assertIn("{{HOME}}/.cache/deepseek-v41-flash-1017", sec)
        # the engine's own arguments, as the recipe's serve.sh passes them
        script = run[run.index("-c") + 1]
        self.assertIn("exec /opt/ds4/ds4-server --cuda", script)
        self.assertIn("-m /models/" + BASE, script)
        self.assertIn("--engram-dir /models/" + ENGRAM, script)
        self.assertIn("--vision-gguf /models/" + SIDECAR, script)
        self.assertIn("--mem-budget-mb ${MEM_BUDGET_MB}", script)
        self.assertIn("--mtp-mode ${MTP}", script)
        self.assertIn("--model-id ${SERVED_NAME}", script)
        self.assertIn("--host ${HOST} --port ${PORT}", script)
        self.assertIn("--no-update-check", script)
        env = {run[i + 1].split("=", 1)[0]: run[i + 1].split("=", 1)[1]
               for i, a in enumerate(run) if a == "-e"}
        self.assertEqual(env["SERVED_NAME"], CARD["served_id"])
        self.assertEqual(env["HOST"], "127.0.0.1", "the model server stays off the network")
        self.assertEqual(env["PORT"], "{{API_PORT}}")
        self.assertEqual(env["MTP"], "auto", "the embedded MTP drafter, as the recipe defaults")
        self.assertEqual(env["MEM_BUDGET_MB"], "110000")
        self.assertEqual(env["VISION"], "on")
        # the weights are mounted read-only where the engine reads them
        mounts = [run[i + 1] for i, a in enumerate(run) if a == "-v"]
        self.assertIn("{{HOME}}/.cache/deepseek-v41-flash-1017:/models:ro", mounts)

    def test_the_seccomp_step_writes_a_whole_profile(self):
        # the install step carries the recipe's seccomp.json: Docker's default profile plus io_uring
        step = CARD["install"]["steps"][3]
        body = step["cmd"][2]
        profile = body.split("<<'SWAPPER-SECCOMP'\n", 1)[1].rsplit("SWAPPER-SECCOMP", 1)[0]
        parsed = json.loads(profile)
        self.assertEqual(parsed["defaultAction"], "SCMP_ACT_ERRNO")
        # the profile is Docker's default plus io_uring: the default allows hundreds of syscalls, so only check
        # that the three io_uring ones are allowed and nothing else was taken out of the default's spirit
        allowed = [n for rule in parsed.get("syscalls", []) if rule.get("action") == "SCMP_ACT_ALLOW"
                   for n in rule.get("names", [])]
        for syscall in ("io_uring_enter", "io_uring_register", "io_uring_setup"):
            self.assertIn(syscall, allowed)
        self.assertIn("_llseek", allowed, "the default profile's allowances are still there")

    def test_the_figures_the_memory_and_speed_views_show(self):
        m = CARD
        mem = m["memory"]
        self.assertEqual(mem["weights_gib"], 105.76, "the joined base GGUF, 113,556,639,424 B")
        self.assertEqual(mem["kv_basis"], "one chat")
        self.assertEqual(mem["streams"], 1)
        self.assertEqual(mem["kv_bytes_per_token"], 900, "YoungAi's 0.89 GB for a full 1M chat, rounded")
        self.assertIn("one full 1M chat", mem["source"])
        self.assertEqual(m["speed_model"], {"read_gb_per_token": 3.2, "efficiency": 0.8})
        perf = m["perf"]
        self.assertEqual(perf["decode"], 39.4)
        self.assertEqual(perf["prefill"], 1145.0)
        self.assertIs(perf["estimate"], False)
        self.assertIn("io_uring", perf["source"])
        # the memory plan fits the gate: weights + one chat's KV within what the card waits for
        plan = memplan.memory_plan(m, hardware.NVIDIA_GB10, m["context"])
        self.assertFalse(plan["over"])
        self.assertLessEqual(sum(p["gib"] for p in plan["parts"]), plan["need_gib"] + 0.05)
        self.assertEqual(plan["kv_basis"], "one chat")
        # the speed plan works out from the card's figures and the Spark's bandwidth
        speed = memplan.speed_plan(m, hardware.NVIDIA_GB10, m["context"])
        self.assertIsNotNone(speed)
        self.assertGreater(speed["ceiling_tok_s"], 0)

    def test_no_placeholder_is_left_and_the_ids_are_unique(self):
        merged = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)
        left = re.findall(r"\{\{[A-Z_]+\}\}", json.dumps(merged["models"]["deepseek"]))
        self.assertEqual(left, [])
        ids = [m["served_id"] for m in merged["models"].values()]
        self.assertEqual(len(ids), len(set(ids)))
        containers = [m["container"] for m in merged["models"].values() if m.get("container")]
        self.assertEqual(len(containers), len(set(containers)))
        providers = [m["openclaw_provider"] for m in merged["models"].values()]
        self.assertEqual(len(providers), len(set(providers)))

    def test_the_card_survives_a_settings_preview_unchanged(self):
        # the card has no windows, builds or switches: a preview is the card itself, slots and all
        tmp = Path(tempfile.mkdtemp(prefix="swapper-ds4-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = tmp / "models.json"
        cfg.write_text(json.dumps(site()))
        eng = Engine(cfg, tmp / "state", catalog_path=CATALOG_PATH, conf_dir=tmp)
        m = eng.models["deepseek"]
        self.assertEqual(m["context"], 1048576)
        self.assertIs(m["own_key"], False)
        self.assertFalse(m.get("switches"))   # the card has no settings to change
        # the docker_run is complete: nothing left for a choice to fill
        self.assertNotIn("{{ARGS:", " ".join(m["docker_run"]))
        self.assertNotIn("{{", " ".join(m["docker_run"]).replace("{{API_PORT}}", ""))
        # the engine's own key check: no key of its own, so the HTTPS front must enforce it
        self.assertFalse(Engine.own_key(m))

    def test_the_notes_say_what_matters(self):
        notes = " ".join(CARD["notes"])
        self.assertIn("318 GB", notes)
        self.assertIn("69–79%", notes, "the lossy quantization's own figure")
        self.assertIn("one request at a time", notes)
        self.assertIn("1017 shards", notes, "the Engram tables must be the 1017 ones")
        self.assertIn("io_uring", notes)
        self.assertIn("temperature 1.0", notes)


if __name__ == "__main__":
    unittest.main()