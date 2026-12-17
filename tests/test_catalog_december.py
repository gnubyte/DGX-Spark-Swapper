"""Tests for the December catalog (2026.12.8): the Ripple 65B cards on the DGX Spark and the Strix Halo, the pinned
Qwen3.8 Flash Next download on the Strix Halo, the memory and speed figures every chat card gives the page, and the
two new voices.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import itertools
import json
import os
import re
import shutil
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
import voice as voice_mod  # noqa: E402
import winplat  # noqa: E402
from engine import Engine, Job, SwapFailed  # noqa: E402
from installer import Installer  # noqa: E402

CATALOG_PATH = ROOT / "swapper" / "catalog.json"
CATALOG = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
MODELS = {k: m for k, m in CATALOG["models"].items() if isinstance(m, dict)}
VOICES = {k: v for k, v in CATALOG["voices"].items() if isinstance(v, dict)}
PLATFORMS = ("nvidia-gb10", "amd-strix-halo")
GIB = 1024 ** 3

RIPPLE_REPO = "AtomicChat/Ripple-65B-Preview-GGUF"
RIPPLE_REV = "df550a7178a87bbfb6ee2bdbd37603c553d536ee"
DRAFT_REPO = "Beinsezii/Ripple-65B-Preview-DFlash2-GGUF"
DRAFT_REV = "de43be00d552bbb603955c37fe6d378f2c59abe9"
DRAFT_FILE = "Ripple-65B-Preview-DFlash2-Q8_0.gguf"
DFLASH2_SINCE = 12416             # the first llama.cpp build with DFlash2 drafts (--spec-type draft-dflash2)
HALOFLASH_REV = "766911a6b7369840a91dbcd95f9f997acaab6cd6"
RIPPLE_WINDOWS = ((32768, -6), (131072, 0), (262144, 9))   # tokens, and GiB the window adds to the 128K gates
SAMPLING = ["--temp", "1.0", "--top-p", "0.95", "--top-k", "0", "--min-p", "0.0"]   # Ricursive's generation_config
DRAFT_FLAGS = {"-md", "--spec-type", "--spec-draft-n-max", "-ngld", "--fit"}
# What llama-server --help says about drafts: a build that has them, and one that has none.
HELP_WITH_DRAFTS = "usage: llama-server [options]\n--spec-type TYPE  (none, draft, eagle3, draft-mtp, draft-dflash2)\n"
HELP_WITHOUT = "usage: llama-server [options]\n"
DISK = types.SimpleNamespace(total=2 * 10**12, used=10**11, free=19 * 10**11)


def site(tmp: Path) -> dict:
    return {"api_port": 8888, "api_key": "sk-test", "nginx_port": 11443, "public_host": "127.0.0.1",
            "runtime_dir": str(tmp / "runtime"),
            "openclaw": {"user": "pat", "home": "/home/pat", "bin": "/usr/bin/openclaw",
                         "unit": "openclaw-gateway.service", "gateway_port": 18789},
            "models": {}}


def command_lines(m: dict):
    """Every list of command-line arguments a card holds: its own, its slots', its windows', its switches' and its
    builds'."""
    for field in ("docker_run", "args", "spec_args"):
        if isinstance(m.get(field), list):
            yield m[field]
    yield from (m.get("arg_slots") or {}).values()
    for c in m.get("contexts") or []:
        yield from (c.get("args") or {}).values()
    for s in m.get("switches") or []:
        for field in ("on_args", "off_args"):
            yield from (s.get(field) or {}).values()
    for v in (m.get("variants") or {}).values():
        yield from command_lines(v.get("fields") or {})


