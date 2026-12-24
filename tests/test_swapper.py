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
            # the picture and video models keep the ones media.py fills when it starts one: the port, the served id
            # and their downloaded files ({{FILE:n}})
            merged = config.merge(site(), CATALOG, platform)
            for section in ("images", "videos"):
                for key, e in merged[section].items():
                    left = [p for p in re.findall(r"\{\{[^{}]+\}\}", json.dumps(e))
                            if not re.fullmatch(r"\{\{(PORT|SERVED_ID|FILE:\d+)\}\}", p)]
                    self.assertEqual(left, [], f"{section}: {key} still has placeholders")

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

    def test_public_host_placeholder_and_allowed_host(self):
        # the site's public_host becomes {{PUBLIC_HOST}} for catalog entries, so a loopback-bound server that
        # checks the Host header (TensorFold's) can be told to trust the address clients come through
        self.assertEqual(config.site_values({"public_host": "192.168.68.69"})["PUBLIC_HOST"], "192.168.68.69")
        self.assertEqual(config.site_values({})["PUBLIC_HOST"], "127.0.0.1", "the default is loopback")
        # an IPv6 literal is bracketed: the engine refuses a bare one as --allowed-host
        self.assertEqual(config.site_values({"public_host": "fe80::1"})["PUBLIC_HOST"], "[fe80::1]")
        self.assertEqual(config.site_values({"public_host": "[fe80::1]"})["PUBLIC_HOST"], "[fe80::1]")
        merged = config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["models"]
        # the three TensorFold recipe cards whose engine has the loopback Host guard
        self.assertEqual(merged["glm53"]["env"]["SERVE_EXTRA_ARGS"], "--allowed-host 10.0.0.5")
        for key in ("tfflash", "bolt"):
            self.assertIn("--allowed-host", merged[key]["start"], key)
            self.assertEqual(merged[key]["start"][-1], "10.0.0.5", key)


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

    def test_a_connection_code_carries_the_model_apis_own_certificate(self):
        # The model API's port can present another certificate than the page's (another site holding it): the code
        # names both, so an app pins the right one on each.
        info = {"swapper_url": "https://10.0.0.5:8999", "api_base": "https://10.0.0.5:11443/v1",
                "fingerprint": "AA:" * 31 + "AA", "api_fingerprint": "BB:" * 31 + "BB"}
        decoded = tokens.decode_code(tokens.connection_code(info, "sst_1a2b3c4d_" + "x" * 43, "pat"))
        self.assertEqual(decoded["fingerprint"], "AA:" * 31 + "AA")
        self.assertEqual(decoded["api_fingerprint"], "BB:" * 31 + "BB")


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

    def test_the_served_fingerprint_is_the_certificate_the_port_presents(self):
        if not shutil.which("openssl"):
            self.skipTest("openssl not available")
        import ssl as ssl_mod
        from engine import served_fingerprint
        crt, key = self.tmp / "s.crt", self.tmp / "s.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-keyout", str(key), "-out", str(crt), "-subj", "/CN=other-front"], check=True, capture_output=True)
        ctx = ssl_mod.SSLContext(ssl_mod.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(crt), str(key))
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def serve():
            conn, _ = srv.accept()
            try:
                with ctx.wrap_socket(conn, server_side=True):
                    pass
            except (OSError, ssl_mod.SSLError):
                pass
        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            self.assertEqual(served_fingerprint(port), cert_fingerprint(crt))
        finally:
            t.join(5)
            srv.close()
        self.assertIsNone(served_fingerprint(port), "nothing listening: no certificate")

    def test_another_site_on_the_api_port_is_found_and_set_aside_with_a_copy(self):
        sites = self.tmp / "sites-enabled"
        sites.mkdir()
        other = sites / "openclaw"
        other.write_text("server { listen 11443 ssl; ssl_certificate /etc/openclaw/tls.crt; }")
        (sites / "web").write_text("server { listen 80; }")
        from unittest import mock
        import installer as installer_mod
        real = Path
        with mock.patch.object(installer_mod, "Path", side_effect=lambda p, *a: real(str(p).replace(
                "/etc/nginx/sites-enabled/", str(sites) + "/").replace("/etc/nginx/conf.d/", str(self.tmp / "none") + "/"), *a)):
            found = installer_mod.Installer._other_fronts(11443)
        self.assertEqual(found, [other])
        kept = installer_mod.Installer._set_aside(other, self.tmp / "set-aside")
        self.assertFalse(other.exists())
        self.assertIn("listen 11443", kept.read_text())
        self.assertTrue((sites / "web").exists(), "a site on another port is left alone")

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
        # the demo is a Spark, except in the Windows edition, which only ever runs the Strix Halo catalog
        import winplat
        self.assertEqual(s["platform"], "amd-strix-halo" if winplat.IS_WINDOWS else "nvidia-gb10")
        self.assertEqual(s["released"], updater.release_date(s["version"]))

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


# ───────────── the Windows run's fixes, seen from Linux; the memory and bandwidth views ─────────────

import ast  # noqa: E402
import contextlib  # noqa: E402
from unittest import mock  # noqa: E402

import engine as engine_mod  # noqa: E402
import media as media_mod  # noqa: E402
import memplan  # noqa: E402
import voice as voice_mod  # noqa: E402
import winplat  # noqa: E402


def memcard(**extra) -> dict:
    """A llama.cpp card with every number the memory and speed views read: two builds, three windows (the longest
    with its own KV cache type) and a drafts switch that brings a drafter."""
    card = {
        "title": "Memory test", "platforms": ["amd-strix-halo", "nvidia-gb10"], "kind": "llamacpp",
        "served_id": "memtest", "unit": "swapper-llama-memtest", "context": 131072, "openclaw_provider": "memtest",
        "files": [], "perf": {"decode": 50, "estimate": True}, "gpu_gib": 36, "min_free_gib": 50,
        "memory": {"weights_gib": 25.16, "mmproj_gib": 0.84, "kv_bytes_per_token": 20480, "kv_dtype": "f16",
                   "state_mib": 60, "source": "fixture"},
        "speed_model": {"read_gb_per_token": 2.3, "efficiency": 0.55},
        "own_build": {"name": "q5", "label": "UD-Q5_K_M", "size_gb": 42}, "builds_label": "Quantization",
        "variants": {"q8": {"label": "UD-Q8_K_XL", "choosable": True, "size_gb": 62,
                            "fields": {"gpu_gib": 49, "min_free_gib": 66, "memory": {"weights_gib": 37.75},
                                       "speed_model": {"read_gb_per_token": 3.45}}}},
        "contexts": [{"tokens": 131072, "label": "128K"},
                     {"tokens": 262144, "label": "256K", "add_gpu_gib": 3, "add_free_gib": 3},
                     {"tokens": 1048576, "label": "1M", "add_gpu_gib": 19, "add_free_gib": 19,
                      "memory": {"kv_dtype": "q8_0", "kv_bytes_per_token": 10880}}],
        "switches": [{"name": "mtp", "label": "MTP drafts", "default": False, "on": {}, "off": {},
                      "memory": {"draft_gib": 1.6},
                      "speed_model": {"drafts": {"label": "MTP drafts", "chat": 1.3, "code": 1.4}}}],
    }
    card.update(extra)
    return card


def memcatalog(**voices) -> dict:
    """memcard, and a card with none of those numbers (as every card had before)."""
    plain = {"title": "Plain test", "platforms": ["amd-strix-halo", "nvidia-gb10"], "kind": "docker",
             "served_id": "plaintest", "container": "plaintest", "context": 32768, "openclaw_provider": "plaintest",
             "perf": {}, "min_free_gib": 20}
    return {"models": {"memtest": memcard(), "plaintest": plain}, "voices": voices}


class LinuxEdition(TempDir):
    """The Linux edition, whatever system runs the test (on Windows the Windows edition is the default)."""

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, winplat, "IS_WINDOWS", winplat.IS_WINDOWS)
        winplat.IS_WINDOWS = False

    def make(self, platform="amd-strix-halo", catalog: dict | None = None, **site_extra) -> Engine:
        os.environ["SWAPPER_PLATFORM"] = platform
        self.addCleanup(os.environ.pop, "SWAPPER_PLATFORM", None)
        cfg = self.tmp / "models.json"
        cfg.write_text(json.dumps(site(**site_extra)))
        path = ROOT / "swapper" / "catalog.json"
        if catalog is not None:
            path = self.tmp / "catalog.json"
            path.write_text(json.dumps(catalog))
        return Engine(cfg, self.tmp / "state", catalog_path=path, conf_dir=self.tmp)

    @staticmethod
    def quiet(eng: Engine, served=None, mem=None, units=()) -> contextlib.ExitStack:
        """status() with no docker, systemd, nginx or model server to ask: `served` is what the model API answers,
        `mem` the memory, `units` the llama.cpp units running."""
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(engine_mod, "sh", return_value=(1, "")))
        stack.enter_context(mock.patch.object(engine_mod, "port_open", return_value=False))
        stack.enter_context(mock.patch.object(engine_mod, "meminfo", return_value=mem or
                                              {"total": 121.0, "available": 60.0, "free": 5.0}))
        stack.enter_context(mock.patch.object(eng, "served", return_value=served))
        stack.enter_context(mock.patch.object(eng, "active_units", return_value=set(units)))
        stack.enter_context(mock.patch.object(hardware, "amd_gpu_memory", return_value=None))
        stack.enter_context(mock.patch.object(eng, "pictures_running", return_value=False))
        builtin = {"key": None, "kind": "builtin", "ready": True, "state": "ready"}
        stack.enter_context(mock.patch.object(eng.voice, "for_vision", return_value={"speak": builtin,
                                                                                       "hear": builtin}))
        return stack


