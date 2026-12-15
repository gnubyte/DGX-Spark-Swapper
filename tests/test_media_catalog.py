"""Checks for the catalog's "images" and "videos" sections (2026.12.8): the picture and video models Spark Swapper
runs as servers of their own, vLLM-Omni in docker on the DGX Spark and stable-diffusion.cpp's sd-server on Strix Halo
(Linux and the Windows edition).

They only read swapper/catalog.json: no network, no docker, no downloads.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import fetch  # noqa: E402
import hardware  # noqa: E402

CATALOG = json.loads((ROOT / "swapper" / "catalog.json").read_text(encoding="utf-8"))
SECTIONS = ("images", "videos")   # the Music tab's cards: tests/test_music_catalog.py
# Each kind runs on one platform: the vLLM-Omni image is for the Spark's GB10, sd-server's Vulkan build for Strix Halo.
KIND_PLATFORM = {"docker": hardware.NVIDIA_GB10, "sdcpp": hardware.AMD_STRIX_HALO}
MODES = {"beside", "instead", "either"}
# The section's own task comes first; editing or a first frame is an extra.
TASKS = {"images": ("text-to-image", {"text-to-image", "image-edit"}),
         "videos": ("text-to-video", {"text-to-video", "image-to-video"})}
VLLM_OMNI = "vllm/vllm-omni:v0.34.0"
SD_RELEASE = "master-1204-682da3a"
FIELDS = ("order", "platforms", "family", "title", "version_label", "engine", "tagline", "kind", "tasks", "served_id",
          "mode", "need_gib", "peak_gib", "start_timeout_s", "license", "perf", "defaults", "sizes", "experimental",
          "tested", "notes", "repo", "install")
KIND_FIELDS = {"docker": ("image", "docker_run", "health"), "sdcpp": ("files", "args", "gpu_gib")}
LICENSE_FIELDS = {"name", "url", "commercial", "gated", "ack", "notice"}
# The Swapper puts these on sd-server's command line itself: the port, the key and a writable output dir.
SD_OWN_FLAGS = {"--listen-ip", "--listen-port", "--api-key", "--output-dir"}
# The sd-server flags the cards use, each checked against stable-diffusion.cpp's guide for its model. Check a new one
# there before adding it here: hyphens and underscores both occur (--llm_vision).
SD_FLAGS = {"--diffusion-model", "--llm", "--llm_vision", "--vae", "--audio-vae", "--t5xxl", "--cfg-scale", "--steps",
            "--sampling-method", "--sigmas", "--flow-shift", "--rng", "--vae-tiling"}
# What the media code fills in when it starts a docker card ({{HOME}} comes from the site config, as for chat models).
DOCKER_PLACEHOLDERS = {"PORT", "SERVED_ID", "API_KEY", "HOME"}
PLACEHOLDER = re.compile(r"\{\{([^{}]*)\}\}")
FILE_REF = re.compile(r"\{\{FILE:(\d+)\}\}")
SIZE = re.compile(r"^[1-9]\d*x[1-9]\d*$")
SERVED_ID = re.compile(r"^[a-z0-9][a-z0-9.-]*$")
# need_gib must be free to start, so it covers what the server holds while it generates (peak_gib). A card that may
# start with less goes here, "section.key": why. None does yet.
NEED_BELOW_PEAK: dict[str, str] = {}


def entries(section: str | None = None):
    """(section, key, card) for every card; "_comment" isn't one."""
    for sec in (section,) if section else SECTIONS:
        for key, e in CATALOG[sec].items():
            if isinstance(e, dict):
                yield sec, key, e