def effective(eng: Engine, key: str, tokens, switches: dict, build) -> tuple[dict, dict, dict]:
    """Card `key` as the engine would serve it with these choices, and the memory and speed figures that go with them:
    the build's (and a window's own variant's) over the card's, then the window's and those of each switch that is
    on. A build carries whole objects, so this holds whether the engine merges them shallowly or key by key."""
    m = eng.preview(key, tokens, switches, build=build)
    memory = dict(m.get("memory") or {})
    speed = dict(m.get("speed_model") or {})
    on = m.get("switches_on") or {}
    window = eng.context_profile(m, m.get("context")) or {}
    for layer in [window] + [s for s in eng.switches_of(m) if on.get(s["name"])]:
        memory.update(layer.get("memory") or {})
        speed.update(layer.get("speed_model") or {})
    return m, memory, speed


def known_parts(memory: dict, tokens: int) -> dict:
    """GiB of each part a card's memory figures name; the rest of its gate is the engine itself and headroom. The KV
    cache is the engine's reserved pool where it reserves one, else the window for each stream."""
    streams = memory.get("streams") or 1
    chats = 1 if memory.get("kv_shared") else streams     # llama.cpp's --kv-unified: the chats share one window
    kv_tokens = memory.get("kv_pool_tokens") or tokens * chats
    return {"weights": memory["weights_gib"], "mmproj": memory.get("mmproj_gib") or 0,
            "draft": memory.get("draft_gib") or 0, "kv": kv_tokens * memory["kv_bytes_per_token"] / GIB,
            "state": memory["state_mib"] * streams / 1024}


def start_gate(m: dict, platform: str) -> float:
    """What a card needs before it starts: GPU memory for llama.cpp on a Strix Halo, else free memory."""
    return m["gpu_gib"] if platform == "amd-strix-halo" and m["kind"] == "llamacpp" else m["min_free_gib"]


def is_number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