class WindowsFixesOffWindowsTests(LinuxEdition):
    """The Windows edition's fixes leave Linux and the Spark as they were."""

    def test_a_switch_on_linux_keeps_its_openclaw_step(self):
        eng = self.make(openclaw=dict(site()["openclaw"], bin=str(self.tmp / "no-openclaw")))
        with mock.patch.object(eng, "preflight"), \
                mock.patch.object(eng, "install_state", return_value={"installed": True, "detail": ""}), \
                mock.patch.object(eng, "status", return_value={"active": None, "loading": None, "models": {}}), \
                mock.patch.object(eng, "model_running", return_value=False), \
                mock.patch.object(eng, "running_containers", return_value=set()), \
                mock.patch.object(eng, "active_units", return_value=set()), \
                mock.patch.object(eng, "wait_memory"), mock.patch.object(eng, "start_model"), \
                mock.patch.object(eng, "verify"):
            job = eng.begin_swap("halo27b")
            for _ in range(250):
                if job.finished:
                    break
                time.sleep(0.02)
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual([s["key"] for s in job.steps], ["prepare", "stop", "memory", "start", "verify", "openclaw"])
        self.assertEqual((job.steps[-1]["key"], job.steps[-1]["state"]), ("openclaw", "skipped"))
        self.assertIn("OpenClaw isn't installed on this box", "\n".join(m for _, m in job.log))

    def test_the_served_window_comes_from_vllm_sglang_or_llama_cpp(self):
        eng = self.make()
        answers = [
            ({"data": [{"id": "qwen", "object": "model", "max_model_len": 262144}]}, 262144),       # vLLM, SGLang
            ({"object": "list", "data": [{"id": "qwen3-0.6b", "object": "model", "owned_by": "llamacpp",
                                          "meta": {"n_ctx": 16384, "n_ctx_train": 40960}}]}, 16384),  # llama.cpp
            ({"data": [{"id": "qwen3-0.6b", "meta": None}]}, None),            # llama.cpp while it loads
            ({"data": [{"id": "x", "meta": {"n_ctx_train": 40960}}]}, None),  # never the training length
            ({"data": [{"id": "x", "meta": {"n_ctx": True}}]}, None),
            ({"data": [{"id": "x", "meta": {"n_ctx": 0}}]}, None),
            ({"data": [{"id": "x", "meta": "16384"}]}, None),
            ({"data": [{"id": "x"}]}, None),                                   # an engine that doesn't say
        ]
        for answer, ctx in answers:
            with mock.patch.object(engine_mod, "http_json", return_value=answer):
                self.assertEqual(eng.served(), {"id": answer["data"][0]["id"], "context": ctx}, answer)
        for answer in (None, {}, {"data": []}):
            with mock.patch.object(engine_mod, "http_json", return_value=answer):
                self.assertIsNone(eng.served())

    def test_vllm_sglang_and_tabbyapi_answers_read_as_before(self):
        def before(answer):    # served() before llama.cpp's window was read
            if not answer or not answer.get("data"):
                return None
            m = answer["data"][0]
            return {"id": m.get("id"), "context": m.get("max_model_len")}
        eng = self.make(platform="nvidia-gb10")
        answers = [
            {"object": "list", "data": [{"id": "laguna-s-2.1", "object": "model", "created": 1, "owned_by": "vllm",
                                         "root": "poolside/Laguna-S-2.1-NVFP4", "parent": None,
                                         "max_model_len": 262144, "permission": []}]},              # vLLM
            {"object": "list", "data": [{"id": "qwen3.8-27b-sglang", "object": "model", "owned_by": "sglang",
                                         "root": "qwen3.8-27b-sglang", "max_model_len": 1000000}]},  # SGLang
            {"object": "list", "data": [{"id": "ornith-1.5-122b", "object": "model", "owned_by": "tabbyAPI",
                                         "created": 1}]},                                            # TabbyAPI
            {"data": [{"id": "odd", "max_model_len": 0}]},
            {"data": [{"id": "both", "max_model_len": 131072, "meta": {"n_ctx": 4096}}]},
        ]
        for answer in answers:
            with mock.patch.object(engine_mod, "http_json", return_value=answer):
                self.assertEqual(eng.served(), before(answer), answer)

    def test_off_the_windows_edition_the_names_are_the_platforms(self):
        self.assertEqual(hardware.names("nvidia-gb10"), ("DGX Spark (NVIDIA GB10)", "DGX Spark"))
        self.assertEqual(hardware.names("amd-strix-halo"), ("Strix Halo (AMD Ryzen AI Max+ 395)", "Strix Halo"))
        rx = {"name": "AMD Radeon RX 6800 XT", "pci": r"PCI\VEN_1002&DEV_73BF", "driver": "", "provider": "AMD"}
        self.assertEqual(hardware.names("amd-strix-halo", "AMD Ryzen 7 5800", [rx]),
                         ("Strix Halo (AMD Ryzen AI Max+ 395)", "Strix Halo"), "whatever the PC")

    def test_the_box_is_called_by_its_platform_in_connections_and_the_status(self):
        eng = self.make(platform="nvidia-gb10")
        self.assertEqual((eng.platform_label, eng.platform_short), ("DGX Spark (NVIDIA GB10)", "DGX Spark"))
        with self.quiet(eng):
            st = eng.status(fresh=True)
            info = eng.connect_info(self.tmp / "none.crt", 8999)
        self.assertEqual(st["platform_label"], "DGX Spark (NVIDIA GB10)")
        self.assertEqual(info["name"], f"DGX Spark ({eng.hostname()})")
        self.assertEqual((info["platform"], info["edition"]), ("nvidia-gb10", "linux"))
        halo = self.make(platform="amd-strix-halo")
        self.assertEqual((halo.platform_label, halo.platform_short), ("Strix Halo (AMD Ryzen AI Max+ 395)", "Strix Halo"))

    def test_verify_on_linux_still_asks_the_nginx_front(self):
        eng = self.make(platform="nvidia-gb10")
        sid = eng.models["laguna"]["served_id"]
        urls = []

        def http_json(url, key=None, timeout=4, body=None):
            urls.append(url)
            if url.endswith(":11443/v1/models"):
                return {"data": [{"id": sid}]}
            return {"choices": [{"message": {"content": "ready"}}]}
        job = Job("laguna", None, ["verify"])
        with mock.patch.object(engine_mod, "http_json", side_effect=http_json), \
                mock.patch.object(engine_mod, "port_open", return_value=False), \
                mock.patch.object(eng, "measure", return_value=None):
            eng.verify("laguna", job)
        log = "\n".join(m for _, m in job.log)
        self.assertIn(f"nginx https://…:11443/v1 → {sid} ✓", log)
        self.assertIn("https://127.0.0.1:11443/v1/models", urls)


class BandwidthTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, winplat, "IS_WINDOWS", winplat.IS_WINDOWS)
        winplat.IS_WINDOWS = False

    def test_the_figures_are_the_buses_peak_and_what_a_decode_reaches(self):
        self.assertEqual(hardware.BANDWIDTH, {
            "nvidia-gb10": {"spec_gbs": 273, "effective_gbs": 220, "bus": "LPDDR5x · 256-bit · 8533 MT/s"},
            "amd-strix-halo": {"spec_gbs": 256, "effective_gbs": 210, "bus": "LPDDR5X · 256-bit · 8000 MT/s"}})
        self.assertEqual(hardware.bandwidth("nvidia-gb10"), {**hardware.BANDWIDTH["nvidia-gb10"], "source": "spec"})
        self.assertEqual(hardware.bandwidth("amd-strix-halo"),
                         {**hardware.BANDWIDTH["amd-strix-halo"], "source": "spec"}, "no Windows note on Linux")
        self.assertIsNone(hardware.bandwidth("something-else"))
        hardware.bandwidth("nvidia-gb10")["spec_gbs"] = 1
        self.assertEqual(hardware.BANDWIDTH["nvidia-gb10"]["spec_gbs"], 273, "each answer is a copy")

    def test_the_windows_edition_decodes_a_little_slower(self):
        winplat.IS_WINDOWS = True
        bw = hardware.bandwidth("amd-strix-halo")
        self.assertEqual((bw["spec_gbs"], bw["effective_gbs"]), (256, 195))
        self.assertEqual(bw["note"], "Windows decodes about 7–9% slower than Linux on the same box (HWBusters, Oct 2026)")

    def test_a_site_figure_replaces_the_spec(self):
        bw = hardware.bandwidth("nvidia-gb10", 300)
        self.assertEqual((bw["spec_gbs"], bw["effective_gbs"], bw["source"]), (300, round(220 * 300 / 273, 1),
                                                                               "site config"))
        for junk in (None, 0, -5, True, "300", float("nan"), float("inf")):
            self.assertEqual(hardware.bandwidth("nvidia-gb10", junk)["source"], "spec", junk)


class MemoryPlanTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, winplat, "IS_WINDOWS", winplat.IS_WINDOWS)
        winplat.IS_WINDOWS = False

    @staticmethod
    def parts(plan: dict) -> dict:
        return {p["part"]: p for p in plan["parts"]}

    def test_the_parts_add_up_to_the_gate(self):
        card = memcard()
        for platform, gate, need in (("amd-strix-halo", "gpu", 36.0), ("nvidia-gb10", "free", 50.0)):
            plan = memplan.memory_plan(card, platform, 131072)
            self.assertEqual((plan["gate"], plan["need_gib"], plan["over"], plan["estimate"]), (gate, need, False, True))
            self.assertAlmostEqual(sum(p["gib"] for p in plan["parts"]), need, places=6)
            self.assertEqual([p["part"] for p in plan["parts"]], ["weights", "kv", "state", "mmproj", "engine"])
            self.assertEqual(plan["parts"][1], {"part": "kv", "label": "KV cache · 128K", "gib": 2.5})
            self.assertEqual(plan["parts"][-1]["label"], "Engine and headroom")
        self.assertEqual(self.parts(memplan.memory_plan(card, "amd-strix-halo"))["engine"]["gib"], 7.4)
        # only a llama.cpp card on a Strix Halo is held to its GPU memory
        self.assertEqual(memplan.memory_plan(dict(card, kind="docker"), "amd-strix-halo")["gate"], "free")

    def test_known_parts_over_the_gate_leave_no_engine_and_say_so(self):
        card = {"kind": "llamacpp", "gpu_gib": 26, "context": 131072,
                "memory": {"weights_gib": 15.66, "kv_bytes_per_token": 65536}}
        fits = memplan.memory_plan(card, "amd-strix-halo", 131072)          # 15.7 + 8.0 of 26
        self.assertFalse(fits["over"])
        self.assertEqual(self.parts(fits)["engine"]["gib"], 2.3)
        over = memplan.memory_plan(card, "amd-strix-halo", 262144)          # 15.7 + 16.0 of 26
        self.assertTrue(over["over"])
        self.assertEqual(over["parts"][-1], {"part": "engine", "label": "Engine and headroom", "gib": 0.0})
        self.assertGreater(sum(p["gib"] for p in over["parts"]), over["need_gib"])
        self.assertTrue(all(p["gib"] >= 0 for p in over["parts"]))

    def test_a_card_without_memory_numbers_is_one_part(self):
        self.assertEqual(memplan.memory_plan({"kind": "docker", "min_free_gib": 85}, "nvidia-gb10"),
                         {"need_gib": 85.0, "gate": "free", "parts": [{"part": "total", "label": "Needs", "gib": 85.0}],
                          "over": False, "kv_basis": None, "source": None, "estimate": True})
        self.assertEqual(memplan.memory_plan({"kind": "docker"}, "nvidia-gb10")["need_gib"], 95.0,
                         "what wait_memory waits for when a card doesn't say")
        self.assertEqual(memplan.memory_plan({"kind": "llamacpp", "min_free_gib": 30}, "amd-strix-halo")["gate"], "free",
                         "a Strix Halo card without gpu_gib waits for free memory like the rest")
        self.assertEqual(memplan.memory_plan({"kind": "docker", "min_free_gib": 9, "memory": [1]}, "nvidia-gb10")
                         ["parts"], [{"part": "total", "label": "Needs", "gib": 9.0}])

    def test_the_kv_cache_grows_with_the_window(self):
        card = {"kind": "docker", "min_free_gib": 120, "context": 131072,
                "contexts": [{"tokens": 131072, "label": "128K"}, {"tokens": 1000000, "label": "1M (YaRN)"}],
                "memory": {"weights_gib": 20, "kv_bytes_per_token": 65536}}
        plans = {t: memplan.memory_plan(card, "nvidia-gb10", t) for t in (32768, 131072, 262144, 1000000)}
        kv = {t: self.parts(p)["kv"] for t, p in plans.items()}
        self.assertEqual([kv[t]["gib"] for t in (32768, 131072, 262144, 1000000)], [2.0, 8.0, 16.0, 61.0])
        self.assertEqual([kv[t]["label"] for t in (32768, 131072, 1000000)],
                         ["KV cache · 32K", "KV cache · 128K", "KV cache · 1M (YaRN)"], "the card's own window labels")
        engine = [self.parts(plans[t])["engine"]["gib"] for t in (32768, 131072, 262144, 1000000)]
        self.assertEqual(engine, sorted(engine, reverse=True), "the same gate leaves less as the KV cache grows")
        self.assertEqual(self.parts(memplan.memory_plan(card, "nvidia-gb10"))["kv"]["gib"], 8.0, "the card's window")

    def test_chats_pools_and_shared_windows(self):
        card = {"kind": "docker", "min_free_gib": 90, "context": 262144,
                "memory": {"weights_gib": 25, "kv_bytes_per_token": 20480, "state_mib": 60, "streams": 4}}
        parts = self.parts(memplan.memory_plan(card, "nvidia-gb10"))
        self.assertEqual((parts["kv"]["gib"], parts["kv"]["label"]), (20.0, "KV cache · 256K × 4"), "a window each")
        self.assertEqual(parts["state"]["gib"], 0.2, "4 × 60 MiB")
        shared = self.parts(memplan.memory_plan(dict(card, memory=dict(card["memory"], kv_shared=True)), "nvidia-gb10"))
        self.assertEqual((shared["kv"]["gib"], shared["kv"]["label"]), (5.0, "KV cache · 256K"))
        pooled = dict(card, memory=dict(card["memory"], kv_pool_tokens=858000))
        for tokens in (131072, 262144):
            kv = self.parts(memplan.memory_plan(pooled, "nvidia-gb10", tokens))["kv"]
            self.assertEqual((kv["gib"], kv["label"]), (16.4, "KV cache · 837K-token pool"), "the pool, whatever the window")

    def test_bad_numbers_are_left_out_never_raised(self):
        junk = {"kind": "docker", "min_free_gib": "56", "context": "131072",
                "memory": {"weights_gib": "25", "kv_bytes_per_token": -1, "state_mib": float("nan"), "mmproj_gib": True,
                           "draft_gib": None, "streams": "four", "kv_pool_tokens": float("inf"), "offload_gib": 3}}
        plan = memplan.memory_plan(junk, "nvidia-gb10", None)
        self.assertEqual((plan["need_gib"], [p["part"] for p in plan["parts"]]), (95.0, ["engine"]))
        # every window, gate and platform: parts never below 0, and they add up whenever they fit
        cards = [memcard(), memcard(gpu_gib=20), memcard(min_free_gib=0.3), {"kind": "llamacpp", "memory": {}},
                 memcard(memory={"weights_gib": 1 / 3, "mmproj_gib": 1 / 3, "draft_gib": 1 / 3, "state_mib": 99.9})]
        for card in cards:
            for platform in ("amd-strix-halo", "nvidia-gb10", "unknown"):
                for tokens in (None, 1, 4096, 131072, 1048576, 2**31):
                    plan = memplan.memory_plan(card, platform, tokens)
                    gibs = [p["gib"] for p in plan["parts"]]
                    self.assertTrue(all(g >= 0 for g in gibs), plan)
                    if not plan["over"]:
                        self.assertAlmostEqual(sum(gibs), plan["need_gib"], places=6, msg=plan)
                    json.dumps(plan, allow_nan=False)

    def test_tables_read_from_the_disk_count_where_the_gate_counts_them(self):
        card = {"kind": "llamacpp", "gpu_gib": 36, "min_free_gib": 50, "context": 131072,
                "memory": {"weights_gib": 25.16, "offload_gib": 14.31, "offload_in_page_cache": True}}
        self.assertEqual(self.parts(memplan.memory_plan(card, "nvidia-gb10"))["offload"]["gib"], 14.3)
        self.assertNotIn("offload", self.parts(memplan.memory_plan(card, "amd-strix-halo")), "not in the GPU's share")
        card["memory"]["offload_in_page_cache"] = False
        self.assertNotIn("offload", self.parts(memplan.memory_plan(card, "nvidia-gb10")))


class SpeedPlanTests(unittest.TestCase):
    RIPPLE = {"context": 131072, "memory": {"kv_bytes_per_token": 65536, "state_mib": 256},
              "speed_model": {"read_gb_per_token": 38.5, "efficiency": 0.8}}
    QWEN = {"context": 1048576, "memory": {"kv_bytes_per_token": 20480, "state_mib": 60},
            "speed_model": {"read_gb_per_token": 2.3, "efficiency": 0.55}}

    def setUp(self):
        self.addCleanup(setattr, winplat, "IS_WINDOWS", winplat.IS_WINDOWS)
        winplat.IS_WINDOWS = False

    def test_the_ceiling_is_the_bandwidth_the_card_reaches_over_what_a_token_reads(self):
        state_gb = 256 * 2**20 / 1e9
        plan = memplan.speed_plan(self.RIPPLE, "nvidia-gb10", 131072)
        self.assertEqual(plan["ceiling_tok_s"], round(273 * 0.8 / (38.5 + state_gb), 1))
        self.assertEqual((plan["spec_gbs"], plan["effective_gbs"], plan["efficiency"], plan["read_gb_per_token"]),
                         (273, 220, 0.8, 38.5))
        self.assertTrue(plan["estimate"])
        self.assertEqual(plan["curve"][-1], [131072, round(273 * 0.8 / (38.5 + state_gb + 131072 * 65536 / 1e9), 1)])
        strix = memplan.speed_plan(self.RIPPLE, "amd-strix-halo", 131072)
        self.assertEqual((strix["ceiling_tok_s"], strix["spec_gbs"]), (round(256 * 0.8 / (38.5 + state_gb), 1), 256))
        self.assertEqual(set(plan), {"read_gb_per_token", "spec_gbs", "effective_gbs", "efficiency", "ceiling_tok_s",
                                     "curve", "drafts", "measured_tok_s", "estimate"})

    def test_the_curve_falls_as_the_chat_grows_up_to_the_window(self):
        for window, points in ((1048576, [0, 8192, 32768, 131072, 524288, 1048576]),
                               (131072, [0, 8192, 32768, 131072]), (100000, [0, 8192, 32768, 100000])):
            curve = memplan.speed_plan(self.QWEN, "nvidia-gb10", window)["curve"]
            self.assertEqual([p for p, _ in curve], points)
            speeds = [s for _, s in curve]
            self.assertTrue(all(a > b for a, b in zip(speeds, speeds[1:])), curve)
        self.assertEqual(memplan.speed_plan(dict(self.QWEN, context=None), "nvidia-gb10")["curve"],
                         [[0, round(273 * 0.55 / (2.3 + 60 * 2**20 / 1e9), 1)]], "no window: the start of a chat only")
        self.assertEqual(memplan.speed_plan(self.QWEN, "nvidia-gb10")["curve"][-1][0], 1048576, "the card's window")

    def test_no_speed_model_no_plan(self):
        self.assertIsNone(memplan.speed_plan({"context": 131072}, "nvidia-gb10"))
        self.assertIsNone(memplan.speed_plan({"speed_model": {"efficiency": 0.8}}, "nvidia-gb10"))
        self.assertIsNone(memplan.speed_plan({"speed_model": {"read_gb_per_token": "38"}}, "nvidia-gb10"))
        self.assertIsNone(memplan.speed_plan({"speed_model": {"read_gb_per_token": 38.5}}, "unknown"),
                          "no bandwidth figures for that box")
        self.assertIsNone(memplan.speed_plan({"speed_model": "fast"}, "nvidia-gb10"))

    def test_measured_figures_and_drafts_are_carried(self):
        drafts = {"label": "DFlash2 drafts", "chat": 2.0, "code": 4.5}
        card = dict(self.RIPPLE, speed_model=dict(self.RIPPLE["speed_model"], drafts=drafts))
        plan = memplan.speed_plan(card, "nvidia-gb10", 131072, {"decode": 11.26, "ttft": 0.3})
        self.assertEqual((plan["drafts"], plan["measured_tok_s"]), (drafts, 11.3))
        plan["drafts"]["chat"] = 99
        self.assertEqual(drafts["chat"], 2.0, "a copy")
        self.assertEqual(memplan.speed_plan(card, "nvidia-gb10", 131072, 9.04)["measured_tok_s"], 9.0)
        for nothing in (None, {}, {"decode": None}, {"decode": "fast"}):
            self.assertIsNone(memplan.speed_plan(card, "nvidia-gb10", 131072, nothing)["measured_tok_s"])
        self.assertIsNone(memplan.speed_plan(self.RIPPLE, "nvidia-gb10")["drafts"])

    def test_a_card_without_an_efficiency_gets_a_plain_decodes_usual_share(self):
        card = {"context": 0, "speed_model": {"read_gb_per_token": 22}}
        plan = memplan.speed_plan(card, "nvidia-gb10")
        self.assertEqual((plan["efficiency"], plan["ceiling_tok_s"]), (round(220 / 273, 3), 10.0))

    def test_windows_and_a_site_figure_move_the_ceiling(self):
        linux = memplan.speed_plan(self.QWEN, "amd-strix-halo")
        winplat.IS_WINDOWS = True
        windows = memplan.speed_plan(self.QWEN, "amd-strix-halo")
        self.assertEqual((windows["spec_gbs"], windows["effective_gbs"]), (256, 195))
        self.assertAlmostEqual(windows["efficiency"], 0.55 * 195 / 210, places=3)
        self.assertAlmostEqual(windows["ceiling_tok_s"] / linux["ceiling_tok_s"], 195 / 210, delta=0.005)
        winplat.IS_WINDOWS = False
        site_bw = memplan.speed_plan(self.QWEN, "nvidia-gb10", bandwidth=hardware.bandwidth("nvidia-gb10", 300))
        spec_bw = memplan.speed_plan(self.QWEN, "nvidia-gb10")
        self.assertEqual(site_bw["spec_gbs"], 300)
        self.assertAlmostEqual(site_bw["ceiling_tok_s"] / spec_bw["ceiling_tok_s"], 300 / 273, delta=0.005)


