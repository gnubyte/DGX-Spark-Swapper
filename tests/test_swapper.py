"""Unit tests for Spark Swapper (standard library only).

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import config  # noqa: E402
import fetch  # noqa: E402
import hardware  # noqa: E402
import tokens  # noqa: E402
import updater  # noqa: E402
from engine import LLAMA_LOAD_FLAGS, Engine, Job, SwapFailed, cert_fingerprint  # noqa: E402
from installer import InstallFailed, grub_with_gpu_limit, nginx_front_conf  # noqa: E402

CATALOG = json.loads((ROOT / "swapper" / "catalog.json").read_text())


def site(**extra) -> dict:
    base = {"api_port": 8888, "api_key": "vllm-local", "nginx_port": 11443, "public_host": "10.0.0.5",
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}
    base.update(extra)
    return base


class TempDir(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="swapper-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ─────────────────────────────── config ───────────────────────────────

class ConfigTests(unittest.TestCase):
    def test_catalog_json_is_complete(self):
        for key, m in CATALOG["models"].items():
            for field in ("title", "platforms", "kind", "served_id", "context", "openclaw_provider", "perf"):
                self.assertIn(field, m, f"{key} lacks {field}")
            self.assertIn(m["kind"], ("docker", "sglang-docker", "flash-vllm", "recipe-script", "llamacpp"))
            if m["kind"] == "llamacpp":
                self.assertTrue(m.get("unit", "").startswith("swapper-llama-"))
                self.assertTrue(m["files"])
            if m["kind"] == "recipe-script":
                self.assertTrue(m.get("container") and m.get("dir"))
            if m["kind"] in ("docker", "sglang-docker"):
                self.assertTrue(m.get("container") and m.get("docker_run"), f"{key} needs a container and docker_run")
        providers = [m["openclaw_provider"] for m in CATALOG["models"].values()]
        self.assertEqual(len(providers), len(set(providers)), "each model needs its own OpenClaw provider")

    def test_windows_and_switches_are_well_formed(self):
        # The page offers what the catalog declares, so every entry must be usable as it stands. A recipe takes a
        # choice's settings in its environment ("env", "on", "off"); a container in its command line, through the
        # {{ARGS:slot}} places its docker_run has ("args", "on_args", "off_args", a build's "arg_slots").
        def strings(d):
            return isinstance(d, dict) and all(isinstance(v, str) for v in d.values())

        def slots(d):
            return isinstance(d, dict) and all(re.fullmatch(r"[a-z0-9_]+", k) and isinstance(v, list)
                                               and all(isinstance(a, str) for a in v) for k, v in d.items())

        for key, m in CATALOG["models"].items():
            contexts = m.get("contexts") or []
            tokens = [c["tokens"] for c in contexts]
            self.assertEqual(len(tokens), len(set(tokens)), key)
            if contexts:
                self.assertIn(m["context"], tokens, f"{key}: its default window must be one it offers")
            for c in contexts:
                self.assertIsInstance(c["tokens"], int)
                self.assertTrue(c.get("label") and c.get("detail"), key)
                self.assertTrue("env" in c or "args" in c, f"{key} {c['label']}: the window changes nothing")
                self.assertTrue(strings(c.get("env", {})) and slots(c.get("args", {})), f"{key} {c['label']}")
            names = [s["name"] for s in m.get("switches") or []]
            self.assertEqual(len(names), len(set(names)), key)
            for s in m.get("switches") or []:
                self.assertTrue(re.fullmatch(r"[a-z][a-z0-9_]*", s["name"]), s["name"])
                self.assertTrue(s.get("label") and s.get("detail"), s["name"])
                self.assertIsInstance(s.get("default"), bool, s["name"])
                self.assertTrue("on" in s or "on_args" in s, f"{key}.{s['name']}: the switch changes nothing")
                for side in ("on", "off"):
                    self.assertTrue(strings(s.get(side, {})), f"{key}.{s['name']}.{side}")
                    self.assertTrue(slots(s.get(f"{side}_args", {})), f"{key}.{s['name']}.{side}_args")
                self.assertEqual(set(s.get("on", {})), set(s.get("off", {})),
                                 f"{key}.{s['name']}: on and off set the same keys")
                self.assertEqual(set(s.get("on_args", {})), set(s.get("off_args", {})),
                                 f"{key}.{s['name']}: on and off fill the same places")
                if s.get("needs_hf_token"):
                    self.assertTrue(s.get("gated_repo") and s.get("admin_only"), s["name"])
            # every {{ARGS:slot}} is a whole argument with a default, and every place a choice fills is there
            line = [a for f in ("docker_run", "args", "spec_args") for a in m.get(f) or []]
            places = [a for a in line if isinstance(a, str) and "{{ARGS:" in a]
            self.assertTrue(all(re.fullmatch(r"\{\{ARGS:[a-z0-9_]+\}\}", a) for a in places), key)
            used = {a[7:-2] for a in places}
            self.assertTrue(slots(m.get("arg_slots", {})), key)
            self.assertEqual(set(m.get("arg_slots") or {}), used, f"{key}: each place has a default, and only those")
            filled = {k for c in contexts for k in c.get("args", {})}
            filled |= {k for s in m.get("switches") or [] for side in ("on_args", "off_args") for k in s.get(side, {})}
            filled |= {k for v in (m.get("variants") or {}).values() for k in v["fields"].get("arg_slots", {})}
            self.assertLessEqual(filled, used, f"{key}: a choice fills a place its command line doesn't have")
            # a card whose build (quantization) is chosen: each build is a whole install of its own
            builds = Engine.builds_of(m)
            if m.get("own_build"):
                self.assertGreater(len(builds), 1, f"{key}: a choice of one")
                self.assertTrue(m.get("builds_label"), key)
                for name, b in builds.items():
                    self.assertTrue(re.fullmatch(r"[a-z0-9_]+", name), name)
                    self.assertTrue(b.get("label") and b.get("detail") and b.get("size_gb") and b.get("time"), name)
                    if b.get("own"):
                        continue
                    f = b["fields"]
                    self.assertTrue(f["install"]["steps"] and f["install"]["ready"], name)
                    self.assertEqual(f["install"]["size_gb"], b["size_gb"], name)
                    self.assertNotIn("container", f, f"{key}.{name}: the builds take turns in the card's container")
                    self.assertFalse({"contexts", "switches", "variants", "own_build"} & set(f), name)
        self.assertEqual(CATALOG["models"]["qwen4"]["own_build"]["size_gb"], CATALOG["models"]["qwen4"]["install"]["size_gb"])
        flash = CATALOG["models"]["tfflash"]
        for c in flash["contexts"]:
            if c["tokens"] > 262144:   # TensorFold v1.2.7 has no YaRN: longer windows run another build
                self.assertIn(c.get("variant"), flash["variants"], c["label"])
                self.assertEqual(c["env"].get("TF_FLASHNEXT_YARN"), "4", c["label"])
        for key, m in CATALOG["models"].items():
            for c in m.get("contexts") or []:
                if c.get("variant"):
                    v = m["variants"][c["variant"]]
                    self.assertTrue(v.get("label") and v["fields"]["install"]["steps"] and v["fields"]["install"]["ready"])
                    self.assertNotEqual(v["fields"]["container"], m["container"], "each build has its own container")
                    self.assertEqual(c["env"].get("CONTAINER_NAME"), v["fields"]["container"])
        self.assertIn({"ABLIT": "1"}, [s["on"] for s in flash["switches"]])

    def test_served_ids_and_containers_are_unique_per_platform(self):
        # Which model is "serving" is decided by the id the server reports, so two models can't share one.
        for platform in (hardware.NVIDIA_GB10, hardware.AMD_STRIX_HALO):
            models = config.merge(site(), CATALOG, platform)["models"]
            ids = [m["served_id"] for m in models.values()]
            self.assertEqual(len(ids), len(set(ids)), f"{platform}: two models share a served_id")
            containers = [m["container"] for m in models.values() if m.get("container")]
            self.assertEqual(len(containers), len(set(containers)), f"{platform}: two models share a container")

    def test_no_placeholder_is_left_unfilled(self):
        # {{HOME}}, {{API_KEY}} … and the catalog's snippets must all resolve once a model is rendered.
        for platform in (hardware.NVIDIA_GB10, hardware.AMD_STRIX_HALO):
            for key, m in config.merge(site(), CATALOG, platform)["models"].items():
                left = re.findall(r"\{\{[A-Z_]+\}\}", json.dumps(m))
                self.assertEqual(left, [], f"{key} still has placeholders")

    def test_new_spark_recipes_are_in_the_catalog(self):
        models = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        for key in ("tf27b", "tfflash", "qwen4", "qwen4vllm", "qwen4nvfp4", "bolt", "nemotron", "laguna", "inkling",
                    "ornith", "vllmfp4"):
            self.assertIn(key, models)
        bolt, flash, laguna = models["bolt"], models["tfflash"], models["laguna"]
        self.assertEqual(bolt["kind"], "recipe-script")
        self.assertTrue(bolt["install"]["steps"][0]["url"].endswith("/Nemotron-3.5-Bolt-TensorFold-DGX-Spark.git"))
        self.assertTrue(bolt["dir"].endswith("Nemotron-3.5-Bolt-TensorFold-DGX-Spark"))
        self.assertIn("TENSORFOLD_API_KEY", bolt["env"], "the TensorFold servers check the key themselves")
        # The Flash Next recipe now serves NVIDIA's FP4 checkpoint (~81 GiB loaded, ~108 GiB to start).
        self.assertGreaterEqual(flash["min_free_gib"], 105)
        self.assertEqual(laguna["kind"], "docker")
        args = laguna["docker_run"]
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1", "the model server stays off the network")
        self.assertIn("--api-key", args)
        self.assertEqual(args[args.index("--max-num-seqs") + 1], "4", "DFlash crashes at vLLM's default of 256")
        self.assertIn("--speculative-config", args)

    def test_flash_next_long_context_build_pins_a_revision_hugging_face_still_has(self):
        # azampatti squashed the INT4-AutoRound repo's history on 2026-11-01: the recipe's own pin (14642741) is gone,
        # so the install and both long windows pass the one commit left, or prepare.sh fails "Revision not found".
        tf = CATALOG["models"]["tfflash"]
        rev = "8b145d7f6505f71521a73646c268e51f6af532e4"
        step = tf["variants"]["long"]["fields"]["install"]["steps"][1]
        self.assertTrue(step["model_env"])
        self.assertEqual(step["env"]["MODEL_REVISION"], rev)
        long_windows = [c for c in tf["contexts"] if c.get("variant") == "long"]
        self.assertEqual({c["label"] for c in long_windows}, {"512K", "1M"})
        for c in long_windows:
            self.assertEqual(c["env"]["MODEL_REVISION"], rev, f"{c['label']} must start what prepare.sh fetched")

    def test_vllm_flash_next_serves_abliterated_at_512k(self):
        flash = CATALOG["models"]["flash"]
        self.assertIn(524288, [c["tokens"] for c in flash["contexts"]])
        ablit = next(s for s in flash["switches"] if s["name"] == "ablit")
        self.assertTrue(ablit["admin_only"] and ablit["needs_hf_token"])
        self.assertEqual(ablit["on"], {"ABLIT": "1"})
        self.assertEqual(ablit["fetch"]["cmd"], ["bash", "./download.sh"])
        self.assertEqual(ablit["fetch"]["marker"], "ABLIT_META.json")
        self.assertIn(ablit["gated_repo"], Engine.model_hf_repos(flash))

    def test_no_engine_phones_home(self):
        from engine import PRIVACY_ENV
        self.assertEqual(PRIVACY_ENV["VLLM_NO_USAGE_STATS"], "1")
        self.assertEqual(PRIVACY_ENV["HF_HUB_DISABLE_TELEMETRY"], "1")
        self.assertEqual(PRIVACY_ENV["TENSORFOLD_NO_UPDATE_CHECK"], "1")
        m = {"docker_run": ["--network", "host", "img", "--port", "1"]}
        args = Engine.docker_args(m)
        self.assertEqual(args[-5:], m["docker_run"], "the card's own arguments come last, the image among them")
        self.assertIn("VLLM_NO_USAGE_STATS=1", args[:args.index("--network")])
        self.assertNotEqual(Engine.args_hash(m), hashlib.sha256(json.dumps(m["docker_run"]).encode()).hexdigest()[:16],
                            "containers made before are recreated once, with the switches")
        self.assertNotIn("mia-labs", json.dumps(CATALOG).lower())

    def test_inkling_takes_images_and_runs_on_its_pinned_vllm_build(self):
        models = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        ink = models["inkling"]
        repo, rev = "thinkingmachines/Inkling-2-Mini", "b85c3cfa615fc413cc9af3379f491b963f3b586a"
        image = "vllm/vllm-openai:inkling-2-mini-arm64-7cb5dae"
        self.assertEqual(ink["kind"], "docker")
        self.assertTrue(ink["vision"], "Inkling takes images, so OpenClaw gets it as its image model too")
        self.assertEqual(Engine.model_hf_repos(ink), [repo])
        self.assertIn({"do": "hf_snapshot", "repo": repo, "revision": rev}, ink["install"]["steps"])
        self.assertIn({"do": "docker_pull", "image": image, "timeout": 7200}, ink["install"]["steps"])
        args = ink["docker_run"]
        self.assertIn(image, args)
        self.assertEqual(args[args.index("--revision") + 1], rev)
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1", "the model server stays off the network")
        self.assertEqual(args[args.index("--served-model-name") + 1], ink["served_id"])
        self.assertEqual(args[args.index("--max-model-len") + 1], str(ink["context"]))
        self.assertEqual(args[args.index("--reasoning-parser") + 1], "inkling")
        self.assertEqual(args[args.index("--tool-call-parser") + 1], "inkling")
        self.assertIn("image", json.loads(args[args.index("--limit-mm-per-prompt") + 1]))
        # vLLM claims gpu-memory-utilization × total memory at start, so the free-memory check must cover it.
        self.assertGreaterEqual(ink["min_free_gib"], float(args[args.index("--gpu-memory-utilization") + 1]) * 121)
        self.assertIn("/home/pat/.cache/huggingface:/root/.cache/huggingface", args)

    def test_qwen4_runs_on_the_official_llama_cpp_release(self):
        # Qwen4's GGUFs need llama.cpp b12969 or newer (ggml-org/llama.cpp#33626 brought its "qwen4" pre-tokenizer).
        # The DGX Spark card runs the project's own arm64 CUDA release (sm_121a kernels) from a small image built on
        # the box, and fetches one quantization of the repo, not all of it.
        models = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        q = models["qwen4"]
        # Unsloth rewrote the repo's history after the release: a1d33fca is gone from Hugging Face and 85a51187 holds
        # the same files, so the pin moved and what was downloaded at the old commit is linked into the new one
        repo, rev = "unsloth/Qwen4-35B-A3B-GGUF", "85a51187d937d87d799be9a10fa30732ee31432c"
        old = "a1d33fca9a3f7cab8a959f600ff3afb9a02d3aa3"
        include = ["UD-Q5_K_M/*", "mmproj-BF16.gguf"]
        build = CATALOG["builds"]["llamacpp-cuda"]
        self.assertEqual(q["kind"], "docker")
        self.assertIn({"do": "docker_build", "build": "llamacpp-cuda"}, q["install"]["steps"])
        self.assertIn({"do": "hf_snapshot", "repo": repo, "revision": rev, "include": include, "carry_from": [old]},
                      q["install"]["steps"])
        self.assertIn({"hf_snapshot": repo, "revision": rev, "include": include}, q["install"]["ready"])
        for name, v in q["variants"].items():   # the other quantizations were never downloaded at the old commit
            step = next(s for s in v["fields"]["install"]["steps"] if s["do"] == "hf_snapshot")
            self.assertEqual((step["revision"], step["include"][1:]), (rev, ["mmproj-BF16.gguf"]), name)
            self.assertNotIn("carry_from", step, name)
        self.assertIn({"docker_image_or_container": build["image"], "container": q["container"]}, q["install"]["ready"])
        self.assertEqual(Engine.model_hf_repos(q), [repo])
        tag = build["args"]["LLAMA_TAG"]
        self.assertGreaterEqual(int(tag[1:]), 12969)
        self.assertEqual(build["image"], f"swapper/llama-cpp-cuda:{tag}")
        for k in ("LLAMA_SHA256", "CUDART_SHA256"):
            self.assertRegex(build["args"][k], r"^[0-9a-f]{64}$")
        dockerfile = "\n".join(build["dockerfile"])
        self.assertIn("ubuntu-cuda-13.5-arm64", dockerfile)
        self.assertEqual(dockerfile.count("sha256sum -c"), 2, "both downloads are checked before they're unpacked")
        self.assertIn("{{ARGS:model}}", q["docker_run"], "the quantization, the window and the drafts are chosen")
        args = Engine.fill_slots(q["docker_run"], q["arg_slots"])   # as it starts by default: UD-Q5_K_M, 256K, MTP
        self.assertIn(build["image"], args)
        self.assertIn("/home/pat/.cache/huggingface:/root/.cache/huggingface:ro", args)
        snap = f"/root/.cache/huggingface/hub/models--unsloth--Qwen4-35B-A3B-GGUF/snapshots/{rev}/"
        for flag in ("--model", "--mmproj"):
            path = args[args.index(flag) + 1]
            self.assertTrue(path.startswith(snap), flag)
            self.assertTrue(fetch.matches_any(path[len(snap):], include), f"{flag} names a file the install fetches")
        self.assertTrue(args[args.index("--model") + 1].endswith("-00001-of-00002.gguf"),
                        "llama.cpp opens the first file; the second holds the engram")
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1", "the model server stays off the network")
        self.assertEqual(args[args.index("--api-key") + 1], "vllm-local")
        self.assertEqual(args[args.index("--alias") + 1], q["served_id"])
        self.assertEqual(args[args.index("--ctx-size") + 1], str(q["context"]))
        self.assertEqual(args[args.index("--spec-type") + 1], "draft-mtp")
        self.assertEqual(args[args.index("--override-tensor") + 1], "per_layer_token_embd=CPU",
                         "the engram is read from the disk, not loaded onto the GPU")
        self.assertTrue(q["vision"] and q["experimental"])
        self.assertEqual(q["inputs"], ["images"])
        halo = config.merge(site(), CATALOG, hardware.AMD_STRIX_HALO)["models"]["haloqwen4"]
        self.assertEqual(halo["llamacpp_min_build"], 12966, "Unsloth's b12966 mix carries ggml-org/llama.cpp#33626")
        self.assertEqual({f["path"] for f in halo["files"]},
                         {"UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00001-of-00002.gguf",
                          "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00002-of-00002.gguf", "mmproj-BF16.gguf"})
        self.assertTrue(all(f["repo"] == repo and f["revision"] == rev for f in halo["files"]),
                        "both cards run the same commit (the Halo keeps its files by path: nothing is fetched again)")

    def test_the_sglang_qwen4_image_is_the_published_one_with_the_pull_request_laid_over_it(self):
        # DFlash2 needs the Qwen4 hidden-state capture of sgl-project/sglang#55182, which lmsysorg/sglang:qwen4
        # wasn't built with: the image pins that one by digest and lays the pull request's Python over it, checked
        build = CATALOG["builds"]["sglang-qwen4-pr55182"]
        ref, sha = build["args"]["SGLANG_REF"], build["args"]["SGLANG_SHA256"]
        self.assertRegex(ref, r"^[0-9a-f]{40}$")
        self.assertRegex(sha, r"^[0-9a-f]{64}$")
        self.assertEqual(build["image"], f"swapper/sglang-qwen4:pr55182-{ref[:7]}")
        lines = build["dockerfile"]
        self.assertRegex(lines[0], r"^FROM lmsysorg/sglang@sha256:[0-9a-f]{64}$", "the base is pinned by digest")
        text = "\n".join(lines)
        self.assertIn("https://codeload.github.com/sgl-project/sglang/tar.gz/$SGLANG_REF", text)
        self.assertIn('echo "$SGLANG_SHA256  sglang.tgz" | sha256sum -c -', text)
        self.assertLess(text.index("sha256sum -c"), text.index("tar -xzf"), "checked before it's unpacked")
        self.assertIn("grep -q AuxHiddenStateList", text, "the build fails if the capture isn't there")
        self.assertNotRegex(text, r"pip3? install", "nothing is compiled or fetched from PyPI")
        nv = CATALOG["models"]["qwen4nvfp4"]
        self.assertIn(build["image"], nv["docker_run"])
        self.assertIn({"do": "docker_build", "build": "sglang-qwen4-pr55182"}, nv["install"]["steps"])
        self.assertGreaterEqual(nv["start_timeout_s"], 1800, "the first start compiles SGLang's kernels")

    def test_the_vllm_qwen4_image_is_vllms_own_pinned_by_digest(self):
        # vllm/vllm-openai:qwen4 is a tag vLLM can push again: the build pins its manifest list by digest and only
        # names it, so a re-pushed tag doesn't change what the card runs and the Storage tab can track the image
        build = CATALOG["builds"]["vllm-qwen4"]
        self.assertEqual(build["dockerfile"], [
            "FROM vllm/vllm-openai@sha256:63a160daa7b2c7eac713d2097c6d84d52d4ccf9a935788acdd610a563d39d286"])
        self.assertEqual(build["image"], "swapper/vllm-qwen4:f247de7", "vLLM 0.1.dev26393+gf247de72b")
        card = CATALOG["models"]["qwen4vllm"]
        self.assertIn(build["image"], card["docker_run"])
        self.assertIn({"do": "docker_build", "build": "vllm-qwen4"}, card["install"]["steps"])
        self.assertFalse([a for a in card["docker_run"] if "vllm/vllm-openai" in a], "never the moving tag")
        self.assertNotIn("vllm/vllm-openai", json.dumps(card["install"]))
        self.assertGreaterEqual(card["start_timeout_s"], 900, "the first start compiles FlashInfer kernels")

    def test_hugging_face_models_share_weights_with_the_recipes(self):
        models = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        fp4 = models["vllmfp4"]
        repo, rev = "nvidia/Qwen3.8-Flash-Next-FP4-Local", "b9ce18a6887e18c089fdea8509a33e63429a3300"
        self.assertIn(repo, Engine.model_hf_repos(models["tfflash"]))
        self.assertIn(repo, Engine.model_hf_repos(fp4))
        self.assertIn({"do": "hf_snapshot", "repo": repo, "revision": rev}, fp4["install"]["steps"])
        self.assertEqual(fp4["docker_run"][fp4["docker_run"].index("--revision") + 1], rev)
        # one Hugging Face cache for every recipe, mounted where huggingface_hub looks
        self.assertIn("/home/pat/.cache/huggingface:/root/.cache/huggingface", fp4["docker_run"])
        ornith = models["ornith"]
        self.assertEqual(Engine.model_hf_repos(ornith), ["Mia-AiLab/Ornith-1.5-122B-EXL3-EAQv1-4-bpw"])
        self.assertTrue(ornith["experimental"])
        self.assertFalse(ornith["template_kwargs"], "TabbyAPI isn't sent chat_template_kwargs in the speed check")

    def test_profiles_and_builds_are_well_formed(self):
        self.assertTrue(CATALOG["profiles"] and CATALOG["builds"])
        known = {"REPO", "REPO_DIR", "SLUG", "KEY", "COMMIT", "CTX", "UTIL", "HOME", "API_KEY", "API_PORT", "USER",
                 *CATALOG["snippets"]}
        for name, p in CATALOG["profiles"].items():
            for field in ("label", "platforms", "formats", "engine", "entry"):
                self.assertIn(field, p, f"profile {name} lacks {field}")
            for ph in re.findall(r"\{\{([A-Z_]+)\}\}", json.dumps(p["entry"])):
                self.assertIn(ph, known, f"profile {name} uses {{{{{ph}}}}} that nothing fills in")
            for step in p["entry"]["install"]["steps"]:
                if step.get("build"):
                    self.assertIn(step["build"], CATALOG["builds"])
        for name, b in CATALOG["builds"].items():
            self.assertTrue(b["dockerfile"][0].startswith("FROM "))
            self.assertTrue(b["image"].startswith("swapper/"))

    def test_llama_cpp_cards_pass_no_load_flag_llama_cpp_has_removed(self):
        # llama-server exits on --no-mmap and the other flags b10875 replaced with --load-mode; every
        # llama.cpp the Provisioning tab installs is newer than that
        cards = {k: m for k, m in CATALOG["models"].items() if m.get("kind") == "llamacpp"}
        cards |= {f"profile {k}": p["entry"] for k, p in CATALOG["profiles"].items() if p["entry"]["kind"] == "llamacpp"}
        self.assertGreaterEqual(len(cards), 5)
        for name, m in cards.items():
            args = m.get("args") or []
            self.assertFalse(set(args) & set(LLAMA_LOAD_FLAGS), name)
            self.assertIn("--load-mode", args, name)
        for name in ("halo27b", "halo27b-q8", "haloflash", "profile llamacpp-gguf"):
            args = cards[name]["args"]
            self.assertEqual(args[args.index("--load-mode") + 1], "none", f"{name} reads its weights in, as before")

    def test_render_fills_known_placeholders_only(self):
        out = config.render({"a": "{{HOME}}/x", "b": ["{{USER}}", "{{NOPE}}"], "c": 3}, {"HOME": "/home/pat", "USER": "pat"})
        self.assertEqual(out, {"a": "/home/pat/x", "b": ["pat", "{{NOPE}}"], "c": 3})

    def test_platform_filtering(self):
        spark = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        halo = config.merge(site(), CATALOG, hardware.AMD_STRIX_HALO)["models"]
        self.assertIn("tf27b", spark)
        self.assertIn("nemotron", spark)
        self.assertNotIn("halo27b", spark)
        self.assertIn("halo27b", halo)
        self.assertIn("haloflash", halo)
        self.assertNotIn("tf27b", halo)
        self.assertIn("qwen4", spark)
        self.assertIn("haloqwen4", halo)
        self.assertNotIn("haloqwen4", spark)
        self.assertEqual(spark["tf27b"]["dir"], "/home/pat/Qwen3.8-27B-DGX-Spark-TensorFold")

    def test_site_entry_merges_over_catalog_field_by_field(self):
        # An old box's config: its own "standard" entry with no platforms/perf/install.
        old = {"title": "My 27B", "kind": "sglang-docker", "container": "qwen3.8-27b-sglang",
               "served_id": "qwen3.8-27b-sglang", "context": 1000000, "docker_run": ["custom"]}
        merged = config.merge(site(models={"standard": old}), CATALOG, hardware.NVIDIA_GB10)["models"]["standard"]
        self.assertEqual(merged["title"], "My 27B")
        self.assertEqual(merged["docker_run"], ["custom"])
        self.assertIn("perf", merged)          # new field arrives from the catalog
        self.assertEqual(merged["source"], "catalog+site")

    def test_upgraded_1x_box_gets_catalog_titles_without_duplicates(self):
        legacy = json.loads((ROOT / "swapper" / "legacy_v1.json").read_text())["models"]
        rendered = config.render(legacy, {"USER": "pat"})
        merged = config.merge(site(models=rendered), CATALOG, hardware.NVIDIA_GB10)["models"]
        titles = [m["title"] for m in merged.values()]
        self.assertEqual(len(titles), len(set(titles)), titles)
        self.assertEqual(merged["standard"]["title"], "Qwen3.8 27B (SGLang)")
        self.assertEqual(merged["flash"]["title"], "Qwen3.8 Flash Next (vLLM)")
        self.assertEqual(merged["standard"]["source"], "catalog")

    def test_upgraded_box_keeps_its_own_edits(self):
        legacy = config.render(json.loads((ROOT / "swapper" / "legacy_v1.json").read_text())["models"], {"USER": "pat"})
        legacy["standard"]["min_free_gib"] = 80
        merged = config.merge(site(models=legacy), CATALOG, hardware.NVIDIA_GB10)["models"]["standard"]
        self.assertEqual(merged["min_free_gib"], 80)
        self.assertEqual(merged["title"], "Qwen3.8 27B (SGLang)")

    def test_api_key_and_port_reach_the_model_args(self):
        merged = config.merge(site(api_key="sk-spark-abc", api_port=9999), CATALOG, hardware.NVIDIA_GB10)["models"]
        args = merged["standard"]["docker_run"]
        self.assertEqual(args[args.index("--api-key") + 1], "sk-spark-abc")
        self.assertEqual(args[args.index("--port") + 1], "9999")
        self.assertEqual(merged["tfflash"]["env"]["TENSORFOLD_API_KEY"], "sk-spark-abc")

    def test_broken_site_config_fails_loudly(self):
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "models.json"
            bad.write_text('{"api_key": "x",}')
            with self.assertRaises(config.ConfigError):
                config.load_site(bad)
            bad.write_text('{"api_key": "x"}')
            with self.assertRaises(config.ConfigError):
                config.load_site(bad)

    def test_hidden_and_site_only_models(self):
        extra = {"title": "Mine", "kind": "sglang-docker", "container": "mine", "served_id": "mine", "context": 1000}
        merged = config.merge(site(hidden_models=["nemotron"], models={"mine": extra}), CATALOG, hardware.NVIDIA_GB10)
        self.assertNotIn("nemotron", merged["models"])
        self.assertEqual(merged["models"]["mine"]["source"], "site")  # no platforms: runs anywhere

    def test_root_user_home(self):
        self.assertEqual(config.site_values({"openclaw": {"user": "root"}})["HOME"], "/root")


# ─────────────────────────────── hardware ───────────────────────────────

class HardwareTests(unittest.TestCase):
    def test_forced(self):
        self.assertEqual(hardware.detect(lambda *a, **k: (127, ""), "amd-strix-halo")[0], hardware.AMD_STRIX_HALO)

    def test_nvidia_smi(self):
        sh = lambda cmd, **k: (0, "GPU 0: NVIDIA GB10 (UUID: GPU-123)") if cmd[0] == "nvidia-smi" else (127, "")
        self.assertEqual(hardware.detect(sh, "auto"), (hardware.NVIDIA_GB10, "GPU 0: NVIDIA GB10 (UUID: GPU-123)"))

    def test_fallback_is_spark(self):
        old = os.environ.pop("SWAPPER_PLATFORM", None)
        try:
            if not Path("/proc/cpuinfo").exists():
                self.assertEqual(hardware.detect(lambda *a, **k: (127, ""))[0], hardware.NVIDIA_GB10)
        finally:
            if old is not None:
                os.environ["SWAPPER_PLATFORM"] = old


# ─────────────────────────────── tokens ───────────────────────────────

class TokenTests(TempDir):
    def test_create_verify_revoke(self):
        store = tokens.TokenStore(self.tmp / "tokens.json")
        tok, info = store.create("pat", "Vision on laptop")
        self.assertRegex(tok, tokens.TOKEN_RE)
        self.assertEqual(store.verify(tok)["user"], "pat")
        self.assertIsNone(store.verify(tok[:-1] + ("A" if tok[-1] != "A" else "B")))
        self.assertIsNone(store.verify("sst_zzzzzzzz_" + "a" * 43))
        self.assertIsNone(store.verify(None))
        stored = json.loads((self.tmp / "tokens.json").read_text())
        self.assertNotIn(tok.split("_", 2)[2], json.dumps(stored), "the secret itself is never stored")
        self.assertEqual(oct((self.tmp / "tokens.json").stat().st_mode & 0o777), "0o600")
        self.assertFalse(store.revoke(info["id"], user="someone-else"))
        self.assertTrue(store.revoke(info["id"], user="pat"))
        self.assertIsNone(store.verify(tok))

    def test_revoke_user(self):
        store = tokens.TokenStore(self.tmp / "t.json")
        a, _ = store.create("a", "x")
        b, _ = store.create("b", "y")
        store.revoke_user("a")
        self.assertIsNone(store.verify(a))
        self.assertIsNotNone(store.verify(b))

    def test_connection_code_round_trip(self):
        info = {"name": "DGX Spark (spark-1)", "hostname": "spark-1", "platform": "nvidia-gb10", "version": "2.0.0",
                "swapper_url": "https://10.0.0.5:8999", "api_base": "https://10.0.0.5:11443/v1",
                "api_key": "vllm-local", "model": "Qwen3.8-27B", "context": 262144, "fingerprint": "AA:" * 31 + "AA"}
        code = tokens.connection_code(info, "sst_1a2b3c4d_" + "x" * 43, "pat")
        self.assertTrue(code.startswith("SSC1:"))
        self.assertNotIn("=", code)
        decoded = tokens.decode_code("  " + code[:30] + "\n" + code[30:] + "\n")
        self.assertEqual(decoded["v"], 1)
        self.assertEqual(decoded["token"], "sst_1a2b3c4d_" + "x" * 43)
        self.assertEqual(decoded["api_base"], info["api_base"])
        self.assertEqual(decoded["user"], "pat")
        self.assertEqual(tokens.decode_code(json.dumps(decoded))["model"], "Qwen3.8-27B")


# ─────────────────────────────── updater ───────────────────────────────

class UpdaterTests(unittest.TestCase):
    def test_versions(self):
        self.assertEqual(updater.parse_version("v2.10.3"), (2, 10, 3))
        self.assertEqual(updater.parse_version("2.1"), (2, 1, 0))
        self.assertEqual(updater.parse_version("2.0.0-rc1"), (2, 0, 0))
        self.assertTrue(updater.newer("2.0.1", "2.0.0"))
        self.assertTrue(updater.newer("2.10.0", "2.9.9"))
        self.assertFalse(updater.newer("2.0.0", "2.0.0"))
        self.assertFalse(updater.newer(None, "2.0.0"))
        self.assertFalse(updater.newer("1.9.9", "2.0.0"))

    def test_due_only_on_sunday_after_the_slot(self):
        sunday_early = datetime(2026, 10, 18, 2, 59)      # 2026-10-18 is a Sunday
        sunday_late = datetime(2026, 10, 18, 3, 20)
        monday = datetime(2026, 10, 19, 4, 0)
        self.assertEqual(sunday_late.weekday(), 6)
        self.assertFalse(updater.due(sunday_early, 3, 10, None))
        self.assertTrue(updater.due(sunday_late, 3, 10, None))
        self.assertFalse(updater.due(monday, 3, 10, None))
        checked = datetime(2026, 10, 18, 3, 11).timestamp()
        self.assertFalse(updater.due(sunday_late, 3, 10, checked))
        last_week = datetime(2026, 10, 11, 3, 15).timestamp()
        self.assertTrue(updater.due(sunday_late, 3, 10, last_week))

    def test_next_slot(self):
        wed = datetime(2026, 10, 14, 12, 0)
        self.assertEqual(updater.next_slot(wed, 3, 7), datetime(2026, 10, 18, 3, 7))
        sunday_after = datetime(2026, 10, 18, 9, 0)
        self.assertEqual(updater.next_slot(sunday_after, 3, 7), datetime(2026, 10, 25, 3, 7))


# ─────────────────────────────── installer ───────────────────────────────

class InstallerTextTests(unittest.TestCase):
    def test_nginx_front_requires_the_key(self):
        conf = nginx_front_conf(site(), "/etc/spark-swapper/tls.crt", "/etc/spark-swapper/tls.key")
        self.assertTrue(conf.startswith("# Written by Spark Swapper"))
        self.assertIn('"~^(?i:bearer)[ \\t]+vllm\\-local$" 1;', conf)
        self.assertIn('"~^vllm\\-local$" 1;', conf)
        self.assertIn(f"# api-key-sha256: {hashlib.sha256(b'vllm-local').hexdigest()}", conf)
        self.assertIn('if ($swapper_auth = "00")', conf)
        self.assertIn("return 401", conf)
        self.assertIn("proxy_pass http://127.0.0.1:8888;", conf)
        self.assertIn("proxy_pass http://127.0.0.1:18789;", conf)
        self.assertIn("listen 11443 ssl;", conf)

    def test_nginx_map_keywords_cannot_collide(self):
        conf = nginx_front_conf(site(api_key="default"), "c", "k")
        self.assertIn('"~^default$" 1;', conf)
        self.assertNotIn('"default" 1;', conf)

    def test_nginx_front_without_key_and_bad_key(self):
        conf = nginx_front_conf(site(api_key=""), "c", "k")
        self.assertNotIn("swapper_auth", conf)
        with self.assertRaises(InstallFailed):
            nginx_front_conf(site(api_key='bad"key'), "c", "k")

    def test_grub_edit(self):
        before = 'GRUB_DEFAULT=0\nGRUB_CMDLINE_LINUX_DEFAULT="quiet splash amdgpu.gttsize=126976 ttm.pages_limit=5"\n'
        after = grub_with_gpu_limit(before, 28311552)
        self.assertIn('GRUB_CMDLINE_LINUX_DEFAULT="quiet splash ttm.pages_limit=28311552 ttm.page_pool_size=28311552"', after)
        self.assertNotIn("gttsize", after)
        self.assertEqual(grub_with_gpu_limit(after, 28311552), after, "idempotent")
        appended = grub_with_gpu_limit("GRUB_DEFAULT=0\n", 100)
        self.assertIn('GRUB_CMDLINE_LINUX_DEFAULT="ttm.pages_limit=100 ttm.page_pool_size=100"', appended)


# ─────────────────────────────── engine ───────────────────────────────

class EngineTests(TempDir):
    def make(self, platform="amd-strix-halo", **site_extra):
        os.environ["SWAPPER_PLATFORM"] = platform
        cfg = self.tmp / "models.json"
        cfg.write_text(json.dumps(site(**site_extra)))
        return Engine(cfg, self.tmp / "state", catalog_path=ROOT / "swapper" / "catalog.json", conf_dir=self.tmp)

    def tearDown(self):
        os.environ.pop("SWAPPER_PLATFORM", None)
        super().tearDown()

    def test_serves(self):
        self.assertTrue(Engine.serves({"served_id": "a"}, {"id": "a"}))
        self.assertFalse(Engine.serves({"served_id": "a"}, {"id": "b"}))
        nem = CATALOG["models"]["nemotron"]
        path_id = "/root/.cache/huggingface/hub/models--nvidia--NVIDIA-Nemotron-3.5-Lightning-30B-A3B-NVFP4/snapshots/abc"
        self.assertTrue(Engine.serves(nem, {"id": path_id}))
        self.assertTrue(Engine.serves(nem, {"id": "nemotron-3.5-lightning"}))
        self.assertFalse(Engine.serves(nem, None))

    def test_openclaw_switched_off_is_not_repointed(self):
        import engine as engine_mod
        from unittest import mock
        binary = self.tmp / "openclaw"
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        oc = dict(site()["openclaw"], bin=str(binary))
        eng = self.make(openclaw=dict(oc, enabled=False))
        self.assertTrue(eng.openclaw_installed())
        self.assertFalse(eng.openclaw_in_use(), '"enabled": false switches it off')
        for answer, in_use in [((1, "disabled"), False), ((1, "masked"), False), ((0, "enabled"), True),
                               ((1, "Failed to get unit file state for openclaw-gateway.service: No such file"), True)]:
            eng = self.make(openclaw=oc)
            with mock.patch.object(engine_mod, "sh", return_value=answer):
                self.assertEqual(eng.openclaw_in_use(), in_use, answer)
        self.assertEqual(self.make(vision_port=9443).vision_state()["port"], 9443)

    def test_split_ref(self):
        self.assertEqual(Engine.split_ref("unsloth/Qwen3.8-Flash-Next-GGUF/UD-Q3_K_XL/a.gguf"),
                         ("unsloth/Qwen3.8-Flash-Next-GGUF", "UD-Q3_K_XL/a.gguf"))

    def fake_llama(self, mtp: bool) -> Path:
        exe = self.tmp / "bin" / "llama-server"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("#!/bin/sh\necho 'usage: llama-server [options]'\n"
                       + ("echo '--spec-type TYPE  (none, draft, draft-mtp)'\n" if mtp else ""))
        exe.chmod(0o755)
        return exe

    def test_llama_argv_with_and_without_mtp(self):
        eng = self.make()
        for mtp in (True, False):
            exe = self.fake_llama(mtp)
            eng._mtp_cache.clear()
            eng.save_state(llamacpp={"bin": str(exe), "tag": "t"})
            argv = eng.llama_argv("haloflash")
            self.assertEqual(argv[0], str(exe))
            model = argv[argv.index("--model") + 1]
            self.assertTrue(model.endswith("unsloth/Qwen3.8-Flash-Next-GGUF/UD-Q3_K_XL/Qwen3.8-Flash-Next-UD-Q3_K_XL-00001-of-00003.gguf"))
            self.assertEqual(argv[argv.index("--alias") + 1], "qwen3.8-flash-next")
            self.assertEqual(argv[argv.index("--host") + 1], "127.0.0.1")
            self.assertEqual(argv[argv.index("--api-key") + 1], "vllm-local")
            if mtp:
                self.assertIn("draft-mtp", argv)
                self.assertTrue(argv[argv.index("-md") + 1].endswith("MTP/mtp-Qwen3.8-Flash-Next-shared-Q8_0.gguf"))
            else:
                self.assertNotIn("draft-mtp", argv)
                self.assertNotIn("-md", argv)

    def test_qwen4_on_a_strix_halo_needs_a_llama_cpp_that_knows_it(self):
        eng = self.make()
        exe = self.fake_llama(True)
        eng._mtp_cache.clear()
        eng.save_state(llamacpp={"bin": str(exe), "tag": "b12973-mix-0123abc"})
        argv = eng.llama_argv("haloqwen4")
        self.assertTrue(Path(argv[argv.index("--model") + 1]).as_posix().endswith(
            "unsloth/Qwen4-35B-A3B-GGUF/UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00001-of-00002.gguf"))
        self.assertTrue(Path(argv[argv.index("--mmproj") + 1]).as_posix().endswith(
            "unsloth/Qwen4-35B-A3B-GGUF/mmproj-BF16.gguf"))
        self.assertEqual(argv[argv.index("--spec-type") + 1], "draft-mtp")
        self.assertNotIn("-md", argv, "the MTP head is in the model file itself")
        self.assertEqual(eng.llama_build(), 12973)
        job = Job("haloqwen4", None, ["preflight"])
        # a build from before Qwen4 support (no "qwen4" pre-tokenizer) is refused before anything is stopped
        eng.save_state(llamacpp={"bin": str(exe), "tag": "b12858-mix-86f7dbf"})
        with self.assertRaisesRegex(SwapFailed, "b12966 or newer.*b12858"):
            eng.preflight("haloqwen4", job)
        # Unsloth's first build with Qwen4 merges ggml-org/llama.cpp#33626 into b12966, ahead of upstream's b12969;
        # it gets as far as the files (not downloaded here)
        eng.save_state(llamacpp={"bin": str(exe), "tag": "b12966-mix-e49c75f"})
        with self.assertRaisesRegex(SwapFailed, "isn't downloaded yet"):
            eng.preflight("haloqwen4", job)
        # cards without a minimum don't care about the build
        eng.save_state(llamacpp={"bin": str(exe), "tag": "b100"})
        with self.assertRaisesRegex(SwapFailed, "isn't downloaded yet"):
            eng.preflight("haloflash", job)

    def test_cards_saved_with_removed_load_flags_still_start(self):
        eng = self.make()
        exe = self.fake_llama(False)
        eng.save_state(llamacpp={"bin": str(exe), "tag": "b12966-mix-e49c75f"})
        argv = eng.llama_argv("haloflash")
        self.assertEqual(argv[argv.index("--load-mode") + 1], "none")
        # a GGUF added from Hugging Face before 2.4.1 kept the profile's "--no-mmap"; a site override may hold others
        eng.models["halo27b"] = {**eng.models["halo27b"],
                                 "args": ["--ctx-size", "4096", "--kv-unified", "--no-mmap", "--jinja", "--mlock"]}
        argv = eng.llama_argv("halo27b")
        self.assertFalse(set(argv) & set(LLAMA_LOAD_FLAGS), "llama-server would exit on these")
        self.assertEqual(argv[argv.index("--ctx-size"):],
                         ["--ctx-size", "4096", "--kv-unified", "--load-mode", "none", "--jinja", "--load-mode", "mlock"])

    def test_hf_install_state(self):
        eng = self.make()
        self.assertFalse(eng.install_state("halo27b", fresh=True)["installed"])
        exe = self.fake_llama(True)
        eng.save_state(llamacpp={"bin": str(exe), "tag": "t"})
        f = eng.local_file("lmstudio-community/Qwen3.8-27B-GGUF", "Qwen3.8-27B-Q4_K_M.gguf")
        f.parent.mkdir(parents=True)
        f.write_bytes(b"x" * 10)
        self.assertFalse(eng.install_state("halo27b", fresh=True)["installed"], "no verified marker yet")
        f.with_name(f.name + ".ok").write_text(json.dumps({"size": 10}))
        self.assertTrue(eng.install_state("halo27b", fresh=True)["installed"])
        f.write_bytes(b"x" * 11)
        self.assertFalse(eng.install_state("halo27b", fresh=True)["installed"], "size changed")

    def test_recipe_install_state(self):
        eng = self.make(platform="nvidia-gb10", openclaw={"user": "pat", "home": str(self.tmp / "home")})
        st = eng.install_state("tf27b", fresh=True)
        self.assertFalse(st["installed"])
        d = self.tmp / "home" / "Qwen3.8-27B-DGX-Spark-TensorFold"
        d.mkdir(parents=True)
        (d / "start.sh").write_text("#!/bin/sh\n")
        marker = self.tmp / "home" / ".cache/tensorfold-qwen38-27b/.prepared"
        marker.parent.mkdir(parents=True)
        marker.write_text("ok")
        self.assertTrue(eng.install_state("tf27b", fresh=True)["installed"])

    def test_cert_fingerprint_matches_openssl(self):
        if not shutil.which("openssl"):
            self.skipTest("openssl not available")
        crt, key = self.tmp / "c.crt", self.tmp / "c.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-keyout", str(key), "-out", str(crt), "-subj", "/CN=test"], check=True, capture_output=True)
        out = subprocess.run(["openssl", "x509", "-in", str(crt), "-noout", "-fingerprint", "-sha256"],
                             check=True, capture_output=True, text=True).stdout
        self.assertEqual(cert_fingerprint(crt), out.strip().split("=", 1)[1])

    def test_keyless_model_refused_behind_an_open_front(self):
        import engine as engine_mod
        eng = self.make(platform="nvidia-gb10", openclaw={"user": "pat", "home": str(self.tmp / "home")})
        d = self.tmp / "home" / "Qwen3.8-27B-DGX-Spark-TensorFold"
        d.mkdir(parents=True)
        (d / "start.sh").write_text("#!/bin/sh\n")
        conf = self.tmp / "front.conf"
        old_conf, old_port = engine_mod.FRONT_CONF, engine_mod.port_open
        engine_mod.FRONT_CONF = conf
        engine_mod.port_open = lambda *a, **k: True
        eng.ensure_docker_group = lambda job: None
        try:
            job = engine_mod.Job("tf27b", None, ["prepare"])
            conf.write_text("server { listen 11443 ssl; }")            # someone else's front
            with self.assertRaises(engine_mod.SwapFailed):
                eng.preflight("tf27b", job)
            conf.write_text(nginx_front_conf(site(), "c", "k"))          # ours, same key
            eng.preflight("tf27b", job)
            conf.write_text(nginx_front_conf(site(api_key="old"), "c", "k"))   # ours, stale key
            with self.assertRaises(engine_mod.SwapFailed):
                eng.preflight("tf27b", job)
            self.assertTrue(Engine.own_key(eng.models["tfflash"]))
            self.assertFalse(Engine.own_key(eng.models["nemotron"]))
            self.assertTrue(Engine.own_key(eng.models["standard"]))
        finally:
            engine_mod.FRONT_CONF, engine_mod.port_open = old_conf, old_port

    def test_container_reused_only_with_current_settings(self):
        import engine as engine_mod
        eng = self.make(platform="nvidia-gb10")
        m = eng.models["standard"]
        replies = {}
        old = engine_mod.sh
        engine_mod.sh = lambda cmd, **k: replies["inspect"]
        try:
            replies["inspect"] = (0, f"{Engine.args_hash(m)}|[]")
            self.assertTrue(eng.container_current(m))
            replies["inspect"] = (0, "0123456789abcdef|[]")
            self.assertFalse(eng.container_current(m))
            replies["inspect"] = (0, '<no value>|["--port", "8888", "--api-key", "vllm-local"]')
            self.assertTrue(eng.container_current(m), "a 1.x container with today's key is kept")
            replies["inspect"] = (0, '<no value>|["--port", "8888", "--api-key", "something-else"]')
            self.assertFalse(eng.container_current(m))
            replies["inspect"] = (1, "")
            self.assertFalse(eng.container_current(m))
        finally:
            engine_mod.sh = old

    def test_user_commands_get_a_clean_environment(self):
        eng = self.make()
        argv, env = eng.run_cmd({"as": "user"}, ["bash", "x.sh"], {"PORT": 8888, "TENSORFOLD_API_KEY": "k"})
        self.assertEqual(argv[-2:], ["bash", "x.sh"])
        self.assertEqual(env["HOME"], "/home/pat")
        self.assertEqual(env["TENSORFOLD_API_KEY"], "k")
        self.assertNotIn("k", " ".join(argv), "secrets go in the environment, not the command line")
        if os.geteuid() == 0:
            self.assertEqual(argv[0], "setpriv")

    def test_updating_blocks_swaps(self):
        eng = self.make()
        (self.tmp / "state" / "update-result.json").write_text(json.dumps({"state": "running", "started": time.time()}))
        self.assertTrue(eng.updating())
        with self.assertRaisesRegex(RuntimeError, "updating"):
            eng.begin_swap("halo27b")
        (self.tmp / "state" / "update-result.json").write_text(json.dumps({"state": "running", "started": time.time() - 4000}))
        self.assertFalse(eng.updating(), "a stale handoff doesn't block forever")

    def test_public_host(self):
        eng = self.make()
        self.assertEqual(eng.public_host("192.168.1.9:8999"), "192.168.1.9")
        self.assertEqual(eng.public_host("spark.local"), "spark.local")
        self.assertEqual(eng.public_host("localhost:8999"), "10.0.0.5")
        self.assertEqual(eng.public_host("[fe80::1]:8999"), "fe80::1")
        self.assertEqual(eng.public_host(None), "10.0.0.5")

    # ── pictures & context ──
    def serving(self, key, context, available=30.0):
        """A status() answer with `key` serving `context` tokens."""
        return {"active": key, "loading": None, "memory": {"available": available},
                "models": {key: {"served_context": context}}}

    def test_context_choice_rewrites_the_flash_card_and_persists(self):
        from unittest import mock
        eng = self.make(platform="nvidia-gb10")
        flash = eng.models["flash"]
        self.assertEqual(flash["context"], 524288)
        self.assertEqual(flash["env"]["YARN"], "1")
        with mock.patch.object(eng, "status", return_value={"active": None, "loading": None, "models": {}}):
            self.assertIsNone(eng.begin_context("flash", 262144), "not serving: saved for next time, no restart")
        for e in (eng, self.make(platform="nvidia-gb10")):   # and a restarted Swapper keeps it
            flash = e.models["flash"]
            self.assertEqual(flash["context"], 262144)
            self.assertEqual(flash["env"]["YARN"], "0")
            self.assertEqual(flash["env"]["MAX_MODEL_LEN"], "262144")
            self.assertEqual(flash["env"]["HOST_RESERVE_GIB"], "37")
            self.assertNotIn("YARN_MAX_MODEL_LEN", flash["env"])
        self.assertEqual(json.loads(eng.config_path.read_text())["models"], {}, "the site config isn't touched")
        self.assertRegex("\n".join(eng.activity_tail()), r"context set to 256K")
        summary = eng.model_summary("flash", eng.models["flash"], False, False, None, {})
        self.assertEqual([c["tokens"] for c in summary["contexts"]], [262144, 524288])

    def test_context_change_is_only_for_flash_windows(self):
        from unittest import mock
        eng = self.make(platform="nvidia-gb10")
        with mock.patch.object(eng, "status", return_value={"active": None, "loading": None, "models": {}}):
            with self.assertRaisesRegex(ValueError, "256K or 512K"):
                eng.begin_context("flash", 1000000)
            with self.assertRaisesRegex(ValueError, "Unknown"):
                eng.begin_context("nope", 262144)
            other = next(k for k, m in eng.models.items() if not m.get("contexts"))
            with self.assertRaisesRegex(ValueError, "can't be changed"):
                eng.begin_context(other, 262144)

    def test_serving_the_same_window_restarts_nothing(self):
        from unittest import mock
        eng = self.make(platform="nvidia-gb10")
        with mock.patch.object(eng, "status", return_value=self.serving("flash", 524288)):
            self.assertIsNone(eng.begin_context("flash", 524288))
        self.assertIsNone(eng.job)

    def pictures_engine(self):
        home = self.tmp / "home"
        (home / ".local" / "bin").mkdir(parents=True)
        (home / ".local" / "bin" / "qwen-image").write_text("#!/bin/sh\n")
        (home / ".config" / "systemd" / "user").mkdir(parents=True)
        (home / ".config" / "systemd" / "user" / "qwen-image.service").write_text("[Service]\n")
        eng = self.make(platform="nvidia-gb10", openclaw=dict(site()["openclaw"], home=str(home)))
        return eng, home / "qwen-image" / "enabled.json"

    def test_pictures_switch_and_its_checks(self):
        from unittest import mock
        eng, flag = self.pictures_engine()
        calls = []

        def systemctl(*args, timeout=30):
            calls.append(args)
            return 0, "active" if args[0] == "is-active" else ""
        with mock.patch.object(eng, "_user_systemctl", side_effect=systemctl), \
                mock.patch.object(eng, "box_owner", return_value=None):
            with mock.patch.object(eng, "status", return_value=self.serving("flash", 524288)):
                self.assertTrue(eng.pictures_enabled(), "on until the switch is first used")
                st = eng.pictures_status()
                self.assertFalse(st["ready"])
                self.assertIn("no room", next(c["text"] for c in st["checks"] if c["key"] == "context"))
                with self.assertRaisesRegex(RuntimeError, "256K first"):
                    eng.set_pictures(True)
                st = eng.set_pictures(False, by="a test")
                self.assertFalse(json.loads(flag.read_text())["enabled"])
                self.assertIn(("stop", "qwen-image.service"), calls, "off stops ComfyUI at once")
                self.assertEqual(st["summary"], "Off")
            with mock.patch.object(eng, "status", return_value=self.serving("flash", 262144, available=12.0)):
                st = eng.set_pictures(True, by="a test")
                self.assertTrue(json.loads(flag.read_text())["enabled"])
                self.assertTrue(st["ready"], "ComfyUI is loaded, so little free memory is fine")
                self.assertRegex("\n".join(eng.activity_tail()), r"Pictures turned on \(a test\)")

    def test_pictures_not_installed(self):
        eng = self.make(platform="nvidia-gb10", openclaw=dict(site()["openclaw"], home=str(self.tmp / "empty")))
        self.assertFalse(eng.pictures_installed())
        with self.assertRaisesRegex(ValueError, "aren't installed"):
            eng.set_pictures(True)

    # ── Flash Next on TensorFold v1.2.7: its windows and switches ──
    def flash_tf_engine(self, recipe_files=("scripts/ablit_view.py", "tools/test_pdf_input.py",
                                            "patches/0005-flashnext-cuda-video.patch")):
        home = self.tmp / "home"
        recipe = home / "Qwen3.8-Flash-Next-Single-DGX-Spark-TensorFold"
        for f in recipe_files:
            (recipe / f).parent.mkdir(parents=True, exist_ok=True)
            (recipe / f).write_text("")
        return self.make(platform="nvidia-gb10", openclaw=dict(site()["openclaw"], home=str(home)))

    def not_serving(self):
        return {"active": None, "loading": None, "models": {}}

    def test_flash_next_tensorfold_defaults_are_the_recipes(self):
        eng = self.flash_tf_engine()
        m = eng.models["tfflash"]
        self.assertEqual(m["context"], 262144)
        for k, v in {"CONTEXT": "262144", "PARALLEL": "5", "TENSORFOLD_MEMORY_RESERVE_GIB": "9", "ABLIT": "0",
                     "VIDEO": "0", "PDF": "0", "THINKING": "1", "HOST": "127.0.0.1"}.items():
            self.assertEqual(m["env"][k], v, k)
        self.assertEqual(m["switches_on"], {"ablit": False, "video": False, "pdf": False, "thinking": True})
        self.assertEqual(m["inputs"], ["images"])
        self.assertFalse(eng.needs_hf_token(m))
        s = eng.model_summary("tfflash", m, False, False, None, {})
        self.assertEqual([c["tokens"] for c in s["contexts"]], [262144, 131072, 524288, 1048576])
        self.assertEqual([c["pictures"] for c in s["contexts"]], [False, True, False, False])
        self.assertEqual([c["variant"] for c in s["contexts"]], [None, None, "long", "long"])
        self.assertFalse(s["contexts"][3]["installed"], "the long-context build isn't installed yet")
        self.assertIn("long-context build", s["contexts"][3]["variant_label"])
        ablit = next(x for x in s["switches"] if x["name"] == "ablit")
        self.assertTrue(ablit["admin_only"] and ablit["needs_hf_token"] and ablit["warn"])
        self.assertFalse(ablit["available"], "no Hugging Face token yet")
        self.assertIn("token", ablit["why"])
        self.assertTrue(s["updatable"], "a git recipe can be updated in place")
        self.assertEqual(eng.models["inkling"]["inputs"], ["images"])

    def test_flash_next_settings_are_saved_for_the_next_start(self):
        from unittest import mock
        eng = self.flash_tf_engine()
        eng.save_state(hf_token="hf_" + "a" * 30)
        with mock.patch.object(eng, "status", return_value=self.not_serving()):
            self.assertIsNone(eng.begin_settings("tfflash", context=131072, switches={"ablit": True, "pdf": True}))
        for e in (eng, self.flash_tf_engine()):   # and a restarted Swapper keeps them
            m = e.models["tfflash"]
            self.assertEqual(m["context"], 131072)
            self.assertEqual((m["env"]["CONTEXT"], m["env"]["PARALLEL"], m["env"]["TENSORFOLD_MEMORY_RESERVE_GIB"],
                              m["env"]["MEM_FLOOR_GIB"]), ("131072", "2", "28", "9"))
            self.assertEqual((m["env"]["ABLIT"], m["env"]["PDF"], m["env"]["VIDEO"]), ("1", "1", "0"))
            self.assertEqual(m["inputs"], ["images", "PDFs"])
            self.assertEqual(m["openclaw_context"], 131072, "OpenClaw is told the window it really gets")
            self.assertEqual(m["openclaw_model_name"], "Qwen3.8 Flash Next (TensorFold, NVIDIA FP4, MTP, 128K ctx) · abliterated")
            self.assertEqual(m["min_free_gib"], 105)
            self.assertNotIn("decode_concurrent", m["perf"], "two chats at once: no 'across 5' figure")
            self.assertTrue(e.needs_hf_token(m))
        self.assertEqual(json.loads(eng.config_path.read_text())["models"], {}, "the site config isn't touched")
        self.assertRegex("\n".join(eng.activity_tail()), r"256K → 128K, abliterated on, PDF input on")
        # nothing else moved: the vLLM card keeps its own window
        self.assertEqual(eng.models["flash"]["context"], 524288)

    def test_flash_next_switches_are_checked(self):
        from unittest import mock
        eng = self.flash_tf_engine(recipe_files=())
        with mock.patch.object(eng, "status", return_value=self.not_serving()):
            with self.assertRaisesRegex(ValueError, "newer .* recipe"):
                eng.begin_settings("tfflash", switches={"ablit": True})
            eng2 = self.flash_tf_engine()
        with mock.patch.object(eng2, "status", return_value=self.not_serving()):
            with self.assertRaisesRegex(ValueError, "token"):
                eng2.begin_settings("tfflash", switches={"ablit": True})
            with self.assertRaisesRegex(ValueError, "no setting called"):
                eng2.begin_settings("tfflash", switches={"turbo": True})
            with self.assertRaisesRegex(ValueError, "true or false"):
                eng2.begin_settings("tfflash", switches={"pdf": "yes"})
            with self.assertRaisesRegex(ValueError, "256K or 128K or 512K or 1M"):
                eng2.begin_settings("tfflash", context=393216)
            with self.assertRaisesRegex(ValueError, "Nothing to change"):
                eng2.begin_settings("tfflash")
            with self.assertRaisesRegex(ValueError, "no settings"):
                eng2.begin_settings("tf27b", switches={"ablit": True})
            # turning a switch off is never blocked, and a switch that stays as it is changes nothing
            self.assertIsNone(eng2.begin_settings("tfflash", switches={"thinking": False}))
            self.assertEqual(eng2.models["tfflash"]["env"]["THINKING"], "0")
        self.assertIsNone(eng2.job)

    def test_the_token_reaches_the_recipe_only_when_a_switch_needs_it(self):
        from unittest import mock
        import installer as installer_mod
        eng = self.flash_tf_engine()
        tok = "hf_" + "b" * 30
        eng.save_state(hf_token=tok)
        ins = installer_mod.Installer(eng)
        seen = []
        with mock.patch.object(eng, "run_cmd", side_effect=lambda who, cmd, env=None: (seen.append(env) or (cmd, {}))), \
                mock.patch.object(ins, "_stream", return_value=0):
            step = next(s for s in eng.models["tfflash"]["install"]["steps"] if s["do"] == "run")
            self.assertTrue(step.get("model_env"))
            ins._step_run(Job("x", None, ["run"]), eng.models["tfflash"], step)
            self.assertNotIn("HF_TOKEN", seen[-1])
            self.assertEqual(seen[-1]["CONTEXT"], "262144", "prepare.sh sees the card's settings")
            with mock.patch.object(eng, "status", return_value=self.not_serving()):
                eng.begin_settings("tfflash", switches={"ablit": True})
            ins._step_run(Job("x", None, ["run"]), eng.models["tfflash"], step)
            self.assertEqual((seen[-1]["HF_TOKEN"], seen[-1]["ABLIT"]), (tok, "1"))

    def test_changing_a_serving_model_restarts_it_and_rolls_back(self):
        from unittest import mock
        eng = self.flash_tf_engine()
        calls = []
        serving = {"active": "tfflash", "loading": None, "models": {"tfflash": {"served_context": None}}}
        with mock.patch.object(eng, "status", return_value=serving), \
                mock.patch.object(eng, "stop_model", side_effect=lambda k, j: calls.append(("stop", k))), \
                mock.patch.object(eng, "wait_memory"), \
                mock.patch.object(eng, "start_model",
                                  side_effect=lambda k, j: calls.append(("start", eng.models[k]["env"]["PDF"]))), \
                mock.patch.object(eng, "verify", side_effect=SwapFailed("no answer")), \
                mock.patch.object(eng, "model_running", return_value=True), \
                mock.patch.object(eng, "running_containers", return_value=set()), \
                mock.patch.object(eng, "active_units", return_value=set()), \
                mock.patch.object(eng, "pictures_installed", return_value=False):
            job = eng.begin_settings("tfflash", switches={"pdf": True})
            self.assertEqual((job.kind, job.change), ("settings", "PDF input on"))
            for _ in range(250):
                if job.finished:      # the rollback runs after the job is marked failed
                    break
                time.sleep(0.02)
        self.assertEqual(job.state, "failed")
        self.assertEqual(calls, [("stop", "tfflash"), ("start", "1"), ("stop", "tfflash"), ("start", "0")],
                         "started with PDF on, then brought back as it was")
        self.assertEqual(eng.models["tfflash"]["env"]["PDF"], "0")
        self.assertIn("previous settings", job.note)

    def install_long_build(self, eng):
        home = Path(eng.home)
        (home / "Qwen3.8-Flash-Next-TensorFold-LongContext").mkdir(parents=True, exist_ok=True)
        (home / "Qwen3.8-Flash-Next-TensorFold-LongContext" / "start.sh").write_text("")
        (home / ".local" / "state" / "qwen38-flash-next-tf-long").mkdir(parents=True, exist_ok=True)
        (home / ".local" / "state" / "qwen38-flash-next-tf-long" / "prepared").write_text("")
        eng.forget_install_cache()

    def test_1m_runs_the_long_context_build_once_it_is_installed(self):
        from unittest import mock
        eng = self.flash_tf_engine()
        (Path(eng.home) / ".local" / "state" / "qwen38-flash-next-tf").mkdir(parents=True)
        (Path(eng.home) / ".local" / "state" / "qwen38-flash-next-tf" / "prepared").write_text("")
        (Path(eng.home) / "Qwen3.8-Flash-Next-Single-DGX-Spark-TensorFold" / "start.sh").write_text("")
        with mock.patch.object(eng, "status", return_value=self.not_serving()):
            with self.assertRaisesRegex(ValueError, "isn't installed yet"):
                eng.begin_settings("tfflash", context=1048576)
            self.install_long_build(eng)
            self.assertTrue(eng.variant_installed("tfflash", "long"))
            self.assertIsNone(eng.begin_settings("tfflash", context=1048576))
        m = eng.models["tfflash"]
        home = eng.home
        self.assertEqual((m["context"], m["variant"]), (1048576, "long"))
        self.assertEqual(m["dir"], f"{home}/Qwen3.8-Flash-Next-TensorFold-LongContext")
        self.assertEqual(m["container"], "qwen38-flash-next-tf-long")
        self.assertEqual(m["served_id"], "Qwen3.8-Flash-Next", "apps keep the same model ID")
        for k, v in {"CONTEXT": "1048576", "TF_FLASHNEXT_YARN": "4", "CONTAINER_NAME": "qwen38-flash-next-tf-long",
                     "STATE_DIR": f"{home}/.local/state/qwen38-flash-next-tf-long", "PARALLEL": "2",
                     "TENSORFOLD_API_KEY": "vllm-local", "HOST": "127.0.0.1"}.items():
            self.assertEqual(m["env"][k], v, k)
        self.assertEqual(m["inputs"], ["images", "video"])
        self.assertIn("db281878", m["engine"])
        self.assertTrue(m["openclaw_model_name"].endswith("1M ctx)"), m["openclaw_model_name"])
        self.assertEqual(eng.install_state("tfflash", fresh=True)["installed"], True)
        git = next(s for s in m["install"]["steps"] if s["do"] == "git")
        self.assertEqual((git["branch"], git["ref"]), ("zig-int4-ar", "5b2422fbe0c456e2b6c3acd077fbee13c949eefd"))
        s = eng.model_summary("tfflash", m, False, False, None, {})
        self.assertTrue(all(c["installed"] for c in s["contexts"]), "both builds are installed")
        ablit = next(x for x in s["switches"] if x["name"] == "ablit")
        self.assertFalse(ablit["available"])
        self.assertIn("long-context build", ablit["why"])
        # and back: the v1.2.7 build, nothing of the long one left in its settings
        with mock.patch.object(eng, "status", return_value=self.not_serving()):
            self.assertIsNone(eng.begin_settings("tfflash", context=262144))
        m = eng.models["tfflash"]
        self.assertEqual((m["variant"], m["container"]), (None, "qwen38-flash-next-tf"))
        self.assertTrue(m["dir"].endswith("Qwen3.8-Flash-Next-Single-DGX-Spark-TensorFold"))
        for k in ("TF_FLASHNEXT_YARN", "CONTAINER_NAME", "STATE_DIR"):
            self.assertNotIn(k, m["env"])

    def test_a_switch_the_long_build_lacks_must_be_off_first(self):
        from unittest import mock
        eng = self.flash_tf_engine()
        eng.save_state(hf_token="hf_" + "c" * 30)
        self.install_long_build(eng)
        with mock.patch.object(eng, "status", return_value=self.not_serving()):
            eng.begin_settings("tfflash", switches={"ablit": True})
            with self.assertRaisesRegex(ValueError, "Turn it off first"):
                eng.begin_settings("tfflash", context=524288)
            self.assertIsNone(eng.begin_settings("tfflash", context=524288, switches={"ablit": False}))
        self.assertEqual(eng.models["tfflash"]["variant"], "long")

    def test_the_long_build_installs_on_its_own(self):
        from unittest import mock
        import installer as installer_mod
        eng = self.flash_tf_engine()
        ins = installer_mod.Installer(eng)
        self.assertIn("model:tfflash@long", ins.ACTIONS)
        cmds = []
        with mock.patch.object(eng, "run_cmd", side_effect=lambda who, cmd, env=None: (cmds.append((cmd, env)) or (cmd, {}))), \
                mock.patch.object(ins, "_stream", side_effect=lambda job, argv, **kw: (self.install_long_build(eng) or 0)
                                  if argv[:2] == ["bash", "scripts/prepare.sh"] else 0), \
                mock.patch.object(ins, "check", return_value={"present": True}), \
                mock.patch.object(eng, "ensure_docker_group"):
            job = Job("install:model:tfflash@long", None, ["requires", "fetch", "check"])
            ins._do_model(job, "tfflash@long")
        clone = next(c for c, _ in cmds if c[:2] == ["git", "clone"])
        self.assertEqual(clone[2:6], ["--depth", "50", "--branch", "zig-int4-ar"])
        self.assertTrue(clone[-1].endswith("Qwen3.8-Flash-Next-TensorFold-LongContext"))
        self.assertIn(["git", "-C", clone[-1], "checkout", "--detach", "5b2422fbe0c456e2b6c3acd077fbee13c949eefd"],
                      [c for c, _ in cmds])
        prep_env = next(e for c, e in cmds if c[:2] == ["bash", "scripts/prepare.sh"])
        self.assertEqual((prep_env["STATE_DIR"], prep_env["TF_FLASHNEXT_YARN"]),
                         (f"{eng.home}/.local/state/qwen38-flash-next-tf-long", "4"),
                         "prepare.sh writes its marker where the long build's start looks")
        self.assertEqual(eng.models["tfflash"]["variant"], None, "installing it doesn't change the window")

    def test_a_restart_across_builds_stops_the_old_container_first(self):
        from unittest import mock
        eng = self.flash_tf_engine()
        self.install_long_build(eng)
        calls = []
        serving = {"active": "tfflash", "loading": None, "models": {"tfflash": {"served_context": None}}}
        with mock.patch.object(eng, "status", return_value=serving), \
                mock.patch.object(eng, "stop_model", side_effect=lambda k, j: calls.append(("stop", eng.models[k]["container"]))), \
                mock.patch.object(eng, "wait_memory"), \
                mock.patch.object(eng, "start_model", side_effect=lambda k, j: calls.append(("start", eng.models[k]["container"]))), \
                mock.patch.object(eng, "verify"), mock.patch.object(eng, "served", return_value=None), \
                mock.patch.object(eng, "pictures_installed", return_value=False):
            job = eng.begin_settings("tfflash", context=1048576)
            for _ in range(250):
                if job.finished:
                    break
                time.sleep(0.02)
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual(calls, [("stop", "qwen38-flash-next-tf"), ("start", "qwen38-flash-next-tf-long")])

    # ── Qwen4: its quantizations, windows and drafts; the NVFP4 card on SGLang ──
    QWEN4_QUANTS = {"q4": "UD-Q4_K_XL", "q5": "UD-Q5_K_M", "q6": "UD-Q6_K", "q8": "UD-Q8_K_XL"}
    QWEN4_REV = "85a51187d937d87d799be9a10fa30732ee31432c"

    def test_each_qwen4_quantization_window_and_draft_setting_has_its_own_command_line(self):
        eng = self.make(platform="nvidia-gb10")
        m = eng.models["qwen4"]
        self.assertEqual((m["build"], m["context"], m["switches_on"]), ("q5", 262144, {"mtp": True}))
        base = CATALOG["models"]["qwen4"]
        snap = f"/root/.cache/huggingface/hub/models--unsloth--Qwen4-35B-A3B-GGUF/snapshots/{self.QWEN4_REV}"
        hashes = set()
        for name, quant in self.QWEN4_QUANTS.items():
            need = base["min_free_gib"] if name == "q5" else base["variants"][name]["fields"]["min_free_gib"]
            for c in base["contexts"]:
                for mtp in (True, False):
                    p = eng.preview("qwen4", c["tokens"], {"mtp": mtp}, build=name)
                    args = p["docker_run"]
                    self.assertNotIn("{{ARGS:", json.dumps(args))
                    self.assertEqual(p["build"], name)
                    self.assertEqual(args[args.index("--model") + 1],
                                     f"{snap}/{quant}/Qwen4-35B-A3B-{quant}-00001-of-00002.gguf")
                    step = next(s for s in p["install"]["steps"] if s["do"] == "hf_snapshot")
                    self.assertEqual(step["include"], [f"{quant}/*", "mmproj-BF16.gguf"], "it runs what it fetched")
                    self.assertEqual(args[args.index("--mmproj") + 1], f"{snap}/mmproj-BF16.gguf")
                    self.assertEqual((args.count("--ctx-size"), args[args.index("--ctx-size") + 1]),
                                     (1, str(c["tokens"])))
                    self.assertEqual("--spec-type" in args, mtp)
                    if mtp:
                        self.assertEqual(args[args.index("--spec-type") + 1], "draft-mtp")
                    self.assertIn(quant, p["engine"])
                    self.assertEqual(p["context"], c["tokens"])
                    self.assertTrue(p["openclaw_model_name"].startswith(f"Qwen4 35B-A3B {quant} ("))
                    self.assertTrue(p["openclaw_model_name"].endswith(f"{c['label']} ctx)"), p["openclaw_model_name"])
                    # the build's weights, plus the window's KV cache, must be free before it starts
                    self.assertEqual(p["min_free_gib"], need + c["add_free_gib"])
                    self.assertLessEqual(p["min_free_gib"], 110, "it must fit on a Spark")
                    hashes.add(Engine.args_hash(p))
        self.assertEqual(len(hashes), 4 * 4 * 2, "each choice recreates the container with its own command line")

    def test_a_qwen4_quantization_is_installed_before_the_card_switches_to_it(self):
        from unittest import mock
        eng = self.make(platform="nvidia-gb10")
        with mock.patch.object(eng, "status", return_value=self.not_serving()):
            with self.assertRaisesRegex(ValueError, "comes as UD-Q4_K_XL, UD-Q5_K_M, UD-Q6_K or UD-Q8_K_XL only"):
                eng.begin_settings("qwen4", build="q3")
            with self.assertRaisesRegex(ValueError, "one build only"):
                eng.begin_settings("tfflash", build="q5")
            # nothing installed yet: any can be chosen, and Install then fetches that one
            self.assertIsNone(eng.begin_settings("qwen4", build="q6"))
        for e in (eng, self.make(platform="nvidia-gb10")):   # and a restarted Swapper keeps it
            m = e.models["qwen4"]
            self.assertEqual(m["build"], "q6")
            self.assertEqual(next(s for s in m["install"]["steps"] if s["do"] == "hf_snapshot")["include"][0],
                             "UD-Q6_K/*")
        self.assertRegex("\n".join(eng.activity_tail()), r"UD-Q5_K_M → UD-Q6_K")
        self.assertEqual(eng.models["qwen4nvfp4"].get("build"), None, "the other cards have no build to choose")
        # once one is installed, another must be installed first (from Options…): the card never stops working
        with mock.patch.object(eng, "status", return_value=self.not_serving()), \
                mock.patch.object(eng, "install_state", return_value={"installed": True, "detail": ""}), \
                mock.patch.object(eng, "variant_installed", side_effect=lambda k, v: v != "q8"):
            with self.assertRaisesRegex(ValueError, "UD-Q8_K_XL isn't installed yet"):
                eng.begin_settings("qwen4", build="q8")
            self.assertEqual(eng.models["qwen4"]["build"], "q6")
            self.assertIsNone(eng.begin_settings("qwen4", build="q4", context=131072, switches={"mtp": False}))
            m = eng.models["qwen4"]
            self.assertEqual((m["build"], m["context"], m["switches_on"]), ("q4", 131072, {"mtp": False}))
            s = eng.model_summary("qwen4", m, False, False, None, {})
        self.assertEqual(s["builds_label"], "Quantization")
        self.assertEqual([(b["name"], b["label"]) for b in s["builds"]],
                         [("q4", "UD-Q4_K_XL"), ("q5", "UD-Q5_K_M"), ("q6", "UD-Q6_K"), ("q8", "UD-Q8_K_XL")],
                         "smallest first, whichever is the default")
        self.assertEqual([b["chosen"] for b in s["builds"]], [True, False, False, False])
        self.assertEqual([b["installed"] for b in s["builds"]], [True, True, True, False])
        self.assertEqual(s["build"], "q4")
        self.assertTrue(all(b["install"]["size_gb"] and b["detail"] for b in s["builds"]))
        self.assertIsNone(eng.model_summary("tfflash", eng.models["tfflash"], False, False, None, {})["builds"])

    def test_changing_the_quantization_of_the_serving_qwen4_restarts_it_and_rolls_back(self):
        from unittest import mock
        eng = self.make(platform="nvidia-gb10")
        calls = []

        def quant(k):
            args = eng.models[k]["docker_run"]
            return args[args.index("--model") + 1].split("/")[-2]

        serving = {"active": "qwen4", "loading": None, "models": {"qwen4": {"served_context": 262144}}}
        with mock.patch.object(eng, "status", return_value=serving), \
                mock.patch.object(eng, "install_state", return_value={"installed": True, "detail": ""}), \
                mock.patch.object(eng, "variant_installed", return_value=True), \
                mock.patch.object(eng, "stop_model", side_effect=lambda k, j: calls.append(("stop", quant(k)))), \
                mock.patch.object(eng, "wait_memory"), \
                mock.patch.object(eng, "start_model", side_effect=lambda k, j: calls.append(("start", quant(k)))), \
                mock.patch.object(eng, "verify", side_effect=SwapFailed("no answer")), \
                mock.patch.object(eng, "model_running", return_value=True), \
                mock.patch.object(eng, "running_containers", return_value=set()), \
                mock.patch.object(eng, "active_units", return_value=set()), \
                mock.patch.object(eng, "pictures_installed", return_value=False):
            job = eng.begin_settings("qwen4", build="q8")
            self.assertEqual((job.kind, job.change), ("settings", "UD-Q5_K_M → UD-Q8_K_XL"))
            for _ in range(250):
                if job.finished:      # the rollback runs after the job is marked failed
                    break
                time.sleep(0.02)
        self.assertEqual(job.state, "failed")
        self.assertEqual(calls, [("stop", "UD-Q5_K_M"), ("start", "UD-Q8_K_XL"), ("stop", "UD-Q8_K_XL"),
                                 ("start", "UD-Q5_K_M")], "started as UD-Q8_K_XL, then brought back as it was")
        self.assertEqual(eng.models["qwen4"]["build"], "q5")
        self.assertIn("previous settings", job.note)

    def test_the_nvfp4_qwen4_card_runs_sglang_with_dflash2_or_mtp_drafts(self):
        eng = self.make(platform="nvidia-gb10")
        m = eng.models["qwen4nvfp4"]
        nvfp4 = ("RadixArk/Qwen4-35B-A3B-NVFP4", "7d83fac3c8f038eebf69d6373e332853fb5001a7")
        drafter = ("RadixArk/Qwen4-35B-A3B-Dflash2", "cb9d9b21871526620506c9a6fb4d3f5ffff1bdc7")

        def snap(repo, rev):
            return f"/root/.cache/huggingface/hub/models--{repo.replace('/', '--')}/snapshots/{rev}"

        for repo, rev in (nvfp4, drafter):
            self.assertIn({"do": "hf_snapshot", "repo": repo, "revision": rev}, m["install"]["steps"])
            self.assertIn({"hf_snapshot": repo, "revision": rev}, m["install"]["ready"])
        self.assertEqual(Engine.model_hf_repos(m), [nvfp4[0], drafter[0]])
        image = CATALOG["builds"]["sglang-qwen4-pr55182"]["image"]
        self.assertIn({"docker_image_or_container": image, "container": m["container"]}, m["install"]["ready"])
        self.assertEqual((m["context"], m["switches_on"], m["family"]), (262144, {"dflash2": True}, "qwen4-35b-a3b"))
        args = m["docker_run"]
        self.assertNotIn("{{ARGS:", json.dumps(args))
        self.assertIn(image, args)
        self.assertEqual(args[args.index("--model-path") + 1], snap(*nvfp4))
        self.assertEqual(args[args.index("--speculative-algorithm") + 1], "DFLASH")
        self.assertEqual(args[args.index("--speculative-draft-model-path") + 1], snap(*drafter))
        self.assertEqual(args[args.index("--context-length") + 1], "262144")
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1", "the model server stays off the network")
        self.assertEqual(args[args.index("--api-key") + 1], "vllm-local")
        self.assertEqual(args[args.index("--served-model-name") + 1], m["served_id"])
        self.assertIn("HF_HUB_OFFLINE=1", args, "it serves the commits the install fetched")
        self.assertIn("/home/pat/.cache/huggingface:/root/.cache/huggingface", args)
        self.assertIn("/home/pat/.cache/sglang-qwen4:/root/.cache/sglang-swapper", args)
        self.assertIn("SGLANG_CACHE_DIR=/root/.cache/sglang-swapper", args, "its compiled kernels are kept")
        # SGLang claims mem-fraction-static × total memory at start, so the free-memory check must cover it
        self.assertGreaterEqual(m["min_free_gib"], float(args[args.index("--mem-fraction-static") + 1]) * 121)
        self.assertTrue(m["openclaw_model_name"].endswith("256K ctx) · DFlash2"), m["openclaw_model_name"])
        self.assertEqual(m["openclaw_context"], 262144)
        mtp = eng.preview("qwen4nvfp4", 524288, {"dflash2": False})
        a = mtp["docker_run"]
        self.assertEqual(a[a.index("--speculative-algorithm") + 1], "NEXTN", "Qwen4's own MTP head drafts instead")
        self.assertNotIn("--speculative-draft-model-path", a)
        self.assertEqual((a.count("--context-length"), a[a.index("--context-length") + 1]), (1, "524288"))
        self.assertTrue(mtp["openclaw_model_name"].endswith("512K ctx)"), mtp["openclaw_model_name"])
        self.assertNotEqual(Engine.args_hash(m), Engine.args_hash(mtp))
        self.assertEqual([c["tokens"] for c in Engine.contexts_of(m)], [131072, 262144, 524288])
        # SGLang's 104 tok/s goes with prompts the drafter predicts well; the card leads with an ordinary prompt's
        self.assertLess(m["perf"]["decode"], 60)
        self.assertTrue(m["experimental"] and m["perf"]["estimate"])
        import storage
        fp = storage.Storage(eng).footprint(m)
        self.assertEqual((fp["hf"], fp["images"]), ([nvfp4[0], drafter[0]], [image]), "Delete removes what it fetched")
        self.assertIn(f"{eng.home}/.cache/sglang-qwen4", fp["dirs"])

    def test_the_vllm_qwen4_card_runs_the_nvfp4_checkpoint_with_mtp_drafts(self):
        eng = self.make(platform="nvidia-gb10")
        m, sg = eng.models["qwen4vllm"], eng.models["qwen4nvfp4"]
        repo, rev = "RadixArk/Qwen4-35B-A3B-NVFP4", "7d83fac3c8f038eebf69d6373e332853fb5001a7"
        self.assertIn({"do": "hf_snapshot", "repo": repo, "revision": rev}, m["install"]["steps"])
        self.assertIn({"hf_snapshot": repo, "revision": rev}, m["install"]["ready"])
        self.assertEqual(Engine.model_hf_repos(m), [repo])
        self.assertIn(repo, Engine.model_hf_repos(sg), "the same download as the SGLang card")
        image = CATALOG["builds"]["vllm-qwen4"]["image"]
        self.assertIn({"docker_image_or_container": image, "container": m["container"]}, m["install"]["ready"])
        self.assertEqual((m["context"], m["switches_on"], m["family"]), (262144, {"mtp": True}, "qwen4-35b-a3b"))
        args = m["docker_run"]
        self.assertNotIn("{{ARGS:", json.dumps(args))
        self.assertEqual(args[args.index(image) + 1],
                         f"/root/.cache/huggingface/hub/models--RadixArk--Qwen4-35B-A3B-NVFP4/snapshots/{rev}")
        self.assertIn("HF_HUB_OFFLINE=1", args, "it serves the commit the install fetched")
        self.assertIn("VLLM_USE_RUST_FRONTEND=1", args)
        # read-write: --trust-remote-code copies the checkpoint's tokenizer code into the cache's modules folder
        self.assertIn("/home/pat/.cache/huggingface:/root/.cache/huggingface", args)
        self.assertIn("/home/pat/.cache/vllm-qwen4/flashinfer:/root/.cache/flashinfer", args, "compiled kernels are kept")
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1", "the model server stays off the network")
        self.assertEqual(args[args.index("--api-key") + 1], "vllm-local")
        self.assertEqual(args[args.index("--served-model-name") + 1], m["served_id"])
        self.assertEqual(args[args.index("--max-model-len") + 1], "262144")
        self.assertEqual(args[args.index("--kv-cache-dtype") + 1], "fp8", "the FP4 cache needs sources the image lacks")
        self.assertEqual(json.loads(args[args.index("--engram-config") + 1]), {"disk_offload": True},
                         "the n-gram table is read from the disk, which leaves room for the KV cache")
        self.assertEqual(json.loads(args[args.index("--speculative-config") + 1]),
                         {"method": "mtp", "num_speculative_tokens": 1, "index_share_for_mtp_iteration": True})
        # vLLM claims gpu-memory-utilization x total memory at start, so the free-memory check must cover it
        self.assertGreaterEqual(m["min_free_gib"], float(args[args.index("--gpu-memory-utilization") + 1]) * 121)
        self.assertTrue(m["openclaw_model_name"].endswith("256K ctx) · MTP"), m["openclaw_model_name"])
        self.assertEqual(m["openclaw_context"], 262144)
        plain = eng.preview("qwen4vllm", 524288, {"mtp": False})
        a = plain["docker_run"]
        self.assertNotIn("--speculative-config", a, "plain decoding")
        self.assertEqual((a.count("--max-model-len"), a[a.index("--max-model-len") + 1]), (1, "524288"))
        self.assertTrue(plain["openclaw_model_name"].endswith("512K ctx)"), plain["openclaw_model_name"])
        self.assertNotEqual(Engine.args_hash(m), Engine.args_hash(plain))
        self.assertEqual([c["tokens"] for c in Engine.contexts_of(m)], [131072, 262144, 524288])
        self.assertFalse({m["served_id"], m["container"], m["openclaw_provider"]}
                         & {sg["served_id"], sg["container"], sg["openclaw_provider"]})
        self.assertTrue(m["experimental"] and m["perf"]["estimate"])
        self.assertLess(m["perf"]["decode"], sg["perf"]["decode"], "about 2% behind SGLang + DFlash2 for one chat")
        self.assertGreater(m["perf"]["decode_concurrent"], sg["perf"]["decode_concurrent"], "and ahead across four")
        import storage
        fp = storage.Storage(eng).footprint(m)
        self.assertEqual((fp["hf"], fp["images"]), ([repo], [image]), "Delete removes what it fetched")
        self.assertIn(f"{eng.home}/.cache/vllm-qwen4", fp["dirs"])

    def test_a_download_whose_pin_moved_is_linked_into_the_new_commit_at_start(self):
        from unittest import mock
        eng = self.make(platform="nvidia-gb10", openclaw=dict(site()["openclaw"], home=str(self.tmp / "home")))
        root = eng.hf_hub() / "models--unsloth--Qwen4-35B-A3B-GGUF"
        old = "a1d33fca9a3f7cab8a959f600ff3afb9a02d3aa3"
        files = {"UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00001-of-00002.gguf": b"model" * 100,
                 "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00002-of-00002.gguf": b"engram" * 50,
                 "mmproj-BF16.gguf": b"projector"}
        (root / "blobs").mkdir(parents=True)
        (root / "refs").mkdir()
        (root / "refs" / "main").write_text(old)
        for rel, data in files.items():
            blob = root / "blobs" / hashlib.sha256(data).hexdigest()
            blob.write_bytes(data)
            link = root / "snapshots" / old / rel
            link.parent.mkdir(parents=True, exist_ok=True)
            try:
                link.symlink_to(os.path.relpath(blob, link.parent))
            except OSError as e:
                self.skipTest(f"no symlinks here: {e}")
        (root / f"swapper-manifest.{old}.json").write_text(json.dumps(
            {"repo": "unsloth/Qwen4-35B-A3B-GGUF", "commit": old, "files": {p: len(d) for p, d in files.items()}}))
        with mock.patch.object(eng, "image_exists", return_value=True):
            self.assertFalse(eng.install_state("qwen4", fresh=True)["installed"], "the new pin isn't there yet")
            self.assertEqual(eng.carry_pins(), [f"unsloth/Qwen4-35B-A3B-GGUF@{self.QWEN4_REV}"])
            self.assertTrue(eng.install_state("qwen4", fresh=True)["installed"], "installed again, nothing fetched")
            self.assertEqual(eng.carry_pins(), [], "once is enough")
        new = root / "snapshots" / self.QWEN4_REV
        for rel, data in files.items():
            self.assertTrue((new / rel).is_symlink(), rel)
            self.assertEqual((new / rel).read_bytes(), data, rel)
        self.assertEqual((root / "refs" / "main").read_text(), self.QWEN4_REV)
        self.assertTrue((root / "snapshots" / old).is_dir(), "a container still running the old commit keeps it")
        self.assertRegex("\n".join(eng.activity_tail()), r"moved from commit a1d33fca to 85a51187")

    def test_a_cancelled_switch_goes_back_to_the_model_that_was_serving(self):
        from unittest import mock
        eng = self.make(platform="nvidia-gb10")
        calls, started = [], threading.Event()

        def wait_memory(key, job):
            started.set()
            for _ in range(200):          # the switch waits for memory until it's told to stop
                eng.check_cancel(job)
                time.sleep(0.01)
        with mock.patch.object(eng, "preflight"), \
                mock.patch.object(eng, "install_state", return_value={"installed": True, "detail": ""}), \
                mock.patch.object(eng, "status", return_value={"active": "tf27b", "loading": None, "models": {}}), \
                mock.patch.object(eng, "model_running", side_effect=lambda k, c, u: k == "tf27b" and not calls), \
                mock.patch.object(eng, "running_containers", return_value=set()), \
                mock.patch.object(eng, "active_units", return_value=set()), \
                mock.patch.object(eng, "stop_model", side_effect=lambda k, j: calls.append(("stop", k))), \
                mock.patch.object(eng, "wait_memory", side_effect=wait_memory), \
                mock.patch.object(eng, "start_model", side_effect=lambda k, j: calls.append(("start", k))), \
                mock.patch.object(eng, "openclaw_in_use", return_value=False):
            job = eng.begin_swap("tfflash")
            job.source = "tf27b"
            self.assertTrue(started.wait(5))
            eng.cancel_job("pat on the page")
            self.assertTrue(job.to_dict()["cancel_requested"])
            for _ in range(250):
                if job.finished:
                    break
                time.sleep(0.02)
        self.assertEqual(job.state, "failed")
        self.assertIn("Cancelled by pat on the page", job.error)
        self.assertIn(("start", "tf27b"), calls, "the model that was serving is brought back")
        self.assertNotIn(("start", "tfflash"), calls)
        with self.assertRaisesRegex(ValueError, "Nothing is switching"):
            eng.cancel_job("pat")

    def test_measure_again_records_the_speed(self):
        from unittest import mock
        eng = self.make(platform="nvidia-gb10")
        with mock.patch.object(eng, "status", return_value={"active": None, "loading": None, "models": {}}):
            with self.assertRaisesRegex(ValueError, "No model is serving"):
                eng.begin_measure()
        done = threading.Event()
        with mock.patch.object(eng, "status", return_value={"active": "tf27b", "loading": None, "models": {}}), \
                mock.patch.object(eng, "measure", side_effect=lambda k, job=None, usage=True:
                                  done.wait(5) and {"decode": 61.2, "ttft": 0.3, "tokens": 256}):
            self.assertEqual(eng.begin_measure(by="pat"), "tf27b")
            self.assertEqual(eng.measuring, "tf27b")
            with self.assertRaisesRegex(RuntimeError, "Already measuring"):
                eng.begin_measure()
            done.set()
            for _ in range(250):
                if not eng.measuring:
                    break
                time.sleep(0.02)
        self.assertEqual(eng.load_state()["measured"]["tf27b"]["decode"], 61.2)
        self.assertRegex("\n".join(eng.activity_tail()), r"measured again \(pat\): 61.2 tok/s")

    def test_pictures_fit_beside_flash_next_tensorfold_at_128k_only(self):
        from unittest import mock
        eng, flag = self.pictures_engine()
        with mock.patch.object(eng, "_user_systemctl", return_value=(0, "inactive")), \
                mock.patch.object(eng, "box_owner", return_value=None):
            with mock.patch.object(eng, "status", return_value=self.serving("tfflash", None)):
                st = eng.pictures_status()
                self.assertIn("switch to 128K", next(c["text"] for c in st["checks"] if c["key"] == "context"))
                with self.assertRaisesRegex(RuntimeError, "Switch it to 128K"):
                    eng.set_pictures(True)
            with mock.patch.object(eng, "status", return_value=self.serving("tfflash", 131072, available=30.0)):
                self.assertTrue(eng.pictures_status()["room"])

    def test_connect_info_lists_what_the_guides_need(self):
        from unittest import mock
        eng = self.make(platform="nvidia-gb10")
        st = {"active": "tfflash", "loading": None, "models": {
            k: {**eng.model_summary(k, m, k == "tfflash", k == "tfflash", None, {}), "installed": k in ("tfflash", "tf27b")}
            for k, m in eng.models.items()}}
        with mock.patch.object(eng, "status", return_value=st):
            info = eng.connect_info(self.tmp / "none.crt", 8999)
        self.assertEqual(info["inputs"], ["images"])
        self.assertEqual(info["anthropic_models"], ["Qwen3.8 Flash Next"], "installed models first")
        self.assertEqual(info["vision_models"], ["Qwen3.8 27B", "Qwen3.8 Flash Next"])


# ─────────────────────────────── fetch ───────────────────────────────

class RangeHandler(http.server.BaseHTTPRequestHandler):
    payload = b""
    fail_once = False

    def log_message(self, *a):
        pass

    def do_GET(self):
        data = self.payload
        start = 0
        rng = self.headers.get("Range")
        if rng:
            start = int(rng.split("=")[1].split("-")[0])
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(len(data) - start))
        self.end_headers()
        self.wfile.write(data[start:])


class FetchTests(TempDir):
    def serve(self, payload: bytes) -> str:
        RangeHandler.payload = payload
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/file"

    def test_resume_and_verify(self):
        payload = os.urandom(3 * 1024 * 1024 + 17)
        url = self.serve(payload)
        dest = self.tmp / "out" / "model.gguf"
        dest.parent.mkdir()
        dest.with_name("model.gguf.part").write_bytes(payload[:1000000])
        said = []
        fetch.download(url, dest, size=len(payload), sha256=hashlib.sha256(payload).hexdigest(), say=said.append)
        self.assertEqual(dest.read_bytes(), payload)
        self.assertFalse(dest.with_name("model.gguf.part").exists())
        self.assertTrue(any("resuming" in s for s in said))

    def test_oversized_partial_file_starts_over(self):
        payload = os.urandom(200000)
        url = self.serve(payload)
        dest = self.tmp / "m.gguf"
        dest.with_name("m.gguf.part").write_bytes(os.urandom(300000))
        fetch.download(url, dest, size=len(payload), sha256=hashlib.sha256(payload).hexdigest(), say=lambda s: None)
        self.assertEqual(dest.read_bytes(), payload)

    def test_bad_checksum_is_refused(self):
        url = self.serve(b"hello world")
        dest = self.tmp / "x.bin"
        with self.assertRaises(fetch.FetchError):
            fetch.download(url, dest, size=11, sha256="0" * 64, say=lambda s: None)
        self.assertFalse(dest.exists())
        self.assertFalse(dest.with_name("x.bin.part").exists())

    def test_safe_extract_refuses_escapes(self):
        archive = self.tmp / "evil.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            info = tarfile.TarInfo("../escaped.txt")
            data = b"nope"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        with self.assertRaises(Exception):
            fetch.safe_extract(archive, self.tmp / "dest")
        self.assertFalse((self.tmp / "escaped.txt").exists())


class SetupFrontTests(TempDir):
    def test_setup_front_from_the_shell(self):
        """`app.py --setup-front` (spark-swapper-front) runs the HTTPS-front setup without the web page."""
        conf = self.tmp / "conf"
        conf.mkdir()
        (conf / "models.json").write_text(json.dumps(site()))
        env = {**os.environ, "SWAPPER_CONF": str(conf), "SWAPPER_STATE": str(self.tmp / "state"),
               "SWAPPER_PLATFORM": "nvidia-gb10"}
        p = subprocess.run([sys.executable, str(ROOT / "swapper" / "app.py"), "--setup-front"], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertTrue((conf / "tls.crt").exists(), "makes the certificate when there is none")
        if os.geteuid() != 0:
            self.assertEqual(p.returncode, 1)
            self.assertIn("needs root", p.stderr)


    def test_install_upgrades_fronts_the_windows_app_wrote(self):
        """install.sh replaces an HTTPS front written by Vision for Windows's own Spark guide (it doesn't
        check the API key), under the app's current name and its legacy one, but never Spark Swapper's own."""
        import re
        from engine import FRONT_MARK
        script = (ROOT / "deploy" / "install.sh").read_text()
        m = re.search(r'grep -qE "([^"]+)" "\$FRONT_CONF"', script)
        self.assertIsNotNone(m, "install.sh still looks for fronts the Windows app wrote")
        pattern = m.group(1)
        fronts = {
            "# Written by Vision for Windows: an HTTPS front on :11443 for the Spark's model API.": True,
            # Legacy: the Windows app was called DSH before it was renamed Vision, and boxes keep
            # fronts that carry the old marker.
            "# Written by DSH for Windows: an HTTPS front on :11443 for the Spark's model API.": True,
            "# Written by DSH for Windows. HTTPS front for the Spark's model API and the OpenClaw gateway.": True,
            FRONT_MARK: False,
        }
        for i, (first_line, upgrade) in enumerate(fronts.items()):
            conf = self.tmp / f"front-{i}.conf"
            conf.write_text(f"{first_line}\nserver {{\n  listen 11443 ssl;\n}}\n")
            found = subprocess.run(["grep", "-qE", pattern, str(conf)]).returncode == 0
            self.assertEqual(found, upgrade, first_line)


# ─────────────────────────────── HTTP API (demo) ───────────────────────────────

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="swapper-api-"))
        cls.port = free_port()
        env = {**os.environ, "SWAPPER_DEMO": "1", "SWAPPER_DEMO_HTTP": "1", "SWAPPER_BIND": "127.0.0.1",
               "SWAPPER_PORT": str(cls.port), "SWAPPER_CONF": str(cls.tmp / "conf"),
               "SWAPPER_STATE": str(cls.tmp / "state")}
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "swapper" / "app.py")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = f"http://127.0.0.1:{cls.port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + "/api/session", timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def call(self, path, body=None, headers=None, cookie=None):
        h = {"X-Swapper": "1", "Content-Type": "application/json", **(headers or {})}
        if cookie:
            h["Cookie"] = cookie
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None,
                                     headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}"), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}"), e.headers

    def login(self) -> str:
        code, body, headers = self.call("/api/login", {"username": "admin", "password": "admin"})
        self.assertEqual(code, 200)
        return headers["Set-Cookie"].split(";", 1)[0]

    def test_session_reports_version_and_platform(self):
        code, s, _ = self.call("/api/session")
        self.assertEqual(code, 200)
        self.assertEqual(s["version"], (ROOT / "swapper" / "VERSION").read_text().strip())
        self.assertEqual(s["platform"], "nvidia-gb10")

    def test_tokens_end_to_end(self):
        cookie = self.login()
        code, made, _ = self.call("/api/tokens/create", {"label": "test"}, cookie=cookie)
        self.assertEqual(code, 201)
        bearer = {"Authorization": f"Bearer {made['token']}"}
        decoded = tokens.decode_code(made["code"])
        self.assertEqual(decoded["token"], made["token"])
        self.assertRegex(decoded["fingerprint"], r"^([0-9A-F]{2}:){31}[0-9A-F]{2}$")

        code, st, _ = self.call("/api/status", headers=bearer)
        self.assertEqual(code, 200)
        self.assertIn("models", st)
        self.assertTrue(all("installed" in m and "perf" in m for m in st["models"].values()))
        self.assertEqual(self.call("/api/users", headers=bearer)[0], 403)
        self.assertEqual(self.call("/api/tokens/create", {"label": "x"}, headers=bearer)[0], 403)
        self.assertEqual(self.call("/api/updates", headers=bearer)[0], 403)
        self.assertEqual(self.call("/api/connect", headers=bearer)[0], 200)
        code, sess, _ = self.call("/api/session", headers=bearer)
        self.assertEqual((sess["user"], sess["via"]), ("admin", "token"))

        not_installed = next(k for k, m in st["models"].items() if not m["installed"])
        code, body, _ = self.call("/api/swap", {"target": not_installed}, headers=bearer)
        self.assertEqual(code, 400)
        self.assertTrue(body.get("not_installed"))

        self.assertEqual(self.call("/api/tokens/revoke", {"id": made["id"]}, cookie=cookie)[0], 200)
        code, body, _ = self.call("/api/status", headers=bearer)
        self.assertEqual(code, 401)
        self.assertIn("connection", body["error"])

    def test_new_connections_are_named_for_vision_by_default(self):
        cookie = self.login()
        code, made, _ = self.call("/api/tokens/create", {}, cookie=cookie)
        self.assertEqual(code, 201)
        self.assertEqual(made["label"], "Vision")
        self.assertEqual(self.call("/api/tokens/revoke", {"id": made["id"]}, cookie=cookie)[0], 200)

    def test_connect_section_answers_to_its_old_name_and_nothing_else_does(self):
        # Apps installed before the rename (DSH for Mac and Windows) tell their users to choose
        # "Connect DSH", and their text can't change. The Connect Vision section says it's the
        # one they mean; nowhere else on the page may still use the old name.
        with urllib.request.urlopen(self.base + "/", timeout=10) as r:
            page = r.read().decode()
        section = re.search(r'<section class="panel" id="vision">(.*?)</section>', page, re.S)
        self.assertIsNotNone(section, "the Connect section is #vision")
        self.assertIn("<h2>Connect Vision (Mac or Windows)</h2>", section.group(1))
        hint = re.search(r'<p [^>]*id="vision-formerly"[^>]*>(.*?)</p>', section.group(1), re.S)
        self.assertIsNotNone(hint, "the section carries the legacy-name hint")
        self.assertIn("Connect DSH", re.sub(r"<[^>]+>", "", hint.group(1)))
        rest = re.sub(r"<!--.*?-->", "", page.replace(hint.group(0), ""), flags=re.S)
        leftovers = [rest[max(0, m.start() - 40):m.end() + 40] for m in re.finditer(r"\bdsh\b", rest, re.I)]
        self.assertEqual(leftovers, [], "the old name is still on the page outside the hint")

    def test_posts_need_the_custom_header(self):
        req = urllib.request.Request(self.base + "/api/login", data=b"{}", headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        with ctx.exception:
            self.assertEqual(ctx.exception.code, 403)

    def test_updates_admin_flow(self):
        cookie = self.login()
        code, info, _ = self.call("/api/updates", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertTrue(info["auto_install"])
        code, info, _ = self.call("/api/updates/settings", {"auto_install": False}, cookie=cookie)
        self.assertFalse(info["auto_install"])
        code, info, _ = self.call("/api/updates/check", {}, cookie=cookie)
        self.assertTrue(info["available"])

    def test_adding_a_user_keeps_the_admin_signed_in(self):
        cookie = self.login()
        code, body, headers = self.call("/api/users/add", {"username": f"u{time.time_ns()}", "password": "password1"},
                                        cookie=cookie)
        self.assertEqual(code, 201)
        self.assertIsNone(headers.get("Set-Cookie"))

    def test_non_object_bodies_are_ignored(self):
        cookie = self.login()
        req = urllib.request.Request(self.base + "/api/swap", data=b"[]",
                                     headers={"X-Swapper": "1", "Content-Type": "application/json", "Cookie": cookie})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        with ctx.exception:
            self.assertEqual(ctx.exception.code, 400)

    def test_tokens_cannot_provision_and_resets_revoke_them(self):
        cookie = self.login()
        name = f"t{time.time_ns()}"
        self.assertEqual(self.call("/api/users/add", {"username": name, "password": "password1"}, cookie=cookie)[0], 201)
        code, body, headers = self.call("/api/login", {"username": name, "password": "password1"})
        user_cookie = headers["Set-Cookie"].split(";", 1)[0]
        code, made, _ = self.call("/api/tokens/create", {"label": "x"}, cookie=user_cookie)
        bearer = {"Authorization": f"Bearer {made['token']}"}
        self.assertEqual(self.call("/api/install", {"action": "ssl"}, headers=bearer)[0], 403)
        self.assertEqual(self.call("/api/install", {"action": "ssl"}, cookie=user_cookie)[0], 403, "non-admins can't provision")
        self.assertEqual(self.call("/api/status", headers=bearer)[0], 200)
        self.assertEqual(self.call("/api/users/reset", {"username": name, "password": "password2"}, cookie=cookie)[0], 200)
        self.assertEqual(self.call("/api/status", headers=bearer)[0], 401)

    def test_install_action_validation(self):
        cookie = self.login()
        self.assertEqual(self.call("/api/install", {"action": "rm -rf"}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/models/install", {"key": "nope"}, cookie=cookie)[0], 400)

    def test_pictures_and_context_api(self):
        cookie = self.login()
        code, st, _ = self.call("/api/status", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("checks", st["pictures"])
        code, pics, _ = self.call("/api/pictures", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("activity", pics)
        code, off, _ = self.call("/api/pictures", {"enabled": False}, cookie=cookie)
        self.assertEqual(code, 200)
        self.assertFalse(off["enabled"])
        self.assertEqual(self.call("/api/context", {"key": "nope", "tokens": 262144}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/context", {"key": "flash", "tokens": "lots"}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/context", {"key": "flash", "tokens": 1000}, cookie=cookie)[0], 400)
        code, act, _ = self.call("/api/activity", cookie=cookie)
        self.assertTrue(any("Pictures turned off" in line for line in act["lines"]))

    def test_users_show_their_last_sign_in_and_cancel_needs_a_switch(self):
        cookie = self.login()
        code, users, _ = self.call("/api/users", cookie=cookie)
        self.assertEqual(code, 200)
        admin = next(u for u in users["users"] if u["username"] == "admin")
        self.assertGreater(admin["last_login"], time.time() - 120)
        self.assertEqual(self.call("/api/swap/cancel", {}, cookie=cookie)[0], 409, "nothing is switching")
        code, body, _ = self.call("/api/models/install", {"key": "tfflash", "variant": "nope"}, cookie=cookie)
        self.assertEqual(code, 400)

    def test_settings_api_checks_its_input(self):
        cookie = self.login()
        self.assertEqual(self.call("/api/settings", {"key": "tfflash", "context": "big"}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/settings", {"key": "tfflash", "context": True}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/settings", {"key": "tfflash", "switches": {"pdf": 1}}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/settings", {"key": "tfflash", "switches": ["pdf"]}, cookie=cookie)[0], 400)
        self.assertEqual(self.call("/api/settings", {"key": "nope", "context": 131072}, cookie=cookie)[0], 400)
        # a card's build (Qwen4's quantization): one of its own, by name
        for bad in (5, "", "q" * 65, ["q6"]):
            self.assertEqual(self.call("/api/settings", {"key": "qwen4", "build": bad}, cookie=cookie)[0], 400, bad)
        code, body, _ = self.call("/api/settings", {"key": "qwen4", "build": "q3"}, cookie=cookie)
        self.assertEqual(code, 400)
        self.assertIn("UD-Q4_K_XL, UD-Q5_K_M, UD-Q6_K or UD-Q8_K_XL", body["error"])
        self.assertEqual(self.call("/api/settings", {"key": "tfflash", "build": "q5"}, cookie=cookie)[0], 400)
        for build in ("q6", "q5"):   # not installed in the demo: any can be chosen, then installed
            code, body, _ = self.call("/api/settings", {"key": "qwen4", "build": build}, cookie=cookie)
            self.assertEqual((code, body.get("build"), body.get("restarting")), (200, build, False))


if __name__ == "__main__":
    unittest.main()


class SiteModelPlaceholderTests(unittest.TestCase):
    def test_a_site_only_model_gets_its_placeholders_filled(self):
        tmp = Path(tempfile.mkdtemp(prefix="swapper-test-"))
        try:
            entry = dict(CATALOG["models"]["flash"], title="Copy")
            cfg = tmp / "models.json"
            cfg.write_text(json.dumps(site(models={"flash-copy": entry})))
            merged = config.load(cfg, ROOT / "swapper" / "catalog.json", "nvidia-gb10")
            self.assertEqual(merged["models"]["flash-copy"]["dir"], "/home/pat/Qwen3.8-Flash-Next-Single-DGX-Spark")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