class Box(unittest.TestCase):
    """An engine on a temporary state dir: the Linux edition on a DGX Spark or a Strix Halo, or the Windows edition.
    The platform is set, never detected, so the PC the tests run on doesn't matter."""

    def make(self, platform: str, windows: bool = False) -> Engine:
        tmp = Path(tempfile.mkdtemp(prefix="swapper-dec-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        was, before = winplat.IS_WINDOWS, os.environ.get("SWAPPER_PLATFORM")
        self.addCleanup(setattr, winplat, "IS_WINDOWS", was)
        self.addCleanup(lambda: os.environ.pop("SWAPPER_PLATFORM", None) if before is None
                        else os.environ.__setitem__("SWAPPER_PLATFORM", before))
        winplat.IS_WINDOWS = windows
        os.environ["SWAPPER_PLATFORM"] = platform
        cfg = tmp / "models.json"
        cfg.write_text(json.dumps(site(tmp)))
        return Engine(cfg, tmp / "state", catalog_path=CATALOG_PATH, conf_dir=tmp)

    @staticmethod
    def llama(eng: Engine, tag: str) -> Path:
        """A llama.cpp build in the runtime dir (a file standing in for llama-server), as the installed one."""
        exe = eng.runtime_dir / "llama.cpp" / tag / ("llama-server.exe" if eng.windows_edition else "llama-server")
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"MZ")
        eng.save_state(llamacpp={"bin": str(exe), "tag": tag})
        return exe

    @staticmethod
    def answers_help(helps: dict):
        """engine.sh as it answers `<llama-server> --help` (helps: exe path → text); nothing else is run."""
        def sh(cmd, **kw):
            if cmd[-1:] == ["--help"] and str(cmd[0]) in helps:
                return 0, helps[str(cmd[0])]
            return 1, "not run in this test"
        return mock.patch.object(engine_mod, "sh", sh)


# ─────────────────────────────── Ripple 65B: the cards ───────────────────────────────

class RippleCardTests(unittest.TestCase):
    def test_the_two_cards_and_where_they_go(self):
        spark, halo = MODELS["ripple"], MODELS["haloripple"]
        keys = list(MODELS)
        self.assertEqual(keys.index("ripple"), keys.index("qwen4vllm") + 1)
        self.assertEqual(keys.index("haloripple"), keys.index("haloqwen4") + 1)
        self.assertEqual(spark["order"], max(MODELS[k]["order"] for k in ("qwen4", "qwen4nvfp4", "qwen4vllm")) + 1,
                         "listed right after the Qwen4 cards")
        self.assertEqual(halo["order"], MODELS["haloqwen4"]["order"] + 1)
        self.assertEqual((spark["platforms"], spark["kind"]), (["nvidia-gb10"], "docker"))
        self.assertEqual((halo["platforms"], halo["kind"]), (["amd-strix-halo"], "llamacpp"))
        self.assertEqual((spark["openclaw_provider"], halo["openclaw_provider"]), ("ripple", "haloripple"))
        for m in (spark, halo):
            self.assertEqual((m["family"], m["title"], m["served_id"]), ("ripple-65b", "Ripple 65B Preview",
                                                                         "ripple-65b-preview"))
            self.assertIs(m["experimental"], True)
            self.assertIs(m["vision"], False)
            self.assertEqual((m["context"], [c["tokens"] for c in m["contexts"]]), (131072, [32768, 131072, 262144]))
            self.assertEqual(m["memory"]["weights_gib"], 37.65)
            self.assertEqual(m["speed_model"], {"read_gb_per_token": 38.5, "efficiency": 0.8})
            self.assertIs(m["perf"]["estimate"], True)
            self.assertIn("greedy", m["perf"]["source"], "drafted speeds were measured greedy, and say so")
            (drafts,) = m["switches"]
            self.assertEqual(drafts["name"], "dflash2")
            self.assertIs(drafts["experimental"], True)
            self.assertIs(drafts["default"], False, "drafts stay off until chosen")
            self.assertEqual(drafts["memory"], {"draft_gib": 4.0})
            self.assertGreaterEqual(min(drafts["speed_model"]["drafts"][k] for k in ("chat", "code")), 1)

    def test_the_command_lines_think_by_themselves_and_take_the_window_from_its_slot(self):
        for key, field in (("ripple", "docker_run"), ("haloripple", "args")):
            m = MODELS[key]
            self.assertIn("{{ARGS:ctx}}", m[field], key)
            self.assertNotIn("--ctx-size", m[field], f"{key}: the window comes from its slot, once")
            for args in command_lines(m):
                self.assertFalse([a for a in args if str(a).startswith("--reasoning")],
                                 f"{key}: --reasoning off doesn't stop Ripple thinking, and isn't passed")
            self.assertIn("--jinja", m[field], f"{key}: tool calls need the GGUF's own template")
            i = m[field].index("--temp")
            self.assertEqual(m[field][i:i + len(SAMPLING)], SAMPLING, key)

    def test_the_weights_and_the_drafter_are_pinned(self):
        halo = MODELS["haloripple"]
        builds = [halo] + [v["fields"] for v in halo["variants"].values()]
        for b in builds:
            self.assertEqual({(f["repo"], f["revision"]) for f in b["files"]},
                             {(RIPPLE_REPO, RIPPLE_REV), (DRAFT_REPO, DRAFT_REV)})
            self.assertEqual(b["files"][-1]["path"], DRAFT_FILE)
            self.assertEqual(b["model_file"], f"{RIPPLE_REPO}/{b['files'][0]['path']}")
        self.assertEqual(halo["draft_file"], f"{DRAFT_REPO}/{DRAFT_FILE}")
        spark = MODELS["ripple"]
        for b in [spark] + [v["fields"] for v in spark["variants"].values()]:
            for part in ("steps", "ready"):
                snaps = [s for s in b["install"][part] if s.get("do") == "hf_snapshot" or "hf_snapshot" in s]
                self.assertEqual([(s.get("repo") or s["hf_snapshot"], s["revision"]) for s in snaps],
                                 [(RIPPLE_REPO, RIPPLE_REV), (DRAFT_REPO, DRAFT_REV)], part)
                self.assertEqual(snaps[1]["include"], [DRAFT_FILE])

    def test_both_need_a_llama_cpp_with_dflash2_drafts(self):
        halo = MODELS["haloripple"]
        self.assertEqual(halo["llamacpp_min_build"], MODELS["haloqwen4"]["llamacpp_min_build"],
                         "the same Unsloth Vulkan build as the Qwen4 card")
        self.assertGreaterEqual(halo["llamacpp_min_build"], DFLASH2_SINCE)
        image = CATALOG["builds"]["llamacpp-cuda"]["image"]
        self.assertIn(image, MODELS["ripple"]["docker_run"])
        self.assertGreaterEqual(int(re.fullmatch(r"swapper/llama-cpp-cuda:b(\d+)", image).group(1)), DFLASH2_SINCE)


# ─────────────────────────────── Ripple 65B on a DGX Spark ───────────────────────────────

class RippleOnTheSparkTests(Box):
    def test_each_quantization_window_and_drafts_choice_has_its_own_command_line(self):
        eng = self.make("nvidia-gb10")
        self.assertIn("ripple", eng.models)
        self.assertNotIn("haloripple", eng.models)
        hub = "/root/.cache/huggingface/hub"
        weights = f"{hub}/models--AtomicChat--Ripple-65B-Preview-GGUF/snapshots/{RIPPLE_REV}/"
        drafter = f"{hub}/models--Beinsezii--Ripple-65B-Preview-DFlash2-GGUF/snapshots/{DRAFT_REV}/{DRAFT_FILE}"
        q4 = ("q4", ["Ripple-65B-Preview-AD-Q4_K_M.gguf"], 58)
        builds = {None: q4, "q4": q4,
                  "q6": ("q6", [f"Ripple-65B-Preview-AD-Q6_K-0000{i}-of-00002.gguf" for i in (1, 2)], 74),
                  "q8": ("q8", [f"Ripple-65B-Preview-Q8_0-0000{i}-of-00002.gguf" for i in (1, 2)], 84)}
        hashes = set()
        for build, (name, ggufs, free) in builds.items():
            for tokens, more in RIPPLE_WINDOWS:
                for drafts in (False, True):
                    what = f"{build} {tokens} drafts={drafts}"
                    m = eng.preview("ripple", tokens, {"dflash2": drafts}, build=build)
                    run = m["docker_run"]
                    self.assertEqual((m["build"], m["context"], m["switches_on"]), (name, tokens, {"dflash2": drafts}))
                    self.assertNotIn("{{", " ".join(run), what)
                    self.assertEqual(run[run.index("--model") + 1], weights + ggufs[0], what)
                    self.assertEqual(run.count("--ctx-size"), 1, what)
                    self.assertEqual(run[run.index("--ctx-size") + 1], str(tokens), what)
                    self.assertIn("--jinja", run, what)
                    self.assertFalse([a for a in run if a.startswith("--reasoning")], what)
                    self.assertEqual(run[run.index("--load-mode") + 1], "none", what)
                    self.assertEqual(run[run.index("--temp"):run.index("--temp") + len(SAMPLING)], SAMPLING, what)
                    self.assertEqual(run[run.index("--host") + 1], "127.0.0.1")
                    self.assertEqual(run.count("--api-key"), 1)
                    self.assertEqual(run[run.index("--api-key") + 1], "sk-test")
                    self.assertEqual(m["min_free_gib"], free + more, what)
                    if drafts:
                        self.assertEqual(run[run.index("-md") + 1], drafter, what)
                        for flag, value in (("--spec-type", "draft-dflash2"), ("--spec-draft-n-max", "16"),
                                            ("-ngld", "999"), ("--fit", "off")):
                            self.assertEqual(run[run.index(flag) + 1], value, what)
                        self.assertTrue(m["openclaw_model_name"].endswith(" · DFlash2"), what)
                    else:
                        self.assertFalse(DRAFT_FLAGS & set(run), what)
                    # what the build downloads is what it runs, at the pinned commits, with the drafter every time
                    snaps = {s["repo"]: s for s in m["install"]["steps"] if s["do"] == "hf_snapshot"}
                    self.assertEqual(snaps[RIPPLE_REPO]["include"], ggufs, what)
                    self.assertEqual(snaps[DRAFT_REPO]["include"], [DRAFT_FILE], what)
                    self.assertIn({"docker_image_or_container": CATALOG["builds"]["llamacpp-cuda"]["image"],
                                   "container": "swapper-ripple-65b"}, m["install"]["ready"], what)
                    hashes.add(Engine.args_hash(m))
        self.assertEqual(len(hashes), 3 * 3 * 2, "each choice recreates the container with its own command line")


# ─────────────────────────────── Ripple 65B on a Strix Halo ───────────────────────────────

class RippleOnTheStrixHaloTests(Box):
    BUILDS = {None: ("q4", ["Ripple-65B-Preview-AD-Q4_K_M.gguf"], 52, 56),
              "q4": ("q4", ["Ripple-65B-Preview-AD-Q4_K_M.gguf"], 52, 56),
              "q5": ("q5", ["Ripple-65B-Preview-AD-Q5_K_M.gguf"], 59, 63),
              "q6": ("q6", [f"Ripple-65B-Preview-AD-Q6_K-0000{i}-of-00002.gguf" for i in (1, 2)], 68, 72)}

    def runs_each_choice(self, eng: Engine):
        self.assertIn("haloripple", eng.models)
        self.assertNotIn("ripple", eng.models)
        exe = self.llama(eng, "b12966-mix-e49c75f")
        base = eng.models["haloripple"]
        self.addCleanup(eng.models.__setitem__, "haloripple", base)
        with self.answers_help({str(exe): HELP_WITH_DRAFTS}):
            for build, (name, ggufs, gpu, free) in self.BUILDS.items():
                for tokens, more in RIPPLE_WINDOWS:
                    for drafts in (False, True):
                        what = f"{build} {tokens} drafts={drafts}"
                        m = eng.preview("haloripple", tokens, {"dflash2": drafts}, build=build)
                        eng.models["haloripple"] = m
                        argv = eng.llama_argv("haloripple")
                        self.assertEqual(m["build"], name)
                        self.assertNotIn("{{", " ".join(argv), what)
                        self.assertTrue(Path(argv[argv.index("--model") + 1]).as_posix().endswith(
                            f"{RIPPLE_REPO}/{ggufs[0]}"), what)
                        self.assertEqual(argv.count("--ctx-size"), 1, what)
                        self.assertEqual(argv[argv.index("--ctx-size") + 1], str(tokens), what)
                        self.assertIn("--jinja", argv, what)
                        self.assertFalse([a for a in argv if a.startswith("--reasoning")], what)
                        self.assertEqual(argv[argv.index("--load-mode") + 1], "none", what)
                        self.assertEqual(argv[argv.index("--temp"):argv.index("--temp") + len(SAMPLING)], SAMPLING)
                        self.assertEqual(argv[argv.index("--host") + 1], "127.0.0.1")
                        self.assertEqual(argv[argv.index("--api-key") + 1], "sk-test")
                        if drafts:
                            self.assertTrue(Path(argv[argv.index("-md") + 1]).as_posix().endswith(
                                f"{DRAFT_REPO}/{DRAFT_FILE}"), what)
                            for flag, value in (("--spec-type", "draft-dflash2"), ("--spec-draft-n-max", "8"),
                                                ("-ngld", "999"), ("--fit", "off")):
                                self.assertEqual(argv[argv.index(flag) + 1], value, what)
                        else:
                            self.assertFalse(DRAFT_FLAGS & set(argv), what)
                        self.assertEqual((m["gpu_gib"], m["min_free_gib"]), (gpu + more, free + more), what)
                        self.assertEqual(m["files"], [{"repo": RIPPLE_REPO, "revision": RIPPLE_REV, "path": p}
                                                      for p in ggufs]
                                         + [{"repo": DRAFT_REPO, "revision": DRAFT_REV, "path": DRAFT_FILE}], what)
                        self.assertEqual(m["model_file"], f"{RIPPLE_REPO}/{m['files'][0]['path']}", what)
                        self.assertEqual(m["llamacpp_min_build"], 12966)
        # a llama.cpp that doesn't list the draft types still runs the card, just without drafts
        old = self.llama(eng, "b12966-plain")
        with self.answers_help({str(old): HELP_WITHOUT}):
            eng.models["haloripple"] = eng.preview("haloripple", 131072, {"dflash2": True})
            argv = eng.llama_argv("haloripple")
        self.assertEqual(argv[0], str(old))
        self.assertFalse(DRAFT_FLAGS & set(argv))
        self.assertIn("--jinja", argv)
        # one that has MTP drafts but not DFlash2 runs Ripple without drafts, and still gives Qwen4 its MTP head
        mtp_only = self.llama(eng, "b12966-mtp-only")
        help_mtp = "usage: llama-server [options]\n--spec-type TYPE  (none, draft, eagle3, draft-mtp)\n"
        with self.answers_help({str(mtp_only): help_mtp}):
            eng.models["haloripple"] = eng.preview("haloripple", 131072, {"dflash2": True})
            argv = eng.llama_argv("haloripple")
            self.assertEqual(eng.spec_type(eng.models["haloripple"]), "draft-dflash2")
            self.assertFalse(DRAFT_FLAGS & set(argv))
            if "haloqwen4" in eng.models:
                qwen = eng.llama_argv("haloqwen4")
                self.assertEqual(qwen[qwen.index("--spec-type") + 1], "draft-mtp")

    def test_each_quantization_window_and_drafts_choice_on_linux(self):
        self.runs_each_choice(self.make("amd-strix-halo"))

    def test_each_quantization_window_and_drafts_choice_on_the_windows_edition(self):
        eng = self.make("amd-strix-halo", windows=True)
        self.assertTrue(eng.windows_edition)
        self.runs_each_choice(eng)

    def test_an_older_llama_cpp_is_refused_before_anything_stops(self):
        eng = self.make("amd-strix-halo")
        job = Job("haloripple", None, ["preflight"])
        self.llama(eng, "b12858-mix-86f7dbf")
        with self.assertRaisesRegex(SwapFailed, r"b12966 or newer.*b12858"):
            eng.preflight("haloripple", job)
        self.llama(eng, "b12966-mix-e49c75f")
        with self.assertRaisesRegex(SwapFailed, r"isn't downloaded yet \(2 file"):
            eng.preflight("haloripple", job)


# ─────────────────────────────── Qwen3.8 Flash Next on a Strix Halo ───────────────────────────────

class FlashNextPinTests(Box):
    def test_each_file_downloads_at_the_pinned_commit(self):
        files = MODELS["haloflash"]["files"]
        self.assertEqual(len(files), 4)
        self.assertEqual({f.get("revision") for f in files}, {HALOFLASH_REV}, "the -of-00003 shards are gone at main")
        eng = self.make("amd-strix-halo")
        eng.hf_token = lambda: None
        asked, fetched = [], []

        def listing(repo, revision=None, token=None):
            asked.append((repo, revision))
            return {f["path"]: {"size": 10, "sha256": None} for f in files}

        def download(url, dest, **k):
            fetched.append(url)
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(b"x" * 10)
        with mock.patch.object(fetch, "hf_listing", listing), mock.patch.object(fetch, "download", download), \
                mock.patch.object(shutil, "disk_usage", lambda path: DISK):
            Installer(eng)._step_hf_files(Job("model:haloflash", None, ["run"]), eng.models["haloflash"],
                                          {"do": "hf_files"})
        self.assertEqual(asked, [("unsloth/Qwen3.8-Flash-Next-GGUF", HALOFLASH_REV)])
        self.assertEqual(fetched, [fetch.hf_url(f["repo"], f["path"], HALOFLASH_REV) for f in files])
        self.assertTrue(all(f"/resolve/{HALOFLASH_REV}/" in url for url in fetched))
        self.assertTrue(all(eng.file_verified(f["repo"], f["path"]) for f in files))


# ─────────────────────────────── memory and speed figures ───────────────────────────────

class MemoryAndSpeedTests(Box):
    def test_every_chat_card_has_them(self):
        for key, m in MODELS.items():
            self.assertIsInstance(m.get("memory"), dict, key)
            self.assertIsInstance(m.get("speed_model"), dict, key)

    def test_each_choice_fits_what_its_figures_name_in_its_start_gate(self):
        """Every build, window and switch setting of every card: well-formed figures, and the weights, drafter,
        vision projector, KV cache and per-stream state together within the memory the card waits for (the rest
        of it is the engine's own and headroom)."""
        checked = set()
        for platform in PLATFORMS:
            eng = self.make(platform)
            for key in [k for k in eng.models if k in MODELS]:
                checked.add(key)
                base = eng.models[key]
                builds = list(eng.builds_of(base)) or [None]
                windows = [c["tokens"] for c in eng.contexts_of(base)] or [None]
                names = [s["name"] for s in eng.switches_of(base)]
                for build, tokens, ons in itertools.product(builds, windows,
                                                            itertools.product((False, True), repeat=len(names))):
                    switches = dict(zip(names, ons))
                    m, memory, speed = effective(eng, key, tokens, switches, build)
                    what = f"{key} {m.get('build') or ''} {m['context']} {switches}"
                    for f in ("weights_gib", "kv_bytes_per_token"):
                        self.assertTrue(is_number(memory.get(f)) and memory[f] > 0, f"{what}: memory.{f}")
                    for f in ("mmproj_gib", "draft_gib", "kv_pool_tokens"):
                        if f in memory:
                            self.assertTrue(is_number(memory[f]) and memory[f] > 0, f"{what}: memory.{f}")
                    self.assertTrue(is_number(memory.get("state_mib")) and memory["state_mib"] >= 0, what)
                    self.assertTrue(isinstance(memory.get("streams"), int) and not isinstance(memory["streams"], bool)
                                    and memory["streams"] >= 1, what)
                    self.assertTrue(isinstance(memory.get("kv_dtype"), str) and memory["kv_dtype"], what)
                    self.assertTrue(isinstance(memory.get("source"), str) and memory["source"], what)
                    self.assertTrue(is_number(speed.get("read_gb_per_token")) and speed["read_gb_per_token"] > 0, what)
                    self.assertTrue(is_number(speed.get("efficiency")) and 0 < speed["efficiency"] <= 1, what)
                    if "drafts" in speed:
                        drafts = speed["drafts"]
                        self.assertTrue(isinstance(drafts.get("label"), str) and drafts["label"], what)
                        for f in ("chat", "code"):
                            self.assertTrue(is_number(drafts.get(f)) and drafts[f] >= 1, f"{what}: drafts.{f}")
                    parts = known_parts(memory, m["context"])
                    gate = start_gate(m, platform)
                    self.assertTrue(is_number(gate), what)
                    self.assertLessEqual(sum(parts.values()), gate, f"{what}: {parts} is more than {gate} GiB")
        self.assertEqual(checked, set(MODELS), "every card, on the platform it runs on")

    def test_a_drafter_counts_only_while_its_switch_is_on(self):
        for platform, key in (("nvidia-gb10", "ripple"), ("amd-strix-halo", "haloripple")):
            eng = self.make(platform)
            for drafts, gib in ((False, 0), (True, 4.0)):
                m, memory, speed = effective(eng, key, 131072, {"dflash2": drafts}, None)
                parts = known_parts(memory, 131072)
                self.assertEqual(parts["draft"], gib, key)
                self.assertEqual(parts["kv"], 8.0, f"{key}: 64 KiB a token for 128K tokens")
                self.assertEqual("drafts" in speed, drafts, key)

    def test_the_cards_have_whole_numbers_to_sort_by(self):
        for platform in PLATFORMS:
            orders = [m["order"] for m in MODELS.values() if platform in m["platforms"]]
            self.assertTrue(all(type(o) is int for o in orders), platform)
            self.assertEqual(len(orders), len(set(orders)), f"{platform}: two cards share a place")


# ─────────────────────────────── the new voices ───────────────────────────────

class NewVoiceTests(unittest.TestCase):
    def test_magpie_zeroshot(self):
        v, magpie = VOICES["magpie-zeroshot"], VOICES["magpie"]
        self.assertEqual((v["role"], v["kind"], v["platforms"]), ("speak", "nim", ["nvidia-gb10"]))
        self.assertEqual(v["image"], magpie["image"], "the same container as Magpie Multilingual")
        self.assertEqual(v["profile"], "name=magpie-tts-zeroshot,batch_size=8")
        self.assertEqual((v["port"], v["container"], v["cache"]),
                         (8896, "swapper-voice-magpie-zeroshot", "{{HOME}}/.cache/nim/magpie-tts-zeroshot"))
        self.assertEqual((v["need_gib"], v["default_voice"], v["languages"]),
                         (18, "Magpie-ZeroShot-Multilingual.Female", 1))
        self.assertIs(v["needs_ngc_key"], True)
        self.assertIn("docker", v["install"]["requires"])
        self.assertTrue(any("on request" in n for n in v["notes"]), "NVIDIA has to approve access to it first")
        self.assertGreater(v["order"], magpie["order"])

    def test_parakeet_ultra(self):
        v, v3 = VOICES["parakeet-ultra"], VOICES["parakeet-v3"]
        self.assertEqual((v["role"], v["kind"]), ("hear", "hf-transducer"))
        self.assertEqual(sorted(v["platforms"]), ["amd-strix-halo", "nvidia-gb10"])
        self.assertEqual(fetch.check_repo_id(v["repo_id"]), "csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-ultra-int8")
        self.assertEqual(v["revision"], "402e1190ce85b9793118ee223db21fb0d12f52db")
        self.assertEqual(sorted(v["include"]), sorted(voice_mod.TRANSDUCER_FILES))
        self.assertGreater(v["order"], v3["order"])
        notes = " ".join(v["notes"])
        self.assertIn("6.48", notes, "v2 is still the better English ear, and it says so")
        self.assertIn("#4179", notes, "the export predates sherpa-onnx's int8 fix")

    def test_every_voice_is_well_formed_and_keeps_to_its_own_port_container_and_cache(self):
        for key, v in VOICES.items():
            self.assertIn(v["role"], voice_mod.ROLES, key)
            self.assertIn(v["kind"], voice_mod.CONTRACT, key)
            for f in ("title", "engine", "tagline", "platforms"):
                self.assertTrue(v.get(f), f"{key} lacks {f}")
            self.assertIs(type(v["order"]), int, key)
        for role in voice_mod.ROLES:
            orders = [v["order"] for v in VOICES.values() if v["role"] == role]
            self.assertEqual(len(orders), len(set(orders)), role)
        nims = [v for v in VOICES.values() if v["kind"] == "nim"]
        for f in ("port", "container", "cache"):
            self.assertEqual(len({v[f] for v in nims}), len(nims), f"two speech NIMs share a {f}")
        for role, key in voice_mod.DEFAULTS.items():
            self.assertEqual((VOICES[key]["role"], VOICES[key]["kind"]), (role, "builtin"))

    def test_each_platform_gets_the_new_voices_it_can_run(self):
        s = site(Path("/tmp"))
        gb10 = config.merge(s, CATALOG, "nvidia-gb10")["voices"]
        halo = config.merge(s, CATALOG, "amd-strix-halo")["voices"]
        self.assertIn("magpie-zeroshot", gb10)
        self.assertNotIn("magpie-zeroshot", halo, "the speech NIM is a DGX Spark (CUDA) container")
        self.assertIn("parakeet-ultra", gb10)
        self.assertIn("parakeet-ultra", halo)
        self.assertEqual(gb10["magpie-zeroshot"]["cache"], "/home/pat/.cache/nim/magpie-tts-zeroshot")


if __name__ == "__main__":
    unittest.main()