class ChoicesLayerNumbersTests(LinuxEdition):
    """A build, a window and a switch that is on lay their memory and speed numbers over the card's, key by key."""

    def test_each_choice_changes_only_its_own_numbers(self):
        eng = self.make(catalog=memcatalog())
        m = eng.preview("memtest", 1048576, {"mtp": True}, build="q8")
        self.assertEqual(m["memory"], {"weights_gib": 37.75, "mmproj_gib": 0.84, "kv_bytes_per_token": 10880,
                                       "kv_dtype": "q8_0", "state_mib": 60, "source": "fixture", "draft_gib": 1.6})
        self.assertEqual(m["speed_model"], {"read_gb_per_token": 3.45, "efficiency": 0.55,
                                            "drafts": {"label": "MTP drafts", "chat": 1.3, "code": 1.4}})
        self.assertEqual((m["gpu_gib"], m["min_free_gib"]), (49 + 19, 66 + 19), "the gates as before")
        plain = eng.preview("memtest", 131072, {"mtp": False}, build="q5")
        self.assertEqual((plain["memory"], plain["speed_model"]), (memcard()["memory"], memcard()["speed_model"]))
        self.assertEqual(eng.preview("memtest", 262144, {"mtp": False}, build="q8")["memory"],
                         dict(memcard()["memory"], weights_gib=37.75))
        # the card as the catalog gives it is never changed by a preview
        self.assertEqual(eng._base_model("memtest")["memory"], memcard()["memory"])
        self.assertEqual(eng.models["memtest"]["memory"], memcard()["memory"])
        self.assertEqual(eng.models["memtest"]["speed_model"], memcard()["speed_model"])

    def test_the_summary_has_the_memory_and_speed_of_the_choices_made(self):
        eng = self.make(catalog=memcatalog())
        s = eng.model_summary("memtest", eng.models["memtest"], False, False, None, {})
        self.assertEqual((s["memory"]["gate"], s["memory"]["need_gib"]), ("gpu", 36.0))
        self.assertAlmostEqual(sum(p["gib"] for p in s["memory"]["parts"]), 36.0, places=6)
        self.assertIsNone(s["speed"]["drafts"], "the drafts switch is off")
        self.assertEqual(s["speed"]["curve"][-1][0], 131072)
        m = eng.preview("memtest", 1048576, {"mtp": True}, build="q8")
        s = eng.model_summary("memtest", m, False, False, None, {})
        parts = {p["part"]: p["gib"] for p in s["memory"]["parts"]}
        self.assertEqual(s["memory"]["need_gib"], 68.0)
        self.assertAlmostEqual(sum(parts.values()), 68.0, places=6)
        for part, gib in (("weights", 37.75), ("kv", 10880 * 2**20 / 2**30), ("mmproj", 0.84), ("draft", 1.6)):
            self.assertAlmostEqual(parts[part], gib, delta=0.1, msg=part)
        self.assertEqual(s["speed"]["drafts"], {"label": "MTP drafts", "chat": 1.3, "code": 1.4})
        self.assertEqual(s["speed"]["read_gb_per_token"], 3.45)
        # a card without the numbers still summarizes: its gate as one part, and no speed plan
        p = eng.model_summary("plaintest", eng.models["plaintest"], False, False, None, {})
        self.assertEqual(p["memory"]["parts"], [{"part": "total", "label": "Needs", "gib": 20.0}])
        self.assertIsNone(p["speed"])


class MeasuredPerBuildTests(LinuxEdition):
    def engine_with_build(self, build: str) -> Engine:
        self.make(catalog=memcatalog()).save_state(builds={"memtest": build})
        eng = self.make(catalog=memcatalog())        # choices apply as the config is loaded
        self.assertEqual(eng.models["memtest"]["build"], build)
        return eng

    def test_a_figure_is_kept_per_build_and_never_shown_for_another(self):
        eng = self.engine_with_build("q8")
        eng._save_measured("memtest", {"decode": 31.5, "ttft": 0.4})
        rec = eng.load_state()["measured"]["memtest"]
        self.assertEqual((rec["decode"], rec["build"], rec["builds"]["q8"]["decode"]), (31.5, "q8", 31.5))
        measured = eng.load_state()["measured"]
        self.assertEqual(Engine.measured_for(measured, "memtest", "q8")["decode"], 31.5)
        self.assertNotIn("builds", Engine.measured_for(measured, "memtest", "q8"))
        self.assertIsNone(Engine.measured_for(measured, "memtest", "q5"), "a UD-Q8 figure says nothing of UD-Q5")
        s = eng.model_summary("memtest", eng.models["memtest"], True, True, None, measured)
        self.assertEqual((s["measured"]["decode"], s["speed"]["measured_tok_s"]), (31.5, 31.5))

        eng = self.engine_with_build("q5")
        self.assertIsNone(eng.model_summary("memtest", eng.models["memtest"], True, True, None,
                                            eng.load_state()["measured"])["measured"])
        eng._save_measured("memtest", {"decode": 40.0, "ttft": 0.3})
        rec = eng.load_state()["measured"]["memtest"]
        self.assertEqual((rec["decode"], rec["build"]), (40.0, "q5"), "the card's own fields: the newest figure")
        self.assertEqual({b: r["decode"] for b, r in rec["builds"].items()}, {"q8": 31.5, "q5": 40.0})
        eng = self.engine_with_build("q8")
        self.assertEqual(eng.model_summary("memtest", eng.models["memtest"], True, True, None,
                                           eng.load_state()["measured"])["measured"]["decode"], 31.5)

    def test_figures_saved_before_builds_were_recorded_are_still_shown(self):
        old = {"memtest": {"decode": 50.0, "ttft": 0.2, "at": 1}}
        for build in ("q5", "q8", None):
            self.assertEqual(Engine.measured_for(old, "memtest", build), {"decode": 50.0, "ttft": 0.2, "at": 1})
        self.assertIsNone(Engine.measured_for(old, "other", "q5"))
        self.assertIsNone(Engine.measured_for({"memtest": "junk"}, "memtest", None))
        self.assertIsNone(Engine.measured_for(None, "memtest", None))
        eng = self.make(catalog=memcatalog())
        eng.save_state(measured=old)
        self.assertEqual(eng.model_summary("memtest", eng.models["memtest"], True, True, None,
                                           eng.load_state()["measured"])["measured"]["decode"], 50.0)
        # a card without builds keeps its figure as it always did
        eng._save_measured("plaintest", {"decode": 12.5, "ttft": 1.0})
        self.assertEqual(set(eng.load_state()["measured"]["plaintest"]), {"decode", "ttft", "at"})


