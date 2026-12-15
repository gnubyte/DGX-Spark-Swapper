"""Tests for the Music tab (media.py's "music" section, DGX Spark): the catalog's cards, the ACE-Step 1.5 build, and a
song made through each of the three APIs a card can name — vLLM-Omni's /v1/audio/speech and /v1/audio/generate, and
ACE-Step's /release_task → /query_result → /v1/audio — against a stand-in server.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import http.server
import json
import re
import sys
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))
sys.path.insert(0, str(ROOT / "tests"))

import config  # noqa: E402
import fetch  # noqa: E402
import hardware  # noqa: E402
import media as media_mod  # noqa: E402
from test_media import MediaBase, site  # noqa: E402

CATALOG = json.loads((ROOT / "swapper" / "catalog.json").read_text(encoding="utf-8"))
MUSIC = {k: v for k, v in CATALOG["music"].items() if isinstance(v, dict)}
WAV = media_mod.demo_wav(7, 1.0)


class MusicCatalogTests(unittest.TestCase):
    def test_the_section_explains_itself_and_has_the_cards(self):
        self.assertEqual(next(iter(CATALOG["music"])), "_comment")
        self.assertIn("127.0.0.1:8897", CATALOG["music"]["_comment"])
        self.assertEqual(set(MUSIC), {"acestep15", "acestep15-xl", "minimax-music3", "yue2-3b", "stable-audio-open",
                                      "stable-audio-3"})
        self.assertEqual(sorted(e["order"] for e in MUSIC.values()), [1, 2, 3, 4, 5, 6])

    def test_every_card_is_well_formed(self):
        for key, e in MUSIC.items():
            with self.subTest(key):
                self.assertEqual((e["platforms"], e["kind"], e["tasks"]), (["nvidia-gb10"], "docker", ["text-to-music"]))
                self.assertIn(e["api"], media_mod.MUSIC_APIS)
                self.assertIn(e["mode"], media_mod.MODES)
                self.assertGreaterEqual(e["need_gib"], e["peak_gib"], "need_gib covers what it holds while it works")
                self.assertIsInstance(e["vocals"], bool)
                self.assertTrue(0 < e["max_seconds"] <= media_mod.MUSIC_MAX_S)
                self.assertTrue(re.fullmatch(r"[a-z0-9][a-z0-9.-]*", e["served_id"]))
                lic = e["license"]
                self.assertEqual(set(lic), {"name", "url", "commercial", "gated", "ack", "notice"})
                if lic["gated"]:
                    self.assertIn("token", lic["notice"])
                run = e["docker_run"]
                pub = [v for f, v in zip(run, run[1:]) if f == "-p"]
                self.assertEqual(len(pub), 1)
                self.assertTrue(pub[0].startswith("127.0.0.1:{{PORT}}:"))
                self.assertNotIn("host", [v for f, v in zip(run, run[1:]) if f == "--network"])
                self.assertIn(e["image"], run)
                left = set(re.findall(r"\{\{([^{}]*)\}\}", json.dumps(run))) - {"PORT", "SERVED_ID", "API_KEY", "HOME"}
                self.assertEqual(left, set())
                for s in e["install"]["steps"]:
                    self.assertIn(s["do"], ("docker_pull", "docker_build", "hf_snapshot"))
                    if s["do"] == "hf_snapshot":
                        fetch.check_repo_id(s["repo"])
                        self.assertRegex(s["revision"], r"^[0-9a-f]{40}$")
                        self.assertIn(s["revision"], json.dumps(run) if s is e["install"]["steps"][1] else s["revision"])
                media_mod.Media(type("E", (), {"cfg": {"music": {key: {**e, "key": key}}}})(), "music").docker_args(
                    {**e, "key": key})

    def test_vocals_and_licenses(self):
        self.assertTrue(MUSIC["acestep15"]["vocals"] and MUSIC["minimax-music3"]["vocals"] and MUSIC["yue2-3b"]["vocals"])
        self.assertTrue(MUSIC["acestep15-xl"]["vocals"])
        self.assertFalse(MUSIC["stable-audio-open"]["vocals"] or MUSIC["stable-audio-3"]["vocals"])
        self.assertTrue(MUSIC["stable-audio-3"]["license"]["gated"])
        self.assertFalse(MUSIC["yue2-3b"]["license"]["commercial"], "CC BY-NC 4.0")
        self.assertTrue(MUSIC["minimax-music3"]["license"]["ack"])
        self.assertTrue(MUSIC["stable-audio-open"]["license"]["gated"])
        # the big vLLM-Omni deploy configs reserve most of the GPU: on unified memory they run instead
        self.assertEqual(MUSIC["minimax-music3"]["mode"], "instead")
        self.assertEqual(MUSIC["yue2-3b"]["mode"], "instead")

    def test_the_acestep_build(self):
        e = MUSIC["acestep15"]
        build = CATALOG["builds"]["acestep15"]
        self.assertEqual(build["image"], e["image"])
        self.assertEqual(e["install"]["steps"][0], {"do": "docker_build", "build": "acestep15"})
        self.assertRegex(build["args"]["ACESTEP_COMMIT"], r"^[0-9a-f]{40}$")
        text = "\n".join(build["dockerfile"])
        self.assertRegex(build["dockerfile"][0], r"^FROM nvidia/cuda:13\.0\.0-devel-ubuntu24\.04@sha256:[0-9a-f]{64}$")
        self.assertIn("uv sync --frozen --no-dev", text, "the project's own lockfile: torch cu130 on aarch64")
        self.assertIn("ACESTEP_LM_BACKEND=pt", text, "not nano-vllm, whose flash-attn wheel is x86-only")
        self.assertIs(e["ready_models"], False)
        env = {v.split("=", 1)[0]: v.split("=", 1)[1] for f, v in zip(e["docker_run"], e["docker_run"][1:]) if f == "-e"}
        snap = e["install"]["steps"][1]
        # a writable checkpoints folder made at start: ACE-Step syncs model code into it and loads remote code into
        # HF_MODULES_CACHE, neither of which the read-only cache takes
        self.assertEqual(env["ACESTEP_CHECKPOINTS_DIR"], "/app/checkpoints")
        self.assertEqual(env["HF_MODULES_CACHE"], "/tmp/hf_modules")
        script = e["docker_run"][-1]
        self.assertIn(f"models--ACE-Music--Ace-Step1.5/snapshots/{snap['revision']}", script)
        self.assertIn("link_dit \"$M/acestep-v15-turbo\" acestep-v15-turbo turbo", script)
        self.assertIn("cp /app/acestep/models/$3/*.py", script)
        self.assertTrue(script.rstrip().endswith("--host 0.0.0.0 --port 8001"))
        self.assertEqual(env["ACESTEP_API_KEY"], "{{API_KEY}}")
        self.assertEqual(env["HF_HUB_OFFLINE"], "1")
        xl = MUSIC["acestep15-xl"]
        self.assertIn("link_dit /root/.cache/huggingface/hub/models--ACE-Music--acestep-v15-xl-base/snapshots/"
                      "220c1166efbdd9583eafcb12eb160594bbfcb241 acestep-v15-xl-base xl_base", xl["docker_run"][-1])
        self.assertEqual((xl["defaults"]["steps"], xl["defaults"]["guidance_scale"]), (50, 7.0))
        sa3 = MUSIC["stable-audio-3"]
        self.assertIn("--model-class-name StableAudio3Pipeline", sa3["docker_run"][-1])
        self.assertIn('"_class_name": \"StableAudio3Pipeline\"'.replace('\\', ''), sa3["docker_run"][-1].replace('\\', ''))

    def test_only_the_spark_gets_them(self):
        self.assertEqual(len(config.merge(site(), CATALOG, hardware.NVIDIA_GB10)["music"]), 6)
        self.assertEqual(config.merge(site(), CATALOG, hardware.AMD_STRIX_HALO)["music"], {})

    def test_audio_helpers(self):
        self.assertEqual(media_mod.audio_type(WAV), "audio/wav")
        self.assertAlmostEqual(media_mod.wav_seconds(WAV), 1.0, places=1)
        self.assertEqual(media_mod.audio_type(b"fLaC" + b"\0" * 20), "audio/flac")
        self.assertEqual(media_mod.audio_type(b"ID3" + b"\0" * 20), "audio/mpeg")
        self.assertIsNone(media_mod.audio_type(b"<html>not audio</html>"))


class FakeAudio(http.server.BaseHTTPRequestHandler):
    """vLLM-Omni's and ACE-Step's endpoints, enough to make one song each."""
    seen: list = []
    served = "x"
    polls = 0

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True})
        if self.path == "/v1/models":
            return self._send(200, {"data": [{"id": FakeAudio.served}]})
        if self.path.startswith("/v1/audio?path="):
            FakeAudio.seen.append(("audio", urllib.parse.unquote(self.path.split("=", 1)[1]),
                                   self.headers.get("Authorization")))
            return self._send(200, WAV, "audio/wav")
        self._send(404, {"error": "no"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        FakeAudio.seen.append((self.path, body))
        if self.path in ("/v1/audio/speech", "/v1/audio/generate"):
            return self._send(200, WAV, "audio/wav")
        if self.path == "/release_task":
            return self._send(200, {"data": {"task_id": "t-1"}, "code": 200, "error": None})
        if self.path == "/query_result":
            FakeAudio.polls += 1
            if FakeAudio.polls < 2:
                return self._send(200, {"data": [{"task_id": "t-1", "status": 0, "result": "[]"}]})
            return self._send(200, {"data": [{"task_id": "t-1", "status": 1,
                                              "result": json.dumps([{"file": "/v1/audio?path=/app/out/a.wav"}])}]})
        self._send(404, {"error": "no"})


class MusicJobTests(MediaBase):
    def setUp(self):
        super().setUp()
        self.eng = self.make()
        self.mus = self.eng.music
        FakeAudio.seen, FakeAudio.polls = [], 0
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeAudio)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.mus.port = self.srv.server_address[1]
        self.patch(media_mod, "POLL_S", 0.01)

    def run_song(self, key: str, body: dict) -> dict:
        FakeAudio.served = self.mus.served_id(self.mus.entry(key))
        # a card that runs instead of the chat model is started by an engine job; here only its API is under test
        self.mus.entry(key)["mode"] = "either"
        self.mem["available"] = 121.0
        self.mark(self.mus, key)
        self.mus.start(key)
        for _ in range(200):
            self.mus._probe = self.mus._health = None
            if self.mus.ready(fresh=True):
                break
            time.sleep(0.01)
        r = self.mus.begin_music({"section": "music", **body}, by="a test")
        for _ in range(500):
            job = self.mus.video_job(r["id"])
            if job["state"] in ("done", "failed"):
                return job
            time.sleep(0.01)
        self.fail("the song never finished")

    def test_a_song_through_vllm_omni_speech(self):
        job = self.run_song("minimax-music3", {"prompt": "warm synth pop", "lyrics": "[Verse]\nla la", "seconds": 20})
        self.assertEqual(job["state"], "done", job["error"])
        path, body = next(s for s in FakeAudio.seen if s[0] == "/v1/audio/speech")
        self.assertEqual((body["model"], body["input"], body["instructions"]), ("minimax-music3", "[Verse]\nla la",
                                                                                "warm synth pop"))
        self.assertEqual(body["max_new_tokens"], 500, "25 frames a second")
        self.assertEqual(body["response_format"], "wav")
        f, mime = self.mus.job_content(job["id"])
        self.assertEqual(mime, "audio/wav")
        self.assertEqual(f.read_bytes(), WAV)
        self.assertEqual(job["section"], "music")
        self.assertIn("music-jobs", str(f), "songs keep a folder of their own")

    def test_a_short_yue2_song_still_asks_for_enough_frames(self):
        job = self.run_song("yue2-3b", {"prompt": "folk", "lyrics": "[Verse]\nhi", "seconds": 3})
        self.assertEqual(job["state"], "done", job["error"])
        body = next(s[1] for s in FakeAudio.seen if s[0] == "/v1/audio/speech")
        self.assertEqual(body["max_new_tokens"], 250)
        self.assertEqual(body["extra_params"], {"cot": "full"})

    def test_instrumental_through_vllm_omni_generate(self):
        job = self.run_song("stable-audio-open", {"prompt": "lofi drum loop", "seconds": 12})
        self.assertEqual(job["state"], "done", job["error"])
        body = next(s[1] for s in FakeAudio.seen if s[0] == "/v1/audio/generate")
        self.assertEqual((body["input"], body["audio_length"], body["num_inference_steps"]), ("lofi drum loop", 12.0, 100))

    def test_a_song_through_acestep(self):
        job = self.run_song("acestep15", {"prompt": "indie rock", "lyrics": "[Chorus]\nyeah", "seconds": 90, "seed": 5})
        self.assertEqual(job["state"], "done", job["error"])
        body = next(s[1] for s in FakeAudio.seen if s[0] == "/release_task")
        self.assertEqual((body["prompt"], body["lyrics"], body["audio_duration"], body["seed"]),
                         ("indie rock", "[Chorus]\nyeah", 90.0, 5))
        self.assertIs(body["use_random_seed"], False)
        self.assertIs(body["thinking"], False)
        self.assertGreaterEqual(FakeAudio.polls, 2, "it waits for status 1")
        audio = next(s for s in FakeAudio.seen if s[0] == "audio")
        self.assertEqual(audio[1], "/app/out/a.wav")
        self.assertEqual(audio[2], f"Bearer {self.eng.key}", "ACE-Step checks the key")

    def test_the_xl_base_asks_for_its_own_steps_and_guidance(self):
        job = self.run_song("acestep15-xl", {"prompt": "orchestral pop", "seconds": 30})
        self.assertEqual(job["state"], "done", job["error"])
        body = next(s[1] for s in FakeAudio.seen if s[0] == "/release_task")
        self.assertEqual((body["inference_steps"], body["guidance_scale"], body["shift"], body["model"]),
                         (50, 7.0, 3.0, "acestep-v15-xl-base"))
        self.assertNotIn("dcw_enabled", body, "DCW distorts a base model")

    def test_requests_it_refuses(self):
        FakeAudio.served = "stable-audio-open"
        self.mark(self.mus, "stable-audio-open")
        self.mus.start("stable-audio-open")
        self.mus._probe = self.mus._health = None
        with self.assertRaisesRegex(ValueError, "instrumental"):
            self.mus.begin_music({"prompt": "x", "lyrics": "words"})
        with self.assertRaisesRegex(ValueError, "1 to 47"):
            self.mus.begin_music({"prompt": "x", "seconds": 120})
        with self.assertRaisesRegex(ValueError, "Say what"):
            self.mus.begin_music({"prompt": "  "})
        with self.assertRaisesRegex(ValueError, "Music tab"):
            self.img.begin_music({"prompt": "x"})

    def test_the_contract_vision_server_reads(self):
        self.assertEqual(self.mus.contract(self.mus.entry("acestep15")), "acestep")
        self.assertEqual(self.mus.contract(self.mus.entry("minimax-music3")), "vllm-omni-speech")
        self.assertEqual(self.mus.port, self.srv.server_address[1])
        self.assertEqual(media_mod.PORTS["music"], 8897)


if __name__ == "__main__":
    unittest.main()


class MakeRoomTests(MediaBase):
    """Unloading one tab's model to load another's: the refusal names what to unload, make_room does it."""

    def test_unloading_a_picture_model_makes_room_for_music(self):
        eng = self.make(available=60.0)
        self.mark(self.img, "zimage")
        self.img.start("zimage")                 # a picture model beside the chat model, ~27 GiB while it works
        self.img.ready = lambda fresh=False: True     # it loaded and answers
        self.mem["available"] = 10.0             # …which leaves too little for a music model
        self.fresh()
        mus = eng.music
        self.mark(mus, "acestep15")
        with self.assertRaises(media_mod.MediaError) as cm:
            mus.start("acestep15")
        err = cm.exception
        self.assertEqual(err.reason, "no_room")
        self.assertEqual([(o["section"], o["key"]) for o in err.offload], [("images", "zimage")])
        self.assertIn("Unloading Z-Image Turbo (Images tab) would make room", str(err))
        self.assertEqual(self.img.loaded()["key"], "zimage", "nothing is unloaded without being asked")
        mus.start("acestep15", by="a test", make_room=True)
        self.fresh()
        self.assertIsNone(self.img.loaded(), "the picture model was unloaded")
        self.assertEqual(mus.loaded()["key"], "acestep15")
        self.assertIn("unloaded", " ".join(eng.activity_tail(20)).lower())

    def test_the_other_tab_is_unloaded_with_this_tabs_lock_released(self):
        eng = self.make(available=60.0)
        self.mark(self.img, "zimage")
        self.img.start("zimage")
        self.img.ready = lambda fresh=False: True
        self.mem["available"] = 10.0
        self.fresh()
        mus = eng.music
        self.mark(mus, "acestep15")
        held = []
        real_stop = self.img.stop

        def stop(by="the page"):
            # another thread must be able to take the music tab's lock while the picture tab stops
            got = []

            def probe():
                ok = mus._lock.acquire(timeout=1)
                got.append(ok)
                if ok:
                    mus._lock.release()
            t = threading.Thread(target=probe)
            t.start(); t.join()
            held.append(not (got and got[0]))
            return real_stop(by=by)
        self.img.stop = stop
        mus.start("acestep15", make_room=True)
        self.assertEqual(held, [False], "no lock held across the other tab's stop: no deadlock")

    def test_nothing_to_unload_says_so_plainly(self):
        eng = self.make(available=10.0)
        mus = eng.music
        self.mark(mus, "acestep15")
        with self.assertRaises(media_mod.MediaError) as cm:
            mus.start("acestep15", make_room=True)
        self.assertIsNone(cm.exception.offload)
        self.assertIn("Or run it instead of the chat model", str(cm.exception))