def is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class MediaCatalogTests(unittest.TestCase):
    def test_the_sections_come_last_and_explain_themselves(self):
        # Appended after "profiles", so edits to "models" and "voices" never touch the same lines.
        self.assertEqual(list(CATALOG)[-4:], ["images", "videos", "music", "threed"])
        for sec in SECTIONS:
            self.assertEqual(next(iter(CATALOG[sec])), "_comment")
            self.assertTrue(CATALOG[sec]["_comment"].strip())
        self.assertIn("127.0.0.1:8898", CATALOG["images"]["_comment"])
        self.assertIn("127.0.0.1:8899", CATALOG["videos"]["_comment"])
        self.assertIn("Alibaba's recent HappyWan is closed/API-only; Wan 2.2 is its open model",
                      CATALOG["videos"]["_comment"])
        self.assertIn("LingBot", CATALOG["videos"]["_comment"])

    def test_the_release_cards_are_there(self):
        images = {k for _, k, _ in entries("images")}
        videos = {k for _, k, _ in entries("videos")}
        self.assertEqual({"z-image-turbo", "halo-z-image-turbo", "qwen-image-21-turbo", "halo-qwen-image-21-turbo",
                          "flux2-klein-4b", "halo-flux2-klein-4b", "halo-flux3-klein", "qwen-image-2512"} - images,
                         set())
        self.assertEqual({"wan22-ti2v-5b", "halo-wan22-ti2v-5b", "ltx-25", "halo-ltx-25", "minimax-h3",
                          "halo-minimax-h3", "halo-hyperflow-h3-flash", "halo-hunyuanvideo-15"} - videos, set())

    def test_every_card_has_the_fields_the_media_tab_shows(self):
        for sec, key, e in entries():
            with self.subTest(f"{sec}.{key}"):
                self.assertIn(e.get("kind"), KIND_PLATFORM)
                for f in FIELDS + KIND_FIELDS[e["kind"]]:
                    self.assertIn(f, e)
                for f in ("family", "title", "version_label", "engine", "tagline", "repo"):
                    self.assertIsInstance(e[f], str, f)
                    self.assertTrue(e[f].strip(), f)
                self.assertIs(type(e["order"]), int)
                self.assertRegex(e["served_id"], SERVED_ID)
                self.assertTrue(e["repo"].startswith("https://huggingface.co/"), e["repo"])
                self.assertIs(type(e["start_timeout_s"]), int)
                self.assertGreater(e["start_timeout_s"], 0)
                self.assertIsInstance(e["experimental"], bool)
                self.assertTrue(e["notes"] and all(isinstance(n, str) and n.strip() for n in e["notes"]))
                inst = e["install"]
                self.assertTrue(is_num(inst["size_gb"]) and inst["size_gb"] > 0)
                self.assertTrue(isinstance(inst["time"], str) and inst["time"].strip())
                # The engine line names the pinned engine the card was written for.
                self.assertIn("vLLM-Omni v0.34.0" if e["kind"] == "docker" else SD_RELEASE, e["engine"])

    def test_kind_platform_and_key_go_together(self):
        # Spark cards keep plain keys, Strix Halo ones start with "halo-". The Windows edition counts as Strix Halo,
        # so it gets every sdcpp card and no docker one.
        for sec, key, e in entries():
            with self.subTest(f"{sec}.{key}"):
                self.assertEqual(e["platforms"], [KIND_PLATFORM[e["kind"]]])
                self.assertEqual(key.startswith("halo-"), e["kind"] == "sdcpp")

    def test_docker_cards_are_published_on_loopback_only(self):
        for sec, key, e in entries():
            if e["kind"] != "docker":
                continue
            with self.subTest(f"{sec}.{key}"):
                args = e["docker_run"]
                self.assertTrue(all(isinstance(a, str) for a in args))
                self.assertEqual(e["image"], VLLM_OMNI)
                self.assertEqual(args.count(e["image"]), 1)
                cut = args.index(e["image"])
                opts, cmd = args[:cut], args[cut + 1:]
                # --host 0.0.0.0 inside the container is safe only because the one published port is on loopback;
                # host networking or -P would put the server on the network.
                for bad in ("--network", "--net", "-P", "--publish", "--publish-all"):
                    self.assertFalse(any(a == bad or a.startswith(bad + "=") for a in args), bad)
                self.assertEqual(opts.count("-p"), 1)
                publish = opts[opts.index("-p") + 1]
                self.assertRegex(publish, r"^127\.0\.0\.1:\{\{PORT\}\}:\d+$")
                self.assertEqual(opts[opts.index("--restart") + 1], "no", "the Swapper starts it, not docker")
                self.assertIn("HF_HUB_OFFLINE=1", opts)   # the weights are the installer's snapshot
                self.assertEqual(cmd[:2], ["vllm", "serve"])
                self.assertIn("--omni", cmd)
                self.assertEqual(cmd[cmd.index("--port") + 1], publish.rsplit(":", 1)[1])
                for flag, value in (("--api-key", "{{API_KEY}}"), ("--served-model-name", "{{SERVED_ID}}")):
                    self.assertEqual(cmd.count(flag), 1, flag)
                    self.assertEqual(cmd[cmd.index(flag) + 1], value)
                self.assertEqual(e["health"], "/health")

    def test_docker_cards_serve_the_snapshot_they_install(self):
        for sec, key, e in entries():
            if e["kind"] != "docker":
                continue
            with self.subTest(f"{sec}.{key}"):
                inst = e["install"]
                self.assertEqual(inst["requires"], ["docker"])
                pull, snap = inst["steps"]
                self.assertEqual(pull, {"do": "docker_pull", "image": e["image"]})
                self.assertEqual(snap["do"], "hf_snapshot")
                fetch.check_repo_id(snap["repo"])
                self.assertRegex(snap["revision"], fetch.COMMIT)
                self.assertEqual(e["repo"], "https://huggingface.co/" + snap["repo"])
                # The container mounts the box user's Hugging Face cache, where hf_snapshot downloads, and serves the
                # pinned snapshot's folder (or a folder in it, which the step must then download).
                args = e["docker_run"]
                self.assertIn("{{HOME}}/.cache/huggingface:/root/.cache/huggingface", args)
                path = args[args.index("serve") + 1]
                folder = ("/root/.cache/huggingface/hub/models--" + snap["repo"].replace("/", "--")
                          + "/snapshots/" + snap["revision"])
                self.assertTrue(path == folder or path.startswith(folder + "/"), path)
                sub = path[len(folder) + 1:]
                if sub:
                    self.assertNotIn("/", sub)
                    self.assertIn(f"{sub}/*", snap.get("include") or [])

    def test_sdcpp_cards_pass_each_pinned_file_once(self):
        for sec, key, e in entries():
            if e["kind"] != "sdcpp":
                continue
            with self.subTest(f"{sec}.{key}"):
                files, args = e["files"], e["args"]
                self.assertTrue(files)
                for f in files:
                    self.assertEqual(set(f), {"repo", "revision", "path"})
                    fetch.check_repo_id(f["repo"])
                    self.assertRegex(f["revision"], fetch.COMMIT, "pin a commit, not a branch")
                    p = PurePosixPath(f["path"])
                    self.assertFalse(p.is_absolute() or ".." in p.parts or "\\" in f["path"], f["path"])
                    self.assertIn(p.suffix, (".gguf", ".safetensors"))
                self.assertEqual(len({(f["repo"], f["path"]) for f in files}), len(files), "a file listed twice")
                self.assertTrue(all(isinstance(a, str) for a in args))
                used = sorted(int(n) for a in args for n in FILE_REF.findall(a))
                self.assertEqual(used, list(range(len(files))), "every file once, and no other")
                for a in args:
                    if FILE_REF.search(a):
                        self.assertRegex(a, r"^\{\{FILE:\d+\}\}$")   # a whole argument: the path may hold spaces
                flags = {a for a in args if a.startswith("-")}
                self.assertEqual(flags & SD_OWN_FLAGS, set(), "the Swapper adds these itself")
                # Weights stay on the GPU: on unified memory --offload-to-cpu saves nothing, and on the Windows
                # edition it would fill the memory Windows keeps for itself.
                self.assertNotIn("--offload-to-cpu", flags)
                self.assertEqual(flags - SD_FLAGS, set(), "check a new flag against stable-diffusion.cpp's docs")
                self.assertIn("sdcpp", e["install"]["requires"])
                self.assertEqual(e["install"]["steps"], [{"do": "hf_files"}])

    def test_each_repo_is_pinned_to_one_revision(self):
        # Engine.local_file() keeps a file under its repo and path, not its revision: two pins of one repo would
        # end up sharing one copy on disk.
        pins: dict[str, set] = {}
        for _, _, e in entries():
            for f in e.get("files") or []:
                pins.setdefault(f["repo"], set()).add(f["revision"])
        self.assertEqual({r: v for r, v in pins.items() if len(v) > 1}, {})

    def test_licenses_say_what_the_install_will_ask(self):
        for sec, key, e in entries():
            with self.subTest(f"{sec}.{key}"):
                lic = e["license"]
                self.assertEqual(set(lic), LICENSE_FIELDS)
                self.assertTrue(lic["name"].strip())
                self.assertTrue(lic["url"].startswith("https://"), lic["url"])
                for f in ("commercial", "gated", "ack"):
                    self.assertIsInstance(lic[f], bool, f)
                notice = lic["notice"]
                self.assertTrue(notice is None or (isinstance(notice, str) and notice.strip()))
                if lic["ack"] or lic["gated"] or not lic["commercial"]:
                    self.assertTrue(notice, "the card must say why")
                if not lic["commercial"]:
                    self.assertIn("non-commercial", f"{e['tagline']} {notice}".lower())
                if lic["gated"]:
                    self.assertIn("token", notice)   # the download uses the Hugging Face token from Settings

    def test_minimax_h3_and_hunyuanvideo_ask_for_their_license(self):
        # Neither license covers every country, so the install asks for it to be accepted and the notice names
        # where it doesn't apply.
        h3 = [(k, e) for _, k, e in entries() if e["family"] == "minimax-h3"]
        hunyuan = [(k, e) for _, k, e in entries() if e["family"].startswith("hunyuanvideo")]
        self.assertGreaterEqual(len(h3), 3)   # the Spark's full H3, the Strix Halo GGUF and HyperFlow H3 Flash
        self.assertTrue(hunyuan)
        cases = [(k, e, ("USA", "EU", "UK", "South Korea")) for k, e in h3]
        cases += [(k, e, ("EU", "UK", "South Korea")) for k, e in hunyuan]
        for key, e, places in cases:
            with self.subTest(key):
                self.assertIs(e["license"]["ack"], True)
                for place in places:
                    self.assertIn(place, e["license"]["notice"])

    def test_memory_and_mode(self):
        for sec, key, e in entries():
            with self.subTest(f"{sec}.{key}"):
                self.assertIn(e["mode"], MODES)
                need, peak = e["need_gib"], e["peak_gib"]
                self.assertTrue(is_num(need) and is_num(peak) and peak > 0)
                if need < peak:
                    self.assertIn(f"{sec}.{key}", NEED_BELOW_PEAK, "need_gib is below peak_gib: say why there")
                if e["kind"] == "sdcpp":
                    # Every weight stays on the GPU, so its budget covers the peak.
                    gpu = e["gpu_gib"]
                    self.assertTrue(is_num(gpu) and peak <= gpu <= need, (peak, gpu, need))

    def test_nothing_has_run_on_our_hardware_yet(self):
        for sec, key, e in entries():
            self.assertIs(e["tested"], False, f"{sec}.{key}")

    def test_tasks_sizes_defaults_and_speed(self):
        for sec, key, e in entries():
            with self.subTest(f"{sec}.{key}"):
                first, allowed = TASKS[sec]
                tasks = e["tasks"]
                self.assertEqual(tasks[0], first)
                self.assertEqual(set(tasks) - allowed, set())
                self.assertEqual(len(tasks), len(set(tasks)))
                sizes = e["sizes"]
                self.assertTrue(sizes and all(isinstance(s, str) and SIZE.match(s) for s in sizes), sizes)
                self.assertEqual(len(sizes), len(set(sizes)))
                d = e["defaults"]
                self.assertIn(d["size"], sizes)
                for f in ("steps", "frames", "fps"):
                    if f in d:
                        self.assertIs(type(d[f]), int, f)
                        self.assertGreater(d[f], 0, f)
                if "cfg_scale" in d:
                    self.assertTrue(is_num(d["cfg_scale"]) and d["cfg_scale"] >= 0)
                if "request" in d:
                    self.assertIsInstance(d["request"], dict)
                    # sent with vLLM-Omni's /v1/videos form; sd-server's requests don't read it
                    self.assertEqual((sec, e["kind"]), ("videos", "docker"), "only vLLM-Omni video cards send it")
                if sec == "videos":
                    for f in ("seconds", "fps", "frames"):
                        self.assertIn(f, d)
                    self.assertTrue(is_num(d["seconds"]) and d["seconds"] > 0)
                    # The page shows seconds; the server is asked for frames. They must tell the same story.
                    self.assertLessEqual(abs(d["frames"] - d["seconds"] * d["fps"]), d["fps"] / 2)
                perf = e["perf"]
                self.assertEqual(set(perf), {"seconds", "at", "estimate", "source"})
                self.assertIsInstance(perf["estimate"], bool)
                self.assertTrue(perf["at"].strip() and perf["source"].strip())
                if perf["seconds"] is None:
                    self.assertIs(perf["estimate"], True, "no figure is not a measurement")
                else:
                    self.assertTrue(is_num(perf["seconds"]) and perf["seconds"] > 0)

    def test_served_ids_and_order_are_unique_per_platform(self):
        for sec in SECTIONS:
            for platform in KIND_PLATFORM.values():
                cards = [e for _, _, e in entries(sec) if platform in e["platforms"]]
                ids = [e["served_id"] for e in cards]
                self.assertEqual(len(ids), len(set(ids)), f"{sec} on {platform}: two cards share a served_id")
                orders = [e["order"] for e in cards]
                self.assertEqual(len(orders), len(set(orders)), f"{sec} on {platform}: two cards share an order")

    def test_placeholders_are_the_ones_the_media_code_fills(self):
        for sec, key, e in entries():
            with self.subTest(f"{sec}.{key}"):
                line = "docker_run" if e["kind"] == "docker" else "args"
                found = set(PLACEHOLDER.findall(json.dumps(e[line])))
                if e["kind"] == "docker":
                    self.assertEqual(found, DOCKER_PLACEHOLDERS)
                else:
                    self.assertTrue(found and all(re.fullmatch(r"FILE:\d+", p) for p in found), found)
                rest = {k: v for k, v in e.items() if k != line}
                self.assertEqual(PLACEHOLDER.findall(json.dumps(rest)), [], "placeholders belong on the command line")

    def test_recipe_details_that_are_easy_to_lose(self):
        images, videos = CATALOG["images"], CATALOG["videos"]
        # The Turbo carries its own 8-step schedule: vLLM-Omni must not be sent num_inference_steps.
        self.assertNotIn("steps", images["qwen-image-21-turbo"]["defaults"])
        h3 = videos["minimax-h3"]
        self.assertEqual(h3["mode"], "instead", "the full H3 takes the whole Spark")
        self.assertGreaterEqual(h3["need_gib"], 100)
        args = h3["docker_run"]
        self.assertEqual(args[args.index("--quantization") + 1], "fp8", "a BF16 partition doesn't fit on a Spark")
        self.assertIn("--vae-use-tiling", args)
        self.assertEqual(h3["defaults"]["request"]["extra_params"]["task"], "t2va")
        # vLLM-Omni's docs show no first-frame (FL2VA) request for H3: the task and the field for the frame
        self.assertEqual(h3["tasks"], ["text-to-video"], "no video from a picture until that request is documented")
        # HyperFlow H3 Flash uses H3's VAEs and text encoder: the same pins, so they download once for both.
        def besides_the_transformer(e):
            return {(f["repo"], f["revision"], f["path"]) for f in e["files"][1:]}
        self.assertEqual(besides_the_transformer(videos["halo-hyperflow-h3-flash"]),
                         besides_the_transformer(videos["halo-minimax-h3"]))


if __name__ == "__main__":
    unittest.main()