class StatusViewsTests(LinuxEdition):
    OLD = {"active", "loading", "desired", "last_swap", "models", "memory", "openclaw_primary", "nginx", "front",
           "gateway", "openclaw_in_use", "vision", "busy", "measuring", "version", "platform", "platform_label",
           "hostname", "disk"}
    OLD_MODEL = {"key", "title", "tagline", "engine", "context", "served_context", "served_id", "vision", "running",
                 "healthy", "order", "platform", "family", "kind", "installed", "install_detail", "install", "updatable",
                 "perf", "measured", "recommended", "superseded_by", "eta", "repo", "anthropic_api", "experimental",
                 "custom", "hf_repos", "disk_bytes", "notes", "builds", "build", "builds_label", "contexts", "variant",
                 "switches", "inputs"}

    def test_the_status_keeps_every_field_and_adds_the_views(self):
        for platform in ("nvidia-gb10", "amd-strix-halo"):
            eng = self.make(platform=platform)
            with self.quiet(eng):
                st = eng.status(fresh=True)
            self.assertLessEqual(self.OLD, set(st), platform)
            self.assertEqual(st["bandwidth"], {**hardware.BANDWIDTH[platform], "source": "spec"})
            self.assertEqual(st["memory_use"], {"total_gib": 121.0, "available_gib": 60.0, "parts": [
                {"kind": "other", "key": "other", "label": "Everything else", "gib": 61.0, "estimate": True}],
                "capped": False})
            for key, m in st["models"].items():
                self.assertLessEqual(self.OLD_MODEL, set(m), key)
                for field in ("running", "healthy", "installed", "updatable", "recommended", "anthropic_api",
                              "experimental", "custom"):
                    self.assertIsInstance(m[field], bool, f"{key}.{field}")
                plan = m["memory"]
                if not plan["over"]:
                    self.assertAlmostEqual(sum(p["gib"] for p in plan["parts"]), plan["need_gib"], places=6, msg=key)
                self.assertTrue(m["speed"] is None or m["speed"]["ceiling_tok_s"] > 0, key)
            json.dumps(st, allow_nan=False)

    def test_memory_use_counts_each_tenant_and_the_rest(self):
        magpie = {"kind": "nim", "role": "speak", "title": "NVIDIA Magpie", "need_gib": 18,
                  "platforms": ["amd-strix-halo"], "port": 8895, "container": "swapper-voice-magpie"}
        eng = self.make(catalog=memcatalog(magpie=magpie))
        eng.images = mock.Mock(**{"memory_parts.return_value": [
            {"kind": "image", "key": "halo-z-image", "label": "Z-Image Turbo", "gib": 16}]})
        eng.videos = object()                                   # no memory_parts: nothing to count
        speak = {"key": "magpie", "kind": "riva-tts", "title": "NVIDIA Magpie", "state": "starting", "ready": False}
        gpu = {"vram_gib": 0.5, "gtt_gib": 108.0, "total_gib": 108.5, "used_gib": 61.2}
        with self.quiet(eng, served={"id": "memtest", "context": 131072}, mem={"total": 128.0, "available": 30.0}), \
                mock.patch.object(eng.voice, "for_vision", return_value={"speak": speak, "hear": {"key": None}}), \
                mock.patch.object(eng, "pictures_running", return_value=True), \
                mock.patch.object(hardware, "amd_gpu_memory", return_value=gpu):
            st = eng.status(fresh=True)
        use = st["memory_use"]
        self.assertEqual(st["active"], "memtest")
        # llama.cpp holds its parts (25.2 + 2.5 + 0.1 + 0.8) and its compute buffers, not its 36 GiB start gate;
        # ComfyUI holds ~17 GB
        self.assertEqual([(p["kind"], p["key"], p["gib"]) for p in use["parts"]],
                         [("chat", "memtest", 30.1), ("voice", "magpie", 18.0), ("pictures", "pictures", 16.0),
                          ("image", "halo-z-image", 16.0), ("other", "other", 17.9)])
        self.assertFalse(use["capped"])
        self.assertEqual([p["label"] for p in use["parts"]][:2], ["Memory test", "NVIDIA Magpie"])
        self.assertTrue(all(p["estimate"] is True for p in use["parts"]))
        self.assertEqual((use["total_gib"], use["available_gib"], use["gpu_total_gib"], use["gpu_used_gib"]),
                         (128.0, 30.0, 108.5, 61.2))

    def test_a_loading_model_counts_and_other_is_never_below_zero(self):
        eng = self.make(catalog=memcatalog())
        with self.quiet(eng, units={"swapper-llama-memtest"}, mem={"total": 128.0, "available": 110.0}):
            st = eng.status(fresh=True)
        self.assertEqual((st["active"], st["loading"]), (None, "memtest"))
        # what it will hold (30.1) is more than the 18 GiB in use while it loads: it counts what is in use, marked
        self.assertEqual([(p["kind"], p["gib"]) for p in st["memory_use"]["parts"]], [("chat", 18.0), ("other", 0.0)])
        self.assertEqual([p.get("capped") for p in st["memory_use"]["parts"]], [True, None])
        self.assertTrue(st["memory_use"]["capped"])

    def test_a_broken_tenant_never_breaks_the_status(self):
        eng = self.make(catalog=memcatalog(magpie={"kind": "nim", "role": "speak", "platforms": ["amd-strix-halo"]}))
        eng.images = mock.Mock(**{"memory_parts.side_effect": RuntimeError("no")})
        eng.videos = mock.Mock(**{"memory_parts.return_value": [{"kind": "video", "gib": "a lot"}, "junk"]})
        with self.quiet(eng, served={"id": "memtest", "context": 131072}), \
                mock.patch.object(eng.voice, "for_vision", side_effect=RuntimeError("docker")), \
                mock.patch.object(eng, "pictures_running", side_effect=OSError("no systemd")):
            st = eng.status(fresh=True)
        self.assertEqual([p["kind"] for p in st["memory_use"]["parts"]], ["chat", "other"])
        with self.quiet(eng), mock.patch.object(eng, "memory_use", side_effect=RuntimeError("bug")):
            st = eng.status(fresh=True)
        self.assertIsNone(st["memory_use"])
        self.assertIn("models", st)
        with self.quiet(eng), mock.patch.object(memplan, "memory_plan", side_effect=RuntimeError("bug")), \
                mock.patch.object(memplan, "speed_plan", side_effect=ZeroDivisionError):
            st = eng.status(fresh=True)
        self.assertEqual((st["models"]["memtest"]["memory"], st["models"]["memtest"]["speed"]), (None, None))
        self.assertTrue(st["models"]["memtest"]["title"])

    def test_a_site_figure_for_the_bandwidth_reaches_the_status(self):
        eng = self.make(platform="nvidia-gb10", bandwidth_gbs=300)
        with self.quiet(eng):
            st = eng.status(fresh=True)
        self.assertEqual((st["bandwidth"]["spec_gbs"], st["bandwidth"]["source"]), (300, "site config"))
        self.assertEqual(st["bandwidth"]["effective_gbs"], round(220 * 300 / 273, 1))


class PageTypesAndSessionTests(unittest.TestCase):
    """app.py serves the page's files with fixed types (a type read from the Windows registry, with nosniff, can
    blank the page), and its session and status carry the box's names and the memory views."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="swapper-page-"))
        cls.port = free_port()
        env = {**os.environ, "SWAPPER_DEMO": "1", "SWAPPER_DEMO_HTTP": "1", "SWAPPER_BIND": "127.0.0.1",
               "SWAPPER_PORT": str(cls.port), "SWAPPER_CONF": str(cls.tmp / "conf"),
               "SWAPPER_STATE": str(cls.tmp / "state"), "SWAPPER_EDITION": "linux"}
        env.pop("SWAPPER_DEMO_PLATFORM", None)
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "swapper" / "app.py")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = f"http://127.0.0.1:{cls.port}"
        for _ in range(150):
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

    def get(self, path, cookie=None):
        req = urllib.request.Request(self.base + path, headers={"Cookie": cookie} if cookie else {})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.headers, r.read()

    def test_the_page_files_go_out_with_fixed_types(self):
        for path, ctype in (("/", "text/html; charset=utf-8"), ("/static/app.js", "text/javascript; charset=utf-8"),
                            ("/static/app.css", "text/css; charset=utf-8")):
            headers, body = self.get(path)
            self.assertEqual(headers["Content-Type"], ctype, path)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertTrue(body)

    def test_the_types_are_a_fixed_map_not_the_systems(self):
        src = (ROOT / "swapper" / "app.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        static = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_static")
        self.assertNotIn("mimetypes", ast.get_source_segment(src, static))
        types = next(ast.literal_eval(n.value) for n in tree.body
                     if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "STATIC_TYPES")
        self.assertEqual({k: types[k] for k in (".html", ".js", ".css", ".svg", ".png", ".ico", ".webmanifest",
                                                ".json", ".woff2")},
                         {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml",
                          ".png": "image/png", ".ico": "image/x-icon", ".webmanifest": "application/manifest+json",
                          ".json": "application/json", ".woff2": "font/woff2"})

    def test_the_session_names_the_box_and_the_status_has_the_views(self):
        _, raw = self.get("/api/session")
        s = json.loads(raw)
        self.assertEqual((s["platform"], s["platform_label"], s["platform_short"]),
                         ("nvidia-gb10", "DGX Spark (NVIDIA GB10)", "DGX Spark"))
        req = urllib.request.Request(self.base + "/api/login", data=json.dumps({"username": "admin",
                                                                                "password": "admin"}).encode(),
                                     headers={"X-Swapper": "1", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            cookie = r.headers["Set-Cookie"].split(";", 1)[0]
        _, raw = self.get("/api/status", cookie)
        st = json.loads(raw)
        self.assertEqual((st["bandwidth"]["spec_gbs"], st["bandwidth"]["effective_gbs"]), (273, 220))
        use = st["memory_use"]
        # the demo's memory is what it runs and the system's share, so the bar adds up without scaling anything down
        self.assertEqual((use["total_gib"], use["available_gib"]), (st["memory"]["total"], st["memory"]["available"]))
        self.assertEqual(use["total_gib"], 128.0)
        self.assertFalse(use["capped"])
        self.assertEqual(use["parts"][0]["kind"], "chat")
        self.assertEqual(use["parts"][0]["key"], st["active"])
        self.assertEqual(use["parts"][-1]["kind"], "other")
        self.assertAlmostEqual(use["parts"][-1]["gib"], engine_mod.DEMO_SYSTEM_GIB, delta=0.1 + 1e-9)
        self.assertTrue(all("memory" in m and "speed" in m for m in st["models"].values()))


class PageThemeTests(unittest.TestCase):
    """The page's themes: one block of custom properties each in app.css, listed in app.js's THEMES. Evergreen's dark
    colours are written twice there (for a dark system, and for "Evergreen dark": CSS can't share one block between a
    media query and a selector), so the two copies must not drift apart; and a terminal theme sets every property, so
    none of them falls back to Evergreen's light values."""

    @classmethod
    def setUpClass(cls):
        web = ROOT / "swapper" / "web"
        cls.css = re.sub(r"/\*.*?\*/", "", (web / "app.css").read_text(encoding="utf-8"), flags=re.S)
        cls.js = (web / "app.js").read_text(encoding="utf-8")

    def props(self, selector):
        """The custom properties of the rule `selector` (a regex) opens, whitespace evened out."""
        m = re.search(selector + r"\s*\{([^{}]*)\}", self.css)
        self.assertIsNotNone(m, selector)
        return {k: " ".join(v.split()) for k, v in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", m.group(1))}

    def test_evergreen_dark_is_the_same_on_a_dark_system_and_when_chosen(self):
        system = self.props(r'@media \(prefers-color-scheme: dark\)\s*\{\s*'
                            r':root:not\(\[data-theme\]\), \[data-theme="evergreen"\]')
        chosen = self.props(r'(?m)^\[data-theme="evergreen-dark"\]')
        self.assertGreater(len(system), 20)
        self.assertEqual(chosen, system, "app.css's two copies of Evergreen's dark colours differ")
        self.assertRegex(self.css, r'(?m)^\[data-theme="evergreen-dark"\]\s*\{\s*color-scheme: dark;')

    def test_every_theme_is_listed_and_every_terminal_theme_sets_every_property(self):
        base = self.props(r'(?m)^:root, \[data-theme\^="evergreen"\]')
        own = dict(re.findall(r'(?m)^\[data-theme="([a-z-]+)"\]\s*\{([^{}]*)\}', self.css))
        listed = re.findall(r'\{ id: "([a-z-]+)", name: "', re.search(r"const THEMES = \[(.*?)\];", self.js, re.S)[1])
        self.assertEqual(listed[0], "evergreen", "the default comes first")
        self.assertEqual(set(listed), {"evergreen", *own}, "app.js's THEMES against app.css's theme blocks")
        terminal = [t for t in own if not t.startswith("evergreen")]
        self.assertGreaterEqual(len(terminal), 4)
        for tid in terminal:
            self.assertEqual(set(base) - set(re.findall(r"(--[\w-]+)\s*:", own[tid])), set(), tid)


class OptionsRowNeedsTests(LinuxEdition):
    """Each window and build the Options dialog lists says what the card needs to start with it ("need_gib"), its
    other choices staying as they are, so the dialog can show what each one adds to the memory it needs now."""

    def test_each_window_and_build_has_its_own_need(self):
        eng = self.make(catalog=memcatalog())
        s = eng.model_summary("memtest", eng.models["memtest"], False, False, None, {})
        self.assertEqual({c["label"]: c["need_gib"] for c in s["contexts"]}, {"128K": 36.0, "256K": 39.0, "1M": 55.0})
        self.assertEqual({b["name"]: b["need_gib"] for b in s["builds"]}, {"q5": 36.0, "q8": 49.0})
        self.assertEqual(s["memory"]["need_gib"], 36.0, "the chosen window and build need what the strip shows")
        # with the 8-bit build at 1M, the other rows are worked out from those choices
        m = eng.preview("memtest", 1048576, {"mtp": True}, build="q8")
        s = eng.model_summary("memtest", m, False, False, None, {})
        self.assertEqual({c["label"]: c["need_gib"] for c in s["contexts"]}, {"128K": 49.0, "256K": 52.0, "1M": 68.0})
        self.assertEqual({b["name"]: b["need_gib"] for b in s["builds"]}, {"q5": 55.0, "q8": 68.0})
        self.assertEqual(s["memory"]["need_gib"], 68.0)

    def test_on_a_spark_the_free_memory_gate_counts(self):
        eng = self.make("nvidia-gb10", catalog=memcatalog())
        s = eng.model_summary("memtest", eng.models["memtest"], False, False, None, {})
        self.assertEqual([c["need_gib"] for c in s["contexts"]], [50.0, 53.0, 69.0])
        self.assertEqual({b["name"]: b["need_gib"] for b in s["builds"]}, {"q5": 50.0, "q8": 66.0})

    def test_the_needs_follow_the_choices_saved(self):
        eng = self.make(catalog=memcatalog())
        eng.model_summary("memtest", eng.models["memtest"], False, False, None, {})
        eng._choose("memtest", tokens=262144, build="q8")
        s = eng.model_summary("memtest", eng.models["memtest"], False, False, None, {})
        self.assertEqual({c["label"]: c["need_gib"] for c in s["contexts"]}, {"128K": 49.0, "256K": 52.0, "1M": 68.0})
        self.assertEqual(s["memory"]["need_gib"], 52.0)

    def test_a_card_without_choices_is_unchanged(self):
        eng = self.make(catalog=memcatalog())
        p = eng.model_summary("plaintest", eng.models["plaintest"], False, False, None, {})
        self.assertEqual((p["contexts"], p["builds"]), (None, None))

    def test_a_need_that_cant_be_worked_out_is_left_out(self):
        eng = self.make(catalog=memcatalog())
        with mock.patch.object(memplan, "gate", side_effect=ValueError("broken")):
            s = eng.model_summary("memtest", eng.models["memtest"], False, False, None, {})
        self.assertTrue(s["contexts"] and s["builds"])
        self.assertFalse([r for r in s["contexts"] + s["builds"] if "need_gib" in r])
        s = eng.model_summary("memtest", eng.models["memtest"], False, False, None, {})
        self.assertEqual([c["need_gib"] for c in s["contexts"]], [36.0, 39.0, 55.0], "and it's tried again")

    def test_every_catalog_card_has_a_need_for_each_row(self):
        for platform in ("amd-strix-halo", "nvidia-gb10"):
            eng = self.make(platform)
            with self.quiet(eng):
                models = eng.status(fresh=True)["models"]
            rows = 0
            for key, s in models.items():
                for row in (s["contexts"] or []) + (s["builds"] or []):
                    rows += 1
                    self.assertIsInstance(row.get("need_gib"), float, msg=(platform, key, row))
                    if row.get("chosen") or row.get("tokens") == s["context"]:     # the choice made now
                        self.assertEqual(row["need_gib"], s["memory"]["need_gib"], msg=(platform, key, row))
            self.assertGreater(rows, 0, platform)


class MemoryHeldTests(LinuxEdition):
    """The memory bar counts what each tenant holds (llama.cpp what it loads, an engine that reserves its memory up
    front its start gate), and its parts and what's free add up to the box's memory: tenants that come to more than
    is in use are scaled down to fit, and marked. A card whose KV figure is one chat, under an engine that reserves a
    pool for many chats, says so in its memory strip. The demo's memory is what its tenants leave of its box, so its
    bar adds up the same way, and its room checks see what runs."""

    ONE_CHAT = {"tf27b", "tfflash", "bolt", "nemotron", "laguna", "flash", "deepseek", "glm53", "youngai"}
    HELD = ("weights", "kv", "state", "mmproj", "draft")

    def status_serving(self, platform: str, key: str, total: float, available: float) -> dict:
        """The status while catalog card `key` serves at its window, with this much memory and nothing else running."""
        eng = self.make(platform)
        m = eng.models[key]
        with self.quiet(eng, served={"id": m["served_id"], "context": m["context"]},
                        mem={"total": total, "available": available, "free": 5.0}):
            return eng.status(fresh=True)

    def adds_up(self, use: dict):
        """The parts, "other" last and none below 0, and what's free come to the total (within the parts' rounding)."""
        self.assertEqual(use["parts"][-1]["kind"], "other", use)
        self.assertTrue(all(p["gib"] >= 0 for p in use["parts"]), use)
        self.assertAlmostEqual(sum(p["gib"] for p in use["parts"]) + use["available_gib"], use["total_gib"],
                               delta=0.05 + 1e-9, msg=use)
        self.assertEqual(use["capped"], any(p.get("capped") for p in use["parts"]), use)

    def test_llama_cpp_counts_what_it_loads_not_its_start_gate(self):
        # the DGX Spark's Qwen4 and Ripple run llama.cpp's server in a container, a Strix Halo's cards as units
        for platform, key, total, available in (("nvidia-gb10", "qwen4", 121.0, 84.0),
                                                ("nvidia-gb10", "ripple", 121.0, 70.0),
                                                ("amd-strix-halo", "haloqwen4", 128.0, 70.0)):
            st = self.status_serving(platform, key, total, available)
            plan, use = st["models"][key]["memory"], st["memory_use"]
            held = sum(p["gib"] for p in plan["parts"] if p["part"] in self.HELD)
            self.assertEqual([(p["kind"], p["key"]) for p in use["parts"]], [("chat", key), ("other", "other")])
            self.assertEqual(use["parts"][0]["gib"], round(held + 1.5, 1), f"{key}: its parts and compute buffers")
            self.assertLess(use["parts"][0]["gib"], plan["need_gib"], key)
            self.assertFalse(use["capped"], key)
            self.adds_up(use)

    def test_an_engine_that_reserves_its_memory_counts_its_start_gate(self):
        # SGLang's, vLLM's and TensorFold's pools are taken when they start: what they hold is their gate
        st = self.status_serving("nvidia-gb10", "nemotron", 121.0, 15.0)
        need = st["models"]["nemotron"]["memory"]["need_gib"]
        self.assertEqual([(p["kind"], p["gib"]) for p in st["memory_use"]["parts"]],
                         [("chat", need), ("other", round(106.0 - need, 1))])
        self.adds_up(st["memory_use"])

    def test_tenants_over_what_is_in_use_are_scaled_to_fit_and_marked(self):
        # a gate is the most an engine takes, and one still loading holds less: 80 GiB are in use here
        st = self.status_serving("nvidia-gb10", "qwen4vllm", 121.0, 41.0)
        use = st["memory_use"]
        self.assertGreater(st["models"]["qwen4vllm"]["memory"]["need_gib"], 80.0)
        self.assertEqual([(p["kind"], p["gib"], p.get("capped")) for p in use["parts"]],
                         [("chat", 80.0, True), ("other", 0.0, None)])
        self.assertTrue(use["capped"])
        self.adds_up(use)

    def test_the_parts_and_whats_free_always_add_up(self):
        magpie = {"kind": "nim", "role": "speak", "title": "NVIDIA Magpie", "need_gib": 18,
                  "platforms": ["amd-strix-halo"], "port": 8895, "container": "swapper-voice-magpie"}
        eng = self.make(catalog=memcatalog(magpie=magpie))
        eng.images = mock.Mock(**{"memory_parts.return_value": [
            {"kind": "image", "key": "halo-z-image", "label": "Z-Image Turbo", "gib": 15.33}]})
        speak = {"key": "magpie", "kind": "riva-tts", "title": "NVIDIA Magpie", "state": "ready", "ready": True}
        figures = [30.1, 18.0, 16.0, 15.3]                      # the chat model, the voice, pictures, the image server
        for total, available, capped in ((128.0, 30.0, False), (128.0, 48.6, False), (128.0, 48.7, True),
                                         (128.0, 97.4, True), (128.0, 128.0, True), (121.74, 3.33, False),
                                         (121.74, 60.05, True), (121.0, 0.0, False), (121.0, 125.0, True)):
            what = (total, available)
            with self.quiet(eng, served={"id": "memtest", "context": 131072},
                            mem={"total": total, "available": available}), \
                    mock.patch.object(eng.voice, "for_vision", return_value={"speak": speak, "hear": {"key": None}}), \
                    mock.patch.object(eng, "pictures_running", return_value=True):
                use = eng.status(fresh=True)["memory_use"]
            self.assertEqual([p["kind"] for p in use["parts"]], ["chat", "voice", "pictures", "image", "other"], what)
            tenants = [p["gib"] for p in use["parts"][:-1]]
            used = max(0.0, total - available)
            self.assertAlmostEqual(sum(tenants) + use["parts"][-1]["gib"], used, delta=0.05 + 1e-9, msg=what)
            self.assertEqual(use["capped"], capped, what)
            if capped:
                # in proportion to their figures, in whole tenths, with nothing left for "other"
                self.assertEqual(use["parts"][-1]["gib"], 0.0, what)
                for gib, figure in zip(tenants, figures):
                    self.assertAlmostEqual(gib, figure * used / sum(figures), delta=0.1 + 1e-9, msg=what)
            else:
                self.assertEqual(tenants, figures, what)
            if available <= total:
                self.adds_up(use)

    def test_pictures_count_what_comfyui_holds_and_start_with_room_to_spare(self):
        self.assertEqual((engine_mod.PICTURES_HOLD_GIB, engine_mod.PICTURES_NEED_GIB), (16, 22))
        eng = self.make(catalog=memcatalog(), openclaw=dict(site()["openclaw"], home=str(self.tmp / "empty")))
        with self.quiet(eng, mem={"total": 128.0, "available": 100.0}), \
                mock.patch.object(eng, "pictures_running", return_value=True):
            use = eng.status(fresh=True)["memory_use"]
        self.assertEqual([(p["kind"], p["gib"]) for p in use["parts"]], [("pictures", 16.0), ("other", 12.0)])
        with mock.patch.object(eng, "status", return_value={"active": None, "models": {}, "memory": {"available": 20}}):
            ps = eng.pictures_status()
        self.assertEqual((ps["need_gib"], next(c["ok"] for c in ps["checks"] if c["key"] == "memory")), (22, False),
                         "ComfyUI starts with 22 GiB free, as before")

    def demo(self, platform: str) -> Engine:
        """An engine in the demo (SWAPPER_DEMO=1) on `platform`, made in this process, for the rest of the test."""
        for p in (mock.patch.dict(os.environ, {"SWAPPER_DEMO_PLATFORM": platform}),
                  mock.patch.object(engine_mod, "DEMO", True),
                  mock.patch.object(engine_mod, "sh", return_value=(1, "")),
                  mock.patch.object(engine_mod, "port_open", return_value=False)):
            p.start()
            self.addCleanup(p.stop)
        eng = self.make(platform)
        self.assertEqual(eng.platform, platform)
        return eng

    def demo_adds_up(self, platform: str):
        """The demo's memory bar on `platform` adds up as a box's does: its memory is what the chat model and the
        picture model beside it hold and the system's share, so nothing is scaled down to fit."""
        eng = self.demo(platform)
        st = eng.status(fresh=True)
        use, mem = st["memory_use"], st["memory"]
        self.assertEqual((use["total_gib"], use["available_gib"]), (mem["total"], mem["available"]))
        self.assertEqual(mem["total"], engine_mod.DEMO_TOTAL_GIB)
        self.assertTrue(0 < mem["free"] <= mem["available"], mem)
        picture = eng.images.status()["running"]
        self.assertTrue(picture, "the demo runs a picture model")
        self.assertEqual([(p["kind"], p["key"]) for p in use["parts"]],
                         [("chat", st["active"]), ("image", picture), ("other", "other")])
        self.assertFalse(use["capped"])
        self.assertAlmostEqual(use["parts"][-1]["gib"], engine_mod.DEMO_SYSTEM_GIB, delta=0.1 + 1e-9)
        held = sum(p["gib"] for p in use["parts"][:-1])
        self.assertAlmostEqual(mem["available"], mem["total"] - held - engine_mod.DEMO_SYSTEM_GIB, delta=0.1 + 1e-9)
        self.adds_up(use)

    def test_the_demo_adds_up_on_a_spark(self):
        self.demo_adds_up("nvidia-gb10")

    def test_the_demo_adds_up_on_a_strix_halo(self):
        self.demo_adds_up("amd-strix-halo")

    def test_the_demos_memory_follows_what_it_runs(self):
        # On the Spark the chat model (its 90 GiB start gate) and the picture model leave too little for the voice
        # NIM; once the picture model stops there's room, and the voice then holds what the picture model would need.
        # Each start and stop shows at once, in the room checks as in the status, as a box's meminfo would.
        eng = self.demo("nvidia-gb10")
        st = eng.status(fresh=True)
        before = st["memory"]["available"]
        image = {p["kind"]: p for p in st["memory_use"]["parts"]}["image"]
        magpie = eng.voice.entries["magpie"]
        eng.voice._update(installed={"magpie": time.time()})
        self.assertLess(before, magpie["need_gib"] + 2)
        with self.assertRaisesRegex(voice_mod.VoiceError, "GiB free"):
            eng.voice.choose("speak", "magpie")
        eng.images.stop()
        self.assertAlmostEqual(voice_mod.meminfo(eng)["available"], before + image["gib"], delta=0.1 + 1e-9)
        eng.voice.choose("speak", "magpie")
        st = eng.status(fresh=True)
        self.assertEqual([p["kind"] for p in st["memory_use"]["parts"]], ["chat", "voice", "other"])
        self.assertAlmostEqual(st["memory"]["available"], before + image["gib"] - magpie["need_gib"], delta=0.1 + 1e-9)
        self.assertEqual(media_mod.meminfo(eng), st["memory"])
        with self.assertRaises(media_mod.MediaError) as cm:
            eng.images.start(image["key"])
        self.assertEqual(cm.exception.reason, "no_room")
        eng.voice.choose("speak", "kokoro")                     # Magpie stops: its memory goes back
        self.assertAlmostEqual(eng.status(fresh=True)["memory"]["available"], before + image["gib"],
                               delta=0.1 + 1e-9)

    def test_the_demos_room_checks_count_the_memory_its_status_shows(self):
        # the Images, Video and Voice tabs and /api/media see the status's figure; a video model started beside the
        # chat model (a Strix Halo has room for one) shows in all of them
        eng = self.demo("amd-strix-halo")
        video = min((k for k, e in eng.videos.entries.items() if e.get("mode") != "instead"),
                    key=lambda k: eng.videos.entries[k]["need_gib"])
        # stable-diffusion.cpp, which the Strix Halo's video models run on, is installed in the demo, as its
        # Provisioning tab says: nothing on the Images or Video tab asks for it
        self.assertTrue(eng.videos.sd_server())
        details = [c["detail"] or "" for c in eng.videos.status()["entries"]]
        self.assertFalse([d for d in details if "stable-diffusion.cpp isn't installed" in d], details)
        seen = []
        for running in ([], [video]):
            if running:
                eng.videos.start(video)
            st = eng.status(fresh=True)
            mem = st["memory"]
            self.assertEqual([p["key"] for p in st["memory_use"]["parts"] if p["kind"] == "video"], running)
            self.assertFalse(st["memory_use"]["capped"])
            self.assertEqual([media_mod.meminfo(eng), voice_mod.meminfo(eng), eng.voice.status()["memory"]], [mem] * 3)
            self.assertEqual([media_mod.overview(eng)["memory"]["available_gib"], eng.images.budget()["available"],
                              eng.videos.budget()["available"], eng.voice.room({"need_gib": 18})[1]],
                             [mem["available"]] * 4)
            seen.append((mem["available"], st["memory_use"]["parts"]))
        held = {p["kind"]: p["gib"] for p in seen[1][1]}["video"]
        self.assertAlmostEqual(seen[1][0], seen[0][0] - held, delta=0.1 + 1e-9)

    def test_the_demos_figure_never_asks_the_status(self):
        # The status is made from what the tabs report, and their room checks ask for the demo's memory: the figure
        # counts the tenants itself, never through status() or memory_use(), and no tenant's report asks for memory,
        # so nothing can go round in circles
        eng = self.demo("nvidia-gb10")
        mem = eng.status(fresh=True)["memory"]
        again = mock.Mock(side_effect=AssertionError("asked again"))
        with mock.patch.object(eng, "status", again), mock.patch.object(eng, "memory_use", again):
            with mock.patch.object(media_mod, "meminfo", again), mock.patch.object(voice_mod, "meminfo", again):
                self.assertEqual(eng.demo_memory(), mem)
                self.assertEqual(engine_mod.demo_meminfo(eng), mem)
            self.assertEqual(eng.images.budget()["available"], mem["available"])
            self.assertEqual(eng.voice.room({"need_gib": 18})[1], mem["available"])
        again.assert_not_called()       # each tenant's report swallows its errors: the mock counts the calls anyway

    def test_on_the_spark_demo_a_big_video_model_runs_instead_of_the_chat_model(self):
        # as on a real Spark, a video model doesn't fit beside the chat model and the picture model; it can run instead
        eng = self.demo("nvidia-gb10")
        free = eng.status(fresh=True)["memory"]["available"]
        key, e = min(((k, e) for k, e in eng.videos.entries.items() if e.get("mode") == "either"),
                     key=lambda ke: ke[1]["need_gib"])
        self.assertGreater(e["need_gib"] + media_mod.MARGIN_GIB, free)
        with self.assertRaises(media_mod.MediaError) as cm:
            eng.videos.start(key)
        self.assertEqual((cm.exception.reason, cm.exception.instead), ("no_room", True))
        self.assertIn(f"{free:.0f} GiB are free next to {eng.models[eng.status()['active']]['title']}",
                      str(cm.exception))
        job = eng.videos.begin_instead(key)
        for _ in range(200):
            if job.state != "running":
                break
            time.sleep(0.05)
        self.assertEqual(job.state, "done", job.error)
        st = eng.videos.status()
        self.assertEqual((st["running"], (st["instead"] or {}).get("key")), (key, key))
        # the chat model has made room for it (the demo's never stops; a box's does): the bar has the video model and
        # the system's share, and the rest is free
        st = eng.status(fresh=True)
        use = st["memory_use"]
        self.assertFalse(use["capped"], use)
        self.assertEqual([p["kind"] for p in use["parts"]], ["video", "other"])
        held = float(e.get("peak_gib") or e["need_gib"])
        self.assertAlmostEqual(use["available_gib"], engine_mod.DEMO_TOTAL_GIB - held - engine_mod.DEMO_SYSTEM_GIB,
                               delta=0.1 + 1e-9)
        self.assertEqual(st["memory"]["available"], use["available_gib"])

    def test_off_the_demo_the_memory_is_the_boxs(self):
        # a box's status, room checks and /api/media read its meminfo, and never the demo's figure
        eng = self.make("nvidia-gb10")
        box = {"total": 121.0, "available": 60.0, "free": 5.0}
        with self.quiet(eng, mem=box), \
                mock.patch.object(eng, "demo_memory", side_effect=AssertionError("the demo's memory on a box")):
            self.assertEqual(eng.status(fresh=True)["memory"], box)
            self.assertEqual([media_mod.meminfo(eng), voice_mod.meminfo(eng), media_mod.meminfo(), voice_mod.meminfo()],
                             [box] * 4)
            self.assertEqual(eng.images.budget()["available"], 60.0)
            self.assertEqual(media_mod.overview(eng)["memory"], {"available_gib": 60.0, "total_gib": 121.0})
            self.assertEqual(eng.voice.room({"need_gib": 18}), (True, 60.0))
        # in the demo, a caller without an engine still gets the fixed figure the demo had
        with mock.patch.object(engine_mod, "DEMO", True):
            self.assertEqual([media_mod.meminfo(), voice_mod.meminfo()],
                             [{"total": 128.0, "available": 97.4, "free": 41.2}] * 2)

    def test_fit_scales_whole_tenths_down_to_the_room(self):
        self.assertEqual(memplan.fit([233, 73], 400), [233, 73], "they fit: as they are")
        self.assertEqual(memplan.fit([900, 280], 306), [233, 73])
        for tenths, room in (([900, 280], 306), ([301, 180, 160, 153], 306), ([10, 10, 10], 20), ([7, 7, 6], 10),
                             ([1, 1, 1], 2), ([5, 0, 3], 4), ([5], 0), ([3, 4], -2), ([], 7), ([0, 0], 0)):
            out = memplan.fit(tenths, room)
            what = (tenths, room, out)
            self.assertEqual(sum(out), min(sum(tenths), max(room, 0)), what)
            self.assertTrue(all(0 <= o <= t for o, t in zip(out, tenths)), what)
            if sum(tenths) > room:
                self.assertTrue(all(abs(o - t * max(room, 0) / sum(tenths)) < 1 for o, t in zip(out, tenths)), what)

    def test_which_cards_llama_cpp_serves(self):
        models = CATALOG["models"]
        llama = {k for k, m in models.items() if memplan.llama_cpp(m)}
        self.assertEqual(llama, {k for k, m in models.items() if m["kind"] == "llamacpp"} | {"qwen4", "ripple", "deepseek1214", "medgemma2",
                                                                                              "mistral5nano", "hy41flash"},
                         "the Spark's Qwen4, Ripple, DeepSeek V4.1 Flash 1214, MedGemma 2, Mistral 5 Nano and Hy4.1 Flash run llama.cpp's server image")
        self.assertTrue(llama.isdisjoint(self.ONE_CHAT | {"qwen4vllm", "qwen4nvfp4", "ornith", "standard"}))
        # a llama.cpp cache mounted into another engine's container isn't llama.cpp
        self.assertFalse(memplan.llama_cpp({"kind": "docker", "docker_run": [
            "-v", "{{HOME}}/.cache/llama.cpp:/cache", "vllm/vllm-openai:v0.12.0"]}))
        self.assertTrue(memplan.llama_cpp({"kind": "docker", "docker_run": ["ghcr.io/ggml-org/llama.cpp:server-cuda"]}))
        self.assertFalse(memplan.llama_cpp(None))
        # without a figure for what it loads, a llama.cpp card counts its gate
        self.assertEqual(memplan.holds(memcard(), {"need_gib": 36.0, "parts": [{"part": "total", "gib": 36.0}]}), 36.0)
        self.assertIsNone(memplan.holds(memcard(), None))

    def test_a_kv_figure_for_one_chat_says_so(self):
        eng = self.make("nvidia-gb10")
        with self.quiet(eng):
            models = eng.status(fresh=True)["models"]
        plan, source = models["nemotron"]["memory"], CATALOG["models"]["nemotron"]["memory"]["source"]
        self.assertEqual((plan["kv_basis"], plan["source"]), ("one chat", source))
        # SGLang reserves its KV pool for many chats when it starts: one 1M chat is a small part of it
        self.assertEqual([(p["part"], p["label"]) for p in plan["parts"]],
                         [("weights", "Weights"), ("kv", "KV cache · 1M, one chat"), ("draft", "Drafter"),
                          ("engine", "Engine's KV pool for more chats, and headroom")])
        self.assertEqual((plan["need_gib"], round(sum(p["gib"] for p in plan["parts"]), 1)), (100.0, 100.0))
        # a pool whose size is known is the KV cache itself; llama.cpp holds a window for each chat
        self.assertEqual((models["qwen4vllm"]["memory"]["kv_basis"], models["qwen4"]["memory"]["kv_basis"]),
                         ("pool", "window"))
        self.assertEqual(models["qwen4"]["memory"]["parts"][-1]["label"], "Engine and headroom")

    def test_each_window_of_a_one_chat_card_says_so(self):
        eng = self.make("nvidia-gb10")
        for key in sorted(self.ONE_CHAT):
            for tokens in [c["tokens"] for c in eng.contexts_of(eng.models[key])] or [None]:
                m = eng.preview(key, tokens, {})
                plan = memplan.memory_plan(m, "nvidia-gb10", m["context"])
                what = (key, m["context"])
                parts = {p["part"]: p for p in plan["parts"]}
                self.assertEqual(plan["kv_basis"], "one chat", what)
                self.assertTrue(parts["kv"]["label"].endswith(", one chat"), what)
                self.assertEqual(parts["engine"]["label"], "Engine's KV pool for more chats, and headroom", what)
                self.assertFalse(plan["over"], what)
                self.assertAlmostEqual(sum(p["gib"] for p in plan["parts"]), plan["need_gib"], places=6, msg=what)

    def test_the_catalog_says_which_kv_figures_are_one_chat(self):
        # a card's source says when its KV figure is one full chat, and its memory says so: in the card and in each
        # build or window that gives its memory again
        one = re.compile(r"one full( \S+)? chat")
        cards = set()
        for key, m in CATALOG["models"].items():
            blocks = [("card", m.get("memory"))]
            blocks += [(f"variant {n}", (v.get("fields") or {}).get("memory"))
                       for n, v in (m.get("variants") or {}).items()]
            blocks += [(f"window {c.get('tokens')}", c.get("memory")) for c in m.get("contexts") or []]
            blocks += [(f"switch {s.get('name')}", s.get("memory")) for s in m.get("switches") or []]
            for where, mem in blocks:
                what = f"{key}, {where}"
                if not isinstance(mem, dict):
                    continue
                if "source" in mem:
                    self.assertEqual(mem.get("kv_basis") == "one chat", bool(one.search(mem["source"])), what)
                if "kv_basis" in mem:
                    cards.add(key)
                    self.assertEqual((mem["kv_basis"], mem.get("streams")), ("one chat", 1), what)
                    self.assertNotIn("kv_pool_tokens", mem, what)
                    self.assertFalse(memplan.llama_cpp(m), f"{what}: llama.cpp allocates a window for each chat")
        self.assertEqual(cards, self.ONE_CHAT)
