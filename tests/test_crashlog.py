"""Tests for the crash log (crashlog.py): redaction and the deny list, the bundle's manifest, caps and demo, the memory
ring on disk, the boot record and the verdict on the previous boot, and the health checks — against fake /proc and
/sys trees and a stubbed command runner (nothing here runs a system command or touches the network).

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import calendar
import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "swapper"))

import crashlog  # noqa: E402
import engine as engine_mod  # noqa: E402

BOOT_A = "11111111-2222-3333-4444-555555555555"
BOOT_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
HF = "hf_" + "Q" * 34
NGC = "nvapi-" + "N" * 40
SITE_KEY = "site-key-9f8e7d6c"
TF_KEY = "tf-card-secret-4242"
LOCAL_SECRET = "local-sh-only-secret-777"
T0 = float(calendar.timegm((2026, 12, 15, 19, 0, 0, 0, 0, 0)))   # an hour's start, UTC

KERNEL_LOG = """2026-12-15T19:46:12+0000 spark kernel: NVRM: nvAssertOkFailedNoLog: Out of memory [NV_ERR_NO_MEMORY]
2026-12-15T19:50:00+0000 spark kernel: usb 1-1: new device
2026-12-15T20:10:00+0000 spark kernel: NVRM: Xid (PCI:000f:01:00): 31, pid=4242, name=tensorfold
2026-12-15T20:19:40+0000 spark kernel: Out of memory: Killed process 4242 (tensorfold) total-vm:1234kB
"""
JOURNAL_NO_SHUTDOWN = "\n".join(f"2026-12-15T20:19:{i:02d}+0000 spark spark-swapper[99]: GET /api/status 200"
                                for i in range(60))
JOURNAL_SHUTDOWN = JOURNAL_NO_SHUTDOWN + "\n2026-12-15T20:20:00+0000 spark systemd[1]: Reached target System Shutdown." \
                                         "\n2026-12-15T20:20:01+0000 spark systemd-shutdown[1]: Syncing filesystems"


class Runner:
    """A stub runner: the first (substring, (rc, output)) whose substring is in the command line answers."""

    def __init__(self, answers=(), default=(127, "No such file or directory")):
        self.answers = list(answers)
        self.default = default
        self.calls: list[list[str]] = []

    def __call__(self, cmd, timeout=15, env=None):
        assert timeout <= crashlog.CMD_TIMEOUT_MAX, f"{cmd} asked for {timeout}s"
        self.calls.append(list(cmd))
        line = " ".join(cmd)
        for needle, ans in self.answers:
            if needle in line:
                return ans
        return self.default


def write(p: Path, text, mode="w"):
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        p.write_bytes(text)
    else:
        p.write_text(text)
    return p


def fake_root(base: Path, boot=BOOT_A, fan_rpm=(2100, 2150), temps=(("soc", 65000), ("acpitz", 48000)),
              journal_dir=True, sync="5s", psi_some=0.0, chrony=None) -> Path:
    r = base / "root"
    write(r / "proc/pressure/memory", f"some avg10={psi_some:.2f} avg60=0.50 avg300=0.10 total=123456\n"
                                      "full avg10=0.00 avg60=0.00 avg300=0.00 total=789\n")
    write(r / "proc/vmstat", "nr_free_pages 1000\noom_kill 2\nallocstall_normal 5\nallocstall_movable 7\n"
                             "pgscan_direct 900\nworkingset_refault_anon 3\ncompact_fail 1\npgfault 1\n")
    write(r / "proc/sys/kernel/random/boot_id", boot + "\n")
    write(r / "proc/stat", "cpu 1 2 3\nbtime 1765825930\n")
    write(r / "proc/meminfo", "MemTotal: 127543296 kB\nMemAvailable: 5662310 kB\n")
    write(r / "proc/cmdline", "BOOT_IMAGE=/vmlinuz root=UUID=x\n")
    for v in ("min_free_kbytes", "swappiness"):
        write(r / f"proc/sys/vm/{v}", "10\n")
    for i, (kind, milli) in enumerate(temps):
        z = r / f"sys/class/thermal/thermal_zone{i}"
        write(z / "type", kind + "\n")
        write(z / "temp", f"{milli}\n")
        write(z / "trip_point_0_temp", "104000\n")
        write(z / "trip_point_0_type", "critical\n")
    for i, rpm in enumerate(fan_rpm):
        write(r / f"sys/bus/acpi/devices/PNP0C0B:0{i}/fan_speed_rpm", f"{rpm}\n")
    if journal_dir:
        (r / "var/log/journal").mkdir(parents=True, exist_ok=True)
    if sync is not None:
        write(r / "etc/systemd/journald.conf", f"[Journal]\n#SyncIntervalSec=5m\nSyncIntervalSec={sync}\n")
    if chrony is not None:
        write(r / "etc/chrony/chrony.conf", chrony)
    return r


class FakeEngine:
    """The parts of Engine the crash log reads."""

    def __init__(self, base: Path, active=None, available=60.0, user="root"):
        self.state_dir = base / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.conf_dir = base / "conf"
        self.config_path = write(self.conf_dir / "models.json", json.dumps(
            {"api_key": SITE_KEY, "hf_token": HF, "api_port": 8888}))
        self.recipe = base / "home" / "GLM-5.3-Flash-1210-DGX-Spark"
        self.cfg = {"api_key": SITE_KEY, "models": {
            "glm53": {"kind": "recipe-script", "title": "GLM-5.3-Flash", "dir": str(self.recipe),
                      "container": "glm53-spark",
                      "env": {"TENSORFOLD_API_KEY": TF_KEY, "MAX_TOKENS": "4096", "QUANT": "nvfp4",
                              "TOKENIZER": "zai-org/GLM-5.3"}},
            "tf27b": {"kind": "recipe-script", "title": "TF 27B", "dir": str(base / "home" / "missing"),
                      "container": "qwen38-27b-tf", "env": {}},
            "vllm": {"kind": "docker", "title": "vLLM", "container": "vllm-x"}}}
        self.activity_file = self.state_dir / "activity.log"
        self.active = active
        self.available = available
        self.user = user

    @property
    def models(self):
        return self.cfg["models"]

    @property
    def key(self):
        return self.cfg["api_key"]

    def hf_token(self):
        return HF

    def ngc_key(self):
        return NGC

    def load_state(self):
        try:
            return json.loads((self.state_dir / "state.json").read_text())
        except (OSError, ValueError):
            return {}

    def hostname(self):
        return "spark-test"

    def status(self, fresh=False):
        return {"active": self.active, "memory": {"available": self.available}}

    def as_user(self, cmd, env=None):
        self.as_user_calls = getattr(self, "as_user_calls", []) + [list(cmd)]
        return ["setpriv", "--reuid=1000", "--regid=1000", "--init-groups", "--", *cmd], dict(env or {})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="swapper-crash-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)


def members(path) -> dict:
    with tarfile.open(path, "r:gz") as tf:
        return {m.name: tf.extractfile(m).read() for m in tf if m.isfile()}


# ─────────────────────────────── redaction ──────────────────────────────

class RedactionTests(unittest.TestCase):
    def test_each_pattern(self):
        cases = {
            f"HF_TOKEN={HF}": "HF_TOKEN=[REDACTED:hf]",
            "Authorization: Bearer abc.def.ghi-12345": "Authorization: Bearer [REDACTED]",
            "curl -H 'authorization: bearer zzzzzzzzzzzz'": "curl -H 'authorization: bearer [REDACTED]'",
            "token is Bearer eyJhbGciOiJIUzI1NiJ9xyz": "token is Bearer [REDACTED]",
            f"using {NGC} now": "using [REDACTED:nvapi] now",
            "key sk-proj-ABCDEFGHIJKLMNOPQRST end": "key [REDACTED:sk] end",
            "Vision: sst_0123abcd_ABCDEFGHIJKLMNOPQRSTUVWX": "Vision: [REDACTED:app-token]",
            "vllm serve --api-key s3cr3tvalue --port 8000": "vllm serve --api-key [REDACTED] --port 8000",
            "git clone https://user:pa55word@github.com/x/y": "git clone https://[REDACTED]@github.com/x/y",
            "DB_PASSWORD=hunter2222": "DB_PASSWORD=[REDACTED]",
            "export SOME_SECRET='abcd-efgh'": "export SOME_SECRET='[REDACTED]'",
            '{"api_key": "whatever-value", "max_tokens": 4096}': '{"api_key": "[REDACTED]", "max_tokens": 4096}',
            "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----": "[REDACTED:private-key]",
            '{"botToken": "123456789:AAHabcdefghijklmnopqrstuvwxyz12345"}': '{"botToken": "[REDACTED]"}',
            'secretKey: "abcdefgh"': 'secretKey: "[REDACTED]"',
            '{"authToken":"zzzzzz"}': '{"authToken":"[REDACTED]"}',
            "accessToken=abcdef12 apiKey: qwerty99": "accessToken=[REDACTED] apiKey: [REDACTED]",
            "GET https://api.telegram.org/bot123456789:AAHabcdefghijklmnopqrstuvwxyz12345/getUpdates":
                "GET https://api.telegram.org/bot[REDACTED:telegram]/getUpdates",
            "key=AIza" + "x" * 35 + " end": "key=[REDACTED:google] end",
        }
        for text, want in cases.items():
            self.assertEqual(crashlog.redact(text), want, text)

    def test_evidence_survives(self):
        # token counts, tokenizer names and library identifiers are what the logs are for
        for text in ("prompt_tokens=134000 cached_tokens=120000 tokenizer=glm", "hf_hub_download hf_transfer",
                     "maxTokens=4096 maxTokens: 8192 key=glm53 inputTokens=12000",
                     "kv pool 81% of 2.1M tokens", "MemAvailable: 5662310 kB",
                     '{"serving": {"key": "glm53"}, "map": [{"key": "anon", "gib": 3.1}]}'):
            self.assertEqual(crashlog.redact(text), text)

    def test_exact_values_by_name_longest_first(self):
        secrets = {"short": "abcd1234", "long": "abcd1234wxyz", "api_key": SITE_KEY}
        out = crashlog.redact(f"a abcd1234wxyz b abcd1234 c {SITE_KEY}", secrets)
        self.assertEqual(out, "a [REDACTED:long] b [REDACTED:short] c [REDACTED:api_key]")
        # a value already named isn't redacted again by the NAME=value pattern
        self.assertEqual(crashlog.redact(f"TENSORFOLD_API_KEY={TF_KEY}", {"glm53.TENSORFOLD_API_KEY": TF_KEY}),
                         "TENSORFOLD_API_KEY=[REDACTED:glm53.TENSORFOLD_API_KEY]")

    def test_docker_inspect_env(self):
        inspect = [{"Name": "/glm53-spark", "Config": {
            "Env": [f"TENSORFOLD_API_KEY={TF_KEY}", f"HF_TOKEN={HF}", "PATH=/usr/bin", f"NOTE=uses {SITE_KEY}",
                    "NGC_API_KEY="],
            "Cmd": ["--api-key", TF_KEY, "--port", "8000"]},
            "HostConfig": {"Binds": ["/home/pat/.cache:/root/.cache"]}, "api_key": "x-value"}]
        out = crashlog.redact_json(inspect, {"tf": TF_KEY, "api_key": SITE_KEY})
        env = out[0]["Config"]["Env"]
        self.assertEqual(env[:3], ["TENSORFOLD_API_KEY=[REDACTED]", "HF_TOKEN=[REDACTED]", "PATH=/usr/bin"])
        self.assertEqual(env[3], "NOTE=uses [REDACTED:api_key]")
        self.assertEqual(env[4], "NGC_API_KEY=", "an empty value stays empty")
        self.assertEqual(out[0]["Config"]["Cmd"], ["--api-key", "[REDACTED]", "--port", "8000"],
                         "the item after a secret-named flag is masked")
        self.assertEqual(out[0]["api_key"], "[REDACTED]")
        self.assertEqual(out[0]["HostConfig"], inspect[0]["HostConfig"])
        self.assertNotIn(TF_KEY, json.dumps(out))

    def test_secrets_of_an_engine(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        eng = FakeEngine(tmp)
        write(eng.state_dir / "state.json", json.dumps({"ngc_api_key": "nvapi-saved-in-state-xyz", "desired": "glm53"}))
        s = crashlog.secrets_of(eng, {"app-token": "sst_deadbeef_" + "z" * 30})
        vals = set(s.values())
        for v in (SITE_KEY, HF, NGC, TF_KEY, "nvapi-saved-in-state-xyz", "sst_deadbeef_" + "z" * 30):
            self.assertIn(v, vals)
        self.assertEqual(s["glm53.TENSORFOLD_API_KEY"], TF_KEY)
        self.assertNotIn("4096", vals, "a number in a secret-looking env name isn't a secret to hunt down")
        self.assertNotIn("nvfp4", vals)
        self.assertNotIn("zai-org/GLM-5.3", vals, "a tokenizer's name is evidence, not a secret")

    def test_strip_and_env_files(self):
        self.assertEqual(crashlog.strip_secrets({"hf_token": "x", "ngc_api_key": "y", "desired": "glm53",
                                                 "measured": {"glm53": {"decode": 40}}}),
                         {"desired": "glm53", "measured": {"glm53": {"decode": 40}}})
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        f = write(tmp / "local.sh", f"export TENSORFOLD_API_KEY=\"{LOCAL_SECRET}\"\nPARALLEL=2\nHF_TOKEN=\n")
        self.assertEqual(crashlog.env_file_secrets(f, "glm53."), {"glm53.TENSORFOLD_API_KEY": LOCAL_SECRET})

    def test_the_deny_list(self):
        for name in ("/etc/spark-swapper/secret.key", "users.json", "conf/tokens.json", "tls.key", "server.pem",
                     "recipe/scripts/local.sh", ".env", ".env.local", "/home/pat/.cache/huggingface/token"):
            self.assertTrue(crashlog.denied(name), name)
        self.assertFalse(crashlog.secret_name("key"), "a bare key is every card's id in the merged config")
        for name in ("apiKey", "botToken", "authToken", "accessToken", "secretKey", "password", "TENSORFOLD_API_KEY"):
            self.assertTrue(crashlog.secret_name(name), name)
        for name in ("maxTokens", "max_tokens", "tokenizer", "monkey", "inputTokens"):
            self.assertFalse(crashlog.secret_name(name), name)
        self.assertEqual(crashlog.redact_json(["serve", "--hf-token", "abc", "--secret", "-x", "-password", "pw",
                                               "--max-tokens", "4096"]),
                         ["serve", "--hf-token", "[REDACTED]", "--secret", "-x", "-password", "[REDACTED]",
                          "--max-tokens", "4096"])
        for name in ("tls.crt", "models.json", "rank0.log", "start.sh", "memguard-samples.log.1"):
            self.assertIsNone(crashlog.denied(name), name)


# ─────────────────────────────── the bundle ─────────────────────────────

class BundleBase(Base):
    def make(self, active="glm53"):
        self.root = fake_root(self.tmp)
        eng = FakeEngine(self.tmp, active=active)
        conf = eng.conf_dir
        write(conf / "secret.key", b"\x00\x01SECRETKEYBYTES")
        write(conf / "users.json", json.dumps({"admin": {"hash": "deadbeef"}}))
        write(conf / "tokens.json", json.dumps({"abcd1234": {"hash": "cafe"}}))
        write(conf / "tls.key", "-----BEGIN PRIVATE KEY-----\nMIIsecret\n-----END PRIVATE KEY-----\n")
        write(conf / "tls.crt", "-----BEGIN CERTIFICATE-----\nMIIpublic\n-----END CERTIFICATE-----\n")
        write(eng.activity_file, "".join(f"2026-12-15 19:{i % 60:02d}:00  line {i}\n" for i in range(200)) +
              f"2026-12-15 20:19:00  switched with key {SITE_KEY}\n")
        write(eng.state_dir / "state.json", json.dumps({"hf_token": HF, "desired": "glm53",
                                                        "last_swap": {"to": "glm53", "ok": True}}))
        for i in range(12):
            f = write(eng.state_dir / f"start-glm53-job{i:02d}.log", f"job {i} TENSORFOLD_API_KEY={TF_KEY}\n")
            t = T0 + i
            import os
            os.utime(f, (t, t))
        d = eng.recipe
        write(d / ".git/HEAD", "ref: refs/heads/main\n")
        write(d / ".git/refs/heads/main", "ccfc2be6681f76d3dcd9bc1e83865cccc8ec5a00\n")
        write(d / "start.sh", "#!/bin/bash\n./scripts/serve.sh\n")
        write(d / "scripts/serve.sh", "#!/bin/bash\necho serve\n")
        write(d / "scripts/local.sh", f"export TENSORFOLD_API_KEY={LOCAL_SECRET}\n")
        write(d / ".env", f"HF_TOKEN={HF}\n")
        write(d / "logs/current/rank0.log", f"step 1 prompt_tokens=158000\nauth with {LOCAL_SECRET}\nstep 2\n")
        write(d / "logs/memguard-samples.log", "20:19:58 avail=4.1\n")
        write(d / "logs/memguard-samples.log.1", "19:00:00 avail=5.2\n")
        write(d / ".state/phase", "serving\n")
        for i in range(4):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for name, data in ((f"run{i}/rank0.json", json.dumps({"api_key": TF_KEY, "step": i,
                                                                       "note": f"hdr Bearer {HF}"}).encode()),
                                   (f"run{i}/rank0.log", f"ok {i}\n".encode()),
                                   (f"run{i}/.env", f"X_TOKEN={TF_KEY}\n".encode()),
                                   ("../escape.txt", b"outside")):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
            a = write(d / f"logs/run-{i}.tar.gz", buf.getvalue())
            import os
            os.utime(a, (T0 + i, T0 + i))
        self.runner = Runner([
            ("rev-parse", (0, "ccfc2be6681f76d3dcd9bc1e83865cccc8ec5a00")),
            ("status --porcelain", (0, " M scripts/serve.sh")),
            ("docker ps", (0, "CONTAINER ID   IMAGE   NAMES\nabc   tf   glm53-spark")),
            ("docker inspect glm53-spark", (0, json.dumps([{"Config": {"Env": [f"TENSORFOLD_API_KEY={TF_KEY}"]}}]))),
            ("docker inspect", (1, "Error: No such object")),
            ("docker logs", (0, f"2026-12-15T20:19:49Z served 158000 tokens key={LOCAL_SECRET}")),
            ("--list-boots", (0, f" -1 {BOOT_B.replace('-', '')} Mon ...\n  0 {BOOT_A.replace('-', '')} Mon ...")),
            ("journalctl -k", (0, KERNEL_LOG)),
            ("journalctl", (0, JOURNAL_NO_SHUTDOWN)),
            ("nvidia-smi --query-gpu", (0, "61, 80.5, 140.00, 2405, 3003")),
            ("nvidia-smi -q", (0, "GPU 0000000F:01:00.0\n    Product Name : NVIDIA GB10")),
            ("uname", (0, "Linux spark 6.11.0-nvidia aarch64 GNU/Linux")),
            ("is-active", (0, "inactive")),
        ])
        self.crash = crashlog.CrashLog(eng.state_dir, runner=self.runner, root=self.root)
        return eng


class BundleTests(BundleBase):
    def test_nothing_denied_and_no_secret_lands_in_the_tar(self):
        eng = self.make()
        out = self.tmp / "out" / "b.tar.gz"
        man = crashlog.build_bundle(eng, out, crash=self.crash, runner=self.runner, root=self.root, now=T0 + 7200)
        files = members(out)
        names = [n.split("/", 1)[1] for n in files]
        for n in names:
            self.assertIsNone(crashlog.denied(n), n)
        for bad in ("secret.key", "users.json", "tokens.json", "tls.key", "local.sh", ".env"):
            self.assertFalse([n for n in names if n.endswith(bad)], bad)
        blob = b"\n".join(files.values())
        for secret in (SITE_KEY, HF, TF_KEY, LOCAL_SECRET, NGC, b"MIIsecret", b"SECRETKEYBYTES"):
            self.assertNotIn(secret.encode() if isinstance(secret, str) else secret, blob, secret)
        skipped = " ".join(s["what"] for s in man["skipped"])
        for bad in ("secret.key", "users.json", "tokens.json", "tls.key", "local.sh", ".env"):
            self.assertIn(bad, skipped)
        self.assertIn("swapper/conf/tls.crt", names, "the public certificate is fine")
        self.assertIn("recipe/glm53/files/start.sh", names)
        self.assertIn("recipe/glm53/files/scripts/serve.sh", names)

    def test_layout_and_sections(self):
        eng = self.make()
        out = self.tmp / "b.tar.gz"
        man = crashlog.build_bundle(eng, out, crash=self.crash, runner=self.runner, root=self.root, now=T0 + 7200)
        files = members(out)
        top = {n.split("/", 1)[0] for n in files}
        self.assertEqual(top, {"spark-swapper-crashlog-spark-test-20261215T210000Z"})
        names = {n.split("/", 1)[1] for n in files}
        for want in ("manifest.json", "swapper/activity.log", "swapper/state.json", "swapper/conf/models.json",
                     "swapper/memring.jsonl", "swapper/health.json", "recipe/glm53/logs/current/rank0.log",
                     "recipe/glm53/logs/memguard-samples.log", "recipe/glm53/logs/memguard-samples.log.1",
                     "recipe/glm53/state/phase", "recipe/glm53/git.txt", "docker/ps-a.txt",
                     "docker/glm53-spark.inspect.json", "docker/glm53-spark.logs.txt", "kernel/current-boot.log",
                     "kernel/previous-boot.log", "kernel/hits.txt", "kernel/list-boots.txt", "host/meminfo.txt",
                     "host/pressure-memory.txt", "host/sysctl-vm.txt", "host/sensors.json", "host/summary.json",
                     "host/nvidia-smi-q.txt", "host/uname.txt", "host/cmdline.txt"):
            self.assertIn(want, names)
        self.assertEqual(len([n for n in names if n.startswith("swapper/jobs/")]), 10, "the newest 10 job logs")
        self.assertIn("swapper/jobs/start-glm53-job11.log", names)
        self.assertNotIn("swapper/jobs/start-glm53-job00.log", names)
        archives = {n.split("/")[4] for n in names if n.startswith("recipe/glm53/logs/archives/")}
        self.assertEqual(archives, {"run-3", "run-2", "run-1"}, "the newest 3 archives, repacked")
        self.assertFalse([n for n in names if "escape" in n and ".." in n])
        prefix = next(iter(top))
        state = json.loads(files[f"{prefix}/swapper/state.json"])
        self.assertNotIn("hf_token", state)
        self.assertEqual(state["desired"], "glm53")
        conf = json.loads(files[f"{prefix}/swapper/conf/models.json"])
        self.assertTrue(conf["api_key"].startswith("[REDACTED"))
        r0 = json.loads(files[f"{prefix}/recipe/glm53/logs/archives/run-3/run3/rank0.json"])
        self.assertEqual(r0["api_key"], "[REDACTED]")
        self.assertEqual(r0["step"], 3)
        hits = files[f"{prefix}/kernel/hits.txt"].decode()
        self.assertIn("Killed process 4242", hits)
        self.assertIn("NVRM: Xid", hits)
        self.assertNotIn("new device", hits)
        git = files[f"{prefix}/recipe/glm53/git.txt"].decode()
        self.assertIn("ccfc2be6", git)
        self.assertIn("M scripts/serve.sh", git)
        self.assertNotIn("tf27b", man["cards"], "a recipe that isn't installed, serving or wanted is left out")
        self.assertEqual(man["boot"]["current"], BOOT_A)

    def test_manifest_hashes_sizes_and_commands(self):
        eng = self.make()
        out = self.tmp / "b.tar.gz"
        man = crashlog.build_bundle(eng, out, crash=self.crash, runner=self.runner, root=self.root, now=T0)
        files = members(out)
        prefix = next(iter(files)).split("/", 1)[0]
        on_disk = json.loads(files[f"{prefix}/manifest.json"])
        self.assertEqual(on_disk["version"], engine_mod.app_version())
        self.assertEqual(len(on_disk["files"]), len(files) - 1)
        for f in on_disk["files"]:
            data = files[f"{prefix}/{f['path']}"]
            self.assertEqual(f["bytes"], len(data), f["path"])
            self.assertEqual(f["sha256"], hashlib.sha256(data).hexdigest(), f["path"])
            self.assertIn("truncated", f)
            self.assertIn("redacted", f)
        acts = next(f for f in on_disk["files"] if f["path"] == "swapper/activity.log")
        self.assertGreaterEqual(acts["redacted"], 1)
        self.assertTrue(on_disk["commands"])
        for c in on_disk["commands"]:
            self.assertEqual(set(c), {"cmd", "rc", "seconds"})
        self.assertTrue(all(len(c) and c[0] for c in self.runner.calls))
        self.assertEqual(man["path"], str(out))
        self.assertEqual(man["total_bytes"], sum(f["bytes"] for f in on_disk["files"]))

    def test_caps_truncate_from_the_front_and_the_total_cap_skips(self):
        eng = self.make()
        out = self.tmp / "b.tar.gz"
        with mock.patch.object(crashlog, "LOG_CAP", 1000):
            man = crashlog.build_bundle(eng, out, crash=self.crash, runner=self.runner, root=self.root, now=T0)
        files = members(out)
        prefix = next(iter(files)).split("/", 1)[0]
        f = next(f for f in man["files"] if f["path"] == "swapper/activity.log")
        self.assertTrue(f["truncated"])
        self.assertGreater(f["source_bytes"], 1000)
        act = files[f"{prefix}/swapper/activity.log"].decode()
        self.assertIn("switched with key [REDACTED:api_key]", act, "the tail is kept")
        self.assertNotIn("line 0\n", act)
        self.assertTrue(act.startswith("2026-12-15"), "cut at a line")
        small = crashlog.build_bundle(eng, self.tmp / "s.tar.gz", crash=self.crash, runner=self.runner, root=self.root,
                                      now=T0, cap=4000)
        self.assertLessEqual(small["total_bytes"], 4000)
        self.assertTrue(any("cap is reached" in s["why"] for s in small["skipped"]))

    def test_exports_keep_the_newest_three(self):
        eng = self.make()
        made = []
        for i in range(5):
            m = crashlog.build_bundle(eng, crash=self.crash, runner=self.runner, root=self.root, now=T0 + i * 60,
                                      hours=0.1)
            import os
            os.utime(m["path"], (T0 + i, T0 + i))
            made.append(m["name"])
            crashlog.prune_exports(eng.state_dir / "exports")
        kept = [e["name"] for e in crashlog.list_exports(eng.state_dir)]
        self.assertEqual(kept, made[-3:][::-1])
        self.assertFalse(list((eng.state_dir / "exports").glob("*.partial")))

    def test_the_builder_refuses_a_denied_name_whatever_adds_it(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            b = crashlog._Bundle(tf, "top", {}, Runner(), crashlog.BUNDLE_CAP, T0)
            self.assertFalse(b.add_text("swapper/conf/users.json", "{}", "users.json"))
            self.assertFalse(b.add_bytes("x/tls.key", b"k", "somewhere"))
            self.assertTrue(b.add_text("x/ok.txt", "fine", "here"))
        buf.seek(0)
        with tarfile.open(fileobj=buf, mode="r:gz") as tf:
            self.assertEqual(tf.getnames(), ["top/x/ok.txt"])


CAN_LINK = hasattr(os, "symlink") and hasattr(os, "mkfifo") and os.name != "nt"
ROOT_ONLY = "ROOT-ONLY-SIGNING-KEY-0123456789"
PW_HASH = "scrypt$PASSWORD-HASH-abcdef"
PLAIN = "PLAIN-FILE-OUTSIDE-THE-RECIPE-42"


@unittest.skipUnless(CAN_LINK, "symbolic links and FIFOs")
class BundleSafetyTests(BundleBase):
    """A recipe is the box user's (and its upstream's) git checkout: links and FIFOs planted in it."""

    def plant(self, eng):
        d = eng.recipe
        out = self.tmp / "etc-spark-swapper"
        key = write(out / "secret.key", ROOT_ONLY)
        users = write(out / "users.json", json.dumps({"admin": {"hash": PW_HASH}}))
        plain = write(out / "notes.txt", PLAIN)
        os.symlink(key, d / "logs/current/rank1.log")
        os.symlink(plain, d / "logs/current/diag.txt")
        os.symlink(out, d / "logs/current/sub")                    # a link to a folder: never entered
        os.symlink(users, d / "scripts/diag.sh")
        os.symlink(plain, d / "scripts/x.sh")
        os.symlink(plain, d / "start2.sh")
        os.symlink(key, d / ".state/phase2")
        os.symlink(plain, d / ".state/notes")
        (d / "logs/memguard-samples.log.1").unlink()
        os.mkfifo(d / "logs/memguard-samples.log.1")
        os.mkfifo(d / "logs/x.tar.gz")
        os.utime(d / "logs/x.tar.gz", (T0 + 99, T0 + 99))          # the newest "archive"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            info = tarfile.TarInfo("run/rank0.log")
            info.size = len(PLAIN)
            tf.addfile(info, io.BytesIO(PLAIN.encode()))
        evil = write(out / "evil.tar.gz", buf.getvalue())
        os.symlink(evil, d / "logs/evil.tar.gz")
        os.utime(d / "logs/evil.tar.gz", (T0 + 98, T0 + 98), follow_symlinks=False)
        return out

    def build(self, eng, **kw):
        res = {}

        def go():
            try:
                res["man"] = crashlog.build_bundle(eng, self.tmp / "b.tar.gz", crash=self.crash, runner=self.runner,
                                                   root=self.root, now=T0 + 7200, **kw)
            except BaseException as e:  # noqa: BLE001
                res["err"] = e
        t = threading.Thread(target=go, daemon=True)
        t.start()
        t.join(60)
        self.assertFalse(t.is_alive(), "the export hung")
        if "err" in res:
            raise res["err"]
        return res["man"]

    def test_links_and_fifos_in_a_recipe_never_leak_and_never_hang(self):
        eng = self.make()
        self.plant(eng)
        man = self.build(eng)
        files = members(self.tmp / "b.tar.gz")
        blob = b"\n".join(files.values())
        for leak in (ROOT_ONLY, PW_HASH, PLAIN):
            self.assertNotIn(leak.encode(), blob, leak)
        names = {n.split("/", 1)[1] for n in files}
        for gone in ("recipe/glm53/logs/current/rank1.log", "recipe/glm53/logs/current/diag.txt",
                     "recipe/glm53/files/scripts/diag.sh", "recipe/glm53/files/scripts/x.sh",
                     "recipe/glm53/files/start2.sh", "recipe/glm53/state/phase2", "recipe/glm53/state/notes",
                     "recipe/glm53/logs/memguard-samples.log.1"):
            self.assertNotIn(gone, names)
        self.assertFalse([n for n in names if n.startswith("recipe/glm53/logs/current/sub")])
        self.assertFalse([n for n in names if "/archives/x/" in n or "/archives/evil/" in n])
        for kept in ("recipe/glm53/logs/current/rank0.log", "recipe/glm53/files/scripts/serve.sh",
                     "recipe/glm53/state/phase", "recipe/glm53/logs/memguard-samples.log"):
            self.assertIn(kept, names, "the real files are still there")
        why = " ".join(f"{s['what']}: {s['why']}" for s in man["skipped"])
        self.assertIn("symbolic link", why)
        self.assertIn("not a regular file", why)

    def test_logs_current_is_followed_only_into_the_recipes_logs(self):
        eng = self.make()
        d = eng.recipe
        shutil.rmtree(d / "logs/current")
        write(d / "logs/run-20261215/rank0.log", "step 9 in the run's folder\n")
        os.symlink("run-20261215", d / "logs/current")             # what start.sh does: ln -sfn
        self.build(eng)
        files = members(self.tmp / "b.tar.gz")
        self.assertIn(b"step 9 in the run's folder", b"\n".join(files.values()))
        # pointed at a folder outside logs/ (or at /): not followed, not walked
        outside = self.tmp / "elsewhere"
        write(outside / "rank0.log", PLAIN)
        for target in (outside, Path("/")):
            (d / "logs/current").unlink()
            os.symlink(target, d / "logs/current")
            with mock.patch.object(crashlog, "_walk", wraps=crashlog._walk) as walk:
                man = self.build(eng)
            self.assertFalse([c for c in walk.call_args_list if Path(c.args[0]) == Path(os.path.realpath(target))])
            files = members(self.tmp / "b.tar.gz")
            self.assertNotIn(PLAIN.encode(), b"\n".join(files.values()))
            self.assertFalse([n for n in files if "/logs/current/" in n])
            self.assertTrue(any("logs/current" in s["what"] for s in man["skipped"]))
        # logs/ itself a link out of the recipe: its current isn't followed either
        shutil.rmtree(d / "logs")
        write(outside / "logs/current/rank0.log", PLAIN)
        os.symlink(outside / "logs", d / "logs")
        self.build(eng)
        self.assertNotIn(PLAIN.encode(), b"\n".join(members(self.tmp / "b.tar.gz").values()))

    def test_open_regular_refuses_links_and_fifos_without_blocking(self):
        f = write(self.tmp / "f.txt", "ok")
        os.symlink(f, self.tmp / "link")
        os.mkfifo(self.tmp / "fifo")
        with crashlog.open_regular(f) as fh:
            self.assertEqual(fh.read(), b"ok")
        with self.assertRaises(OSError):
            crashlog.open_regular(self.tmp / "link")
        with self.assertRaises(OSError):
            crashlog.open_regular(self.tmp / "fifo")
        self.assertIsNone(crashlog.read_regular(self.tmp / "fifo", follow=True))
        self.assertEqual(crashlog.read_regular(self.tmp / "link", follow=True), "ok", "followed when asked")
        # a FIFO named like a recipe's .env: its secrets are read without hanging
        self.assertEqual(crashlog.env_file_secrets(self.tmp / "fifo"), {})


class BundleGitTests(BundleBase):
    def test_no_git_runs_as_root_in_the_recipe(self):
        eng = self.make()
        crashlog.build_bundle(eng, self.tmp / "b.tar.gz", crash=self.crash, runner=self.runner, root=self.root,
                              now=T0)
        gits = [c for c in self.runner.calls if "git" in c]
        self.assertFalse([c for c in self.runner.calls if any("safe.directory" in x for x in c)])
        self.assertFalse([c for c in gits if "rev-parse" in c], "HEAD is read from .git")
        self.assertEqual(gits, [["setpriv", "--reuid=1000", "--regid=1000", "--init-groups", "--", "git", "-C",
                                 str(eng.recipe), "status", "--porcelain"]], "only as the box user")
        git = next(v for k, v in members(self.tmp / "b.tar.gz").items() if k.endswith("glm53/git.txt")).decode()
        self.assertIn("HEAD: ccfc2be6681f76d3dcd9bc1e83865cccc8ec5a00", git)
        self.assertIn("M scripts/serve.sh", git)

    def test_as_root_with_no_user_to_drop_to_status_isnt_run(self):
        eng = self.make()
        eng.as_user = lambda cmd, env=None: (list(cmd), dict(env or {}))     # the box user is root
        with mock.patch.object(crashlog.os, "geteuid", create=True, return_value=0):
            crashlog.build_bundle(eng, self.tmp / "b.tar.gz", crash=self.crash, runner=self.runner, root=self.root,
                                  now=T0)
        self.assertFalse([c for c in self.runner.calls if "git" in c])
        git = next(v for k, v in members(self.tmp / "b.tar.gz").items() if k.endswith("glm53/git.txt")).decode()
        self.assertIn("not run (it would run as root", git)


class BundleCostTests(BundleBase):
    def test_the_ring_is_streamed_and_redacted(self):
        eng = self.make()
        ring = self.crash.ring
        for i in range(600):
            ring.append({"t": T0 + i * 2, "available": 50.0, "note": f"key={SITE_KEY}" if i == 300 else "",
                         "boot_id": BOOT_A})
        seg = ring.segments()[-1]
        with open(seg, "a") as fh:
            fh.write('{"t":' + str(T0 + 1300) + ',"avail')                # torn by a crash
        # the window is streamed line by line: read() (every point as a dict) never runs for it
        with mock.patch.object(crashlog.MemRing, "read", side_effect=AssertionError("parsed the ring")):
            man = crashlog.build_bundle(eng, self.tmp / "b.tar.gz", crash=self.crash, runner=self.runner,
                                        root=self.root, now=T0 + 1200, hours=0.25)
        self.assertFalse([e for e in man["errors"] if e.startswith("swapper")], man["errors"])
        data = next(v for k, v in members(self.tmp / "b.tar.gz").items() if k.endswith("swapper/memring.jsonl"))
        ts = [json.loads(ln)["t"] for ln in data.decode().splitlines()]
        self.assertEqual(ts, [T0 + i * 2 for i in range(600) if T0 + i * 2 > T0 + 1200 - 900], "the window, no torn line")
        self.assertNotIn(SITE_KEY.encode(), data)
        self.assertIn(b"[REDACTED:api_key]", data)
        f = next(f for f in man["files"] if f["path"] == "swapper/memring.jsonl")
        self.assertEqual((f["bytes"], f["sha256"]), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertGreaterEqual(f["redacted"], 1)

    def test_a_big_text_is_redacted_in_line_cut_pieces(self):
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIsecretline1\nMIIsecretline2\n-----END RSA PRIVATE KEY-----"
        text = "".join(f"line {i} HF_TOKEN={HF} ok\n" for i in range(50)) + pem + "\n" + \
            "".join(f"tail {i} uses {SITE_KEY}\n" for i in range(50))
        whole = crashlog.redact(text, {"api_key": SITE_KEY})
        with mock.patch.object(crashlog, "REDACT_CHUNK", 64):
            pieces = list(crashlog._pieces(text, 64))
            chunked = crashlog.redact(text, {"api_key": SITE_KEY})
        self.assertEqual("".join(pieces), text)
        self.assertTrue(all(p.endswith("\n") for p in pieces[:-1]), "cut after a line's end")
        self.assertEqual(chunked, whole)
        self.assertNotIn("MIIsecret", chunked, "a private key across pieces is still caught")
        self.assertNotIn(HF, chunked)

    def test_the_build_is_held_to_its_time(self):
        eng = self.make()
        man = crashlog.build_bundle(eng, self.tmp / "b.tar.gz", crash=self.crash, runner=self.runner, root=self.root,
                                    now=T0, timeout=0)
        self.assertTrue(any("time limit" in s["why"] for s in man["skipped"]))
        self.assertFalse([c for c in self.runner.calls if c[:2] == ["docker", "ps"]], "no section ran")
        self.assertEqual(len(members(self.tmp / "b.tar.gz")), 1, "the manifest alone")


class OpenClawSecretTests(Base):
    def test_openclaws_secrets_are_hunted_and_redacted(self):
        eng = FakeEngine(self.tmp)
        home = self.tmp / "home" / "pat"
        eng.cfg["openclaw"] = {"home": str(home), "user": "pat"}
        oc = {"gateway": {"auth": {"mode": "token", "token": "gw-token-0123456789", "password": "gw-pass-xyzw"}},
              "models": {"providers": {"spark": {"apiKey": "prov-key-abcdef12", "maxTokens": 8192},
                                       "google": {"apiKey": "AIza" + "G" * 35}}},
              "channels": {"telegram": {"botToken": "123456789:" + "T" * 35, "enabled": True}}}
        write(home / ".openclaw/openclaw.json", json.dumps(oc))
        write(home / ".openclaw/gateway_token", "file-gateway-token-777\n")
        s = crashlog.secrets_of(eng)
        vals = set(s.values())
        for v in ("gw-token-0123456789", "gw-pass-xyzw", "prov-key-abcdef12", "AIza" + "G" * 35,
                  "123456789:" + "T" * 35, "file-gateway-token-777"):
            self.assertIn(v, vals)
        self.assertNotIn("8192", vals)
        line = ("openclaw-gateway[812]: telegram poll failed: https://api.telegram.org/bot123456789:" + "T" * 35 +
                "/getUpdates; auth gw-token-0123456789; provider key prov-key-abcdef12")
        out = crashlog.redact(line, s)
        for v in vals:
            self.assertNotIn(v, out)

    @unittest.skipUnless(CAN_LINK, "FIFOs")
    def test_a_fifo_for_openclaws_config_doesnt_hang(self):
        eng = FakeEngine(self.tmp)
        home = self.tmp / "home" / "pat"
        (home / ".openclaw").mkdir(parents=True)
        os.mkfifo(home / ".openclaw/openclaw.json")
        os.mkfifo(home / ".openclaw/gateway_token")
        eng.cfg["openclaw"] = {"home": str(home)}
        self.assertIn(SITE_KEY, crashlog.secrets_of(eng).values())


class DemoTests(Base):
    def test_a_demo_bundle_runs_no_commands(self):
        eng = FakeEngine(self.tmp, active="glm53")

        def boom(*a, **kw):
            raise AssertionError(f"a system command ran in the demo: {a}")
        with mock.patch.object(engine_mod, "DEMO", True), mock.patch.object(engine_mod, "sh", boom), \
                mock.patch("subprocess.run", boom), mock.patch("subprocess.Popen", boom):
            crash = crashlog.CrashLog(eng.state_dir)
            prev = crash.previous_boot()
            man = crashlog.build_bundle(eng, self.tmp / "demo.tar.gz", crash=crash, now=T0)
            findings = crash.health(eng)
            p = crash.on_sample({"t": T0, "available": 50.0, "total": 121.7})
        self.assertTrue(prev["unclean"] and prev["demo"])
        self.assertIn("no shutdown", prev["reason"])
        self.assertTrue(man["demo"])
        files = members(self.tmp / "demo.tar.gz")
        names = {n.split("/", 1)[1] for n in files}
        for want in ("manifest.json", "swapper/memring.jsonl", "host/meminfo.txt", "kernel/previous-boot.log",
                     "docker/glm53-spark.inspect.json", "recipe/README.txt", "swapper/health.json"):
            self.assertIn(want, names)
        ring = next(v for k, v in files.items() if k.endswith("swapper/memring.jsonl"))
        self.assertGreater(len(ring.splitlines()), 100, "the demo makes up its ring")
        self.assertNotIn(b"demo-secret-value", b"\n".join(files.values()))
        self.assertIn("unclean_shutdown", [f["code"] for f in findings])
        self.assertIn("temp_c", p)


# ─────────────────────────────── the ring ───────────────────────────────

class RingTests(Base):
    def ring(self):
        self.syncs = []
        return crashlog.MemRing(self.tmp, boot=BOOT_A, fsync=lambda fd: self.syncs.append(fd))

    def test_fsync_every_ten_seconds_and_on_every_urgent_sample(self):
        r = self.ring()
        start = T0 + 100
        for i in range(31):                                     # a minute at 2 s, plenty of memory
            r.append({"t": start + 2 * i, "available": 60.0})
        self.assertEqual(len(self.syncs), 7, "the first point, then every 10 s")
        self.syncs.clear()
        for i in range(5):
            r.append({"t": start + 100 + 2 * i, "available": 5.0})
        self.assertEqual(len(self.syncs), 5, "short of memory: every sample")
        self.syncs.clear()
        r.append({"t": start + 200, "available": 60.0, "psi": {"some10": 9.5}})
        r.append({"t": start + 202, "available": 60.0, "temp_c": 92.0})
        r.append({"t": start + 204, "available": 60.0, "temp_c": 40.0, "psi": {"some10": 0.1}})
        self.assertEqual(len(self.syncs), 2, "pressure and heat are urgent; a calm point 2 s later isn't")
        pts = r.read()
        self.assertEqual(len(pts), 39)
        self.assertTrue(all(p["boot_id"] == BOOT_A for p in pts))

    def test_read_across_an_hour_boundary(self):
        r = self.ring()
        for i in range(11):                                     # 19:59:50 … 20:00:10
            r.append({"t": T0 + 3590 + 2 * i, "available": 30.0 + i})
        segs = [s.name for s in r.segments()]
        self.assertEqual(segs, ["mem-20261215T19.jsonl", "mem-20261215T20.jsonl"])
        got = r.read(since=T0 + 3594, until=T0 + 3606)
        self.assertEqual([p["t"] for p in got], [T0 + 3596, T0 + 3598, T0 + 3600, T0 + 3602, T0 + 3604, T0 + 3606])
        self.assertEqual(len(r.read(boot=BOOT_A)), 11)
        self.assertEqual(r.read(boot=BOOT_B), [])
        self.assertEqual(r.last()["t"], T0 + 3610)

    def test_a_torn_line_is_skipped_and_never_glued_to_the_next(self):
        r = self.ring()
        r.append({"t": T0 + 10, "available": 40.0})
        r.append({"t": T0 + 12, "available": 41.0})
        r.close()
        seg = r.segments()[0]
        with open(seg, "a") as fh:
            fh.write('{"t": 1765828814.0, "avail')                # the crash came mid-write
        r2 = crashlog.MemRing(self.tmp, boot=BOOT_B, fsync=lambda fd: None)
        r2.append({"t": T0 + 20, "available": 42.0})
        pts = r2.read()
        self.assertEqual([p["available"] for p in pts], [40.0, 41.0, 42.0])
        self.assertEqual(pts[-1]["boot_id"], BOOT_B)

    def test_prune_after_48_hours(self):
        r = self.ring()
        r.dir.mkdir(parents=True)
        for h in (60, 49, 47, 1):
            write(r.dir / time.strftime(crashlog.SEGMENT_FMT, time.gmtime(T0 - h * 3600)), '{"t": 1}\n')
        r.append({"t": T0 + 5, "available": 50.0})
        left = [s.name for s in r.segments()]
        self.assertEqual(len(left), 3)
        self.assertNotIn(time.strftime(crashlog.SEGMENT_FMT, time.gmtime(T0 - 60 * 3600)), left)
        self.assertNotIn(time.strftime(crashlog.SEGMENT_FMT, time.gmtime(T0 - 49 * 3600)), left)


# ─────────────────────────────── boots ──────────────────────────────────

class BootTests(Base):
    def first_boot(self, mark_clean=False):
        root = fake_root(self.tmp, boot=BOOT_A)
        crash = crashlog.CrashLog(self.tmp / "state", runner=Runner(), root=root)
        crash.note_boot({"key": "glm53", "title": "GLM-5.3-Flash", "window": 200000})
        end = T0 + 4800                                          # 20:20
        for i in range(0, 1800, 2):                              # an hour of samples before the end
            crash.ring.append({"t": end - 1800 + i, "available": 5.5 - (0.0005 * i), "temp_c": 78.0,
                               "psi": {"some10": 0.0}, "fans": [2100, 2150]})
        crash.boots.touch(end - 2, {"key": "glm53", "title": "GLM-5.3-Flash"}, force=True)
        if mark_clean:
            crash.mark_clean()
        crash.ring.close()
        write(root / "proc/sys/kernel/random/boot_id", BOOT_B + "\n")    # power back on: a new boot
        return root, end

    def test_an_unclean_end_with_oom_and_xid(self):
        root, end = self.first_boot()
        run = Runner([("journalctl -k", (0, KERNEL_LOG)), ("journalctl -b", (0, JOURNAL_NO_SHUTDOWN))])
        crash = crashlog.CrashLog(self.tmp / "state", runner=run, root=root)
        rec = crash.note_boot("glm53")
        self.assertEqual(rec["boot_id"], BOOT_B)
        v = crash.previous_boot()
        self.assertEqual(v["boot_id"], BOOT_A)
        self.assertTrue(v["unclean"])
        self.assertFalse(v["clean"])
        self.assertFalse(v["reached_shutdown"])
        self.assertEqual(v["serving"]["key"], "glm53")
        self.assertTrue(any("Killed process 4242" in h for h in v["kernel_hits"]))
        self.assertTrue(any("NVRM: Xid" in h for h in v["kernel_hits"]))
        self.assertFalse(any("new device" in h for h in v["kernel_hits"]))
        self.assertIn("ran out of memory", v["reason"])
        self.assertIn("Killed process 4242", v["reason"])
        self.assertEqual(len(v["journal_tail"]), 50)
        tail = v["ring_tail"]
        self.assertAlmostEqual(tail[-1]["t"], end - 2, places=1)
        self.assertGreaterEqual(tail[0]["t"], end - 2 - crashlog.TAIL_S)
        self.assertEqual(len(tail), crashlog.TAIL_S // 2 + 1)
        self.assertTrue(all(p["boot_id"] == BOOT_A for p in tail))
        self.assertTrue((self.tmp / "state" / "crashes" / f"{BOOT_A}.json").is_file())
        sel = BOOT_A.replace("-", "")
        self.assertIn(["journalctl", "-k", "-b", sel, "-o", "short-iso", "--no-pager"], run.calls)
        # the verdict is kept: a new process doesn't ask the journal again
        run2 = Runner()
        again = crashlog.CrashLog(self.tmp / "state", runner=run2, root=root).previous_boot()
        self.assertEqual(again["boot_id"], BOOT_A)
        self.assertEqual(run2.calls, [])

    def test_a_clean_shutdown(self):
        root, _ = self.first_boot(mark_clean=True)
        run = Runner([("journalctl", (0, JOURNAL_NO_SHUTDOWN))])
        v = crashlog.CrashLog(self.tmp / "state", runner=run, root=root).previous_boot()
        self.assertTrue(v["clean"])
        self.assertFalse(v["unclean"])
        self.assertIn("cleanly", v["reason"])

    def test_the_journal_shows_a_shutdown(self):
        root, _ = self.first_boot()
        run = Runner([("journalctl -k", (0, "")), ("journalctl -b", (0, JOURNAL_SHUTDOWN))])
        v = crashlog.CrashLog(self.tmp / "state", runner=run, root=root).previous_boot()
        self.assertTrue(v["reached_shutdown"])
        self.assertFalse(v["unclean"])

    def test_no_journalctl_and_a_silent_end(self):
        root, _ = self.first_boot()
        v = crashlog.CrashLog(self.tmp / "state", runner=Runner(), root=root).previous_boot()
        self.assertTrue(v["unclean"])
        self.assertIsNone(v["reached_shutdown"])
        self.assertFalse(v["journal"])
        self.assertEqual(v["kernel_hits"], [])
        self.assertIn("can't be read", v["reason"])
        self.assertIn("4.6", v["reason"], "the last sample's memory is in the reason")
        # a journal that says nothing of memory or heat: the power-off reading
        shutil.rmtree(self.tmp / "state" / "crashes")
        run = Runner([("journalctl -k", (0, "2026-12-15T19:00:00+0000 spark kernel: usb ok")),
                      ("journalctl -b", (0, JOURNAL_NO_SHUTDOWN))])
        v = crashlog.CrashLog(self.tmp / "state", runner=run, root=root).previous_boot()
        self.assertIn("hard power-off", v["reason"])

    def test_a_gpu_allocation_failure_isnt_an_oom_kill(self):
        root, _ = self.first_boot()
        nvrm = "2026-12-15T19:46:12+0000 spark kernel: NVRM: nvAssertOkFailedNoLog: Out of memory [NV_ERR_NO_MEMORY]"
        run = Runner([("journalctl -k", (0, nvrm)), ("journalctl -b", (0, JOURNAL_NO_SHUTDOWN))])
        v = crashlog.CrashLog(self.tmp / "state", runner=run, root=root).previous_boot()
        self.assertEqual(v["kernel_hits"], [nvrm])
        self.assertNotIn("ran out of memory", v["reason"])
        self.assertIn("GPU driver logged 1", v["reason"])
        self.assertIn("hard power-off", v["reason"])

    def test_a_timeout_isnt_kept_as_the_verdict(self):
        root, _ = self.first_boot()
        run = Runner([("journalctl -k", (124, "timed out after 20s")), ("journalctl -b", (0, JOURNAL_NO_SHUTDOWN))])
        v = crashlog.CrashLog(self.tmp / "state", runner=run, root=root).previous_boot()
        self.assertTrue(v["unclean"])
        self.assertFalse((self.tmp / "state" / "crashes").exists())

    def test_a_boot_the_swapper_never_recorded(self):
        root = fake_root(self.tmp, boot=BOOT_B)
        run = Runner([("--list-boots", (0, f"IDX BOOT ID FIRST ENTRY LAST ENTRY\n -1 {BOOT_A.replace('-', '')} Mon\n"
                                           f"  0 {BOOT_B.replace('-', '')} Mon")),
                      ("journalctl -k", (0, KERNEL_LOG)), ("journalctl -b", (0, JOURNAL_NO_SHUTDOWN))])
        v = crashlog.CrashLog(self.tmp / "state", runner=run, root=root).previous_boot()
        self.assertEqual(v["boot_id"], BOOT_A)
        self.assertFalse(v["recorded"])
        self.assertTrue(v["unclean"])
        self.assertIsNone(crashlog.CrashLog(self.tmp / "s2", runner=Runner(), root=root).previous_boot(),
                          "no record and no journal: nothing to judge")

    def test_a_service_stopped_before_a_lost_journal_isnt_judged_a_crash(self):
        # `systemctl stop spark-swapper` (or an update that never started it again), then a reboot, with a journal
        # that isn't kept: nothing marked the boot clean, but the Swapper wasn't watching its end
        root = fake_root(self.tmp, boot=BOOT_A)
        crash = crashlog.CrashLog(self.tmp / "state", runner=Runner(), root=root)
        crash.note_boot({"key": "glm53", "title": "GLM-5.3-Flash"})
        crash.boots.touch(T0, {"key": "glm53"}, force=True)
        crash.mark_stopped()
        self.assertIsNotNone(crash.boots.boots()[-1]["stopped_at"])
        write(root / "proc/sys/kernel/random/boot_id", BOOT_B + "\n")
        v = crashlog.CrashLog(self.tmp / "state", runner=Runner(), root=root).previous_boot()
        self.assertIsNone(v["unclean"], "not judgeable")
        self.assertFalse(v["clean"])
        self.assertIsNone(v["reached_shutdown"])
        self.assertIn("Can't tell how it ended", v["reason"])
        self.assertIsNone(crashlog.crash_summary(v), "no banner, no autostart block")
        # with a journal that can be read, the journal decides: no shutdown in it is still a crash
        shutil.rmtree(self.tmp / "state" / "crashes")
        run = Runner([("journalctl -k", (0, "")), ("journalctl -b", (0, JOURNAL_NO_SHUTDOWN))])
        v = crashlog.CrashLog(self.tmp / "state", runner=run, root=root).previous_boot()
        self.assertTrue(v["unclean"])

    def test_a_restart_in_the_same_boot_clears_the_stop(self):
        root = fake_root(self.tmp, boot=BOOT_A)
        b = crashlog.Boots(self.tmp / "state", root=root)
        b.note_boot("glm53", now=T0)
        b.mark_stopped(now=T0 + 10)
        b.note_boot("glm53", now=T0 + 20)              # an update: the service runs again in this boot
        self.assertNotIn("stopped_at", b.boots()[-1])
        write(root / "proc/sys/kernel/random/boot_id", BOOT_B + "\n")
        v = crashlog.Boots(self.tmp / "state", runner=Runner(), root=root).previous_boot()
        self.assertTrue(v["unclean"], "watched to its end and no shutdown: a crash, as before")

    def test_touch_writes_at_most_every_30_seconds_unless_serving_changes(self):
        root = fake_root(self.tmp)
        b = crashlog.Boots(self.tmp / "state", root=root)
        b.note_boot(None, now=T0)
        self.assertTrue(b.touch(T0 + 31, "glm53"))
        self.assertFalse(b.touch(T0 + 33, "glm53"))
        self.assertTrue(b.touch(T0 + 35, "tfflash"), "what serves changed")
        self.assertTrue(b.touch(T0 + 70, "tfflash"))
        rec = b.boots()[-1]
        self.assertEqual((rec["last_sample_t"], rec["serving"]), (T0 + 70, {"key": "tfflash"}))
        self.assertEqual(rec["started"], 1765825930.0, "btime from /proc/stat")


# ─────────────────────────────── probes and health ──────────────────────

class ProbeTests(Base):
    def test_the_probes_read_a_fake_tree(self):
        root = fake_root(self.tmp, psi_some=7.25)
        self.assertEqual(crashlog.psi(root)["some"]["avg10"], 7.25)
        self.assertEqual(crashlog.psi(root)["full"]["total"], 789)
        vm = crashlog.vmstat_fields(root)
        self.assertEqual(vm, {"oom_kill": 2, "allocstall_normal": 5, "allocstall_movable": 7, "pgscan_direct": 900,
                              "workingset_refault_anon": 3, "compact_fail": 1, "allocstall": 12})
        self.assertEqual(crashlog.thermal(root), [{"zone": "thermal_zone0", "type": "soc", "temp_c": 65.0},
                                                  {"zone": "thermal_zone1", "type": "acpitz", "temp_c": 48.0}])
        self.assertEqual(crashlog.thermal_trips(root)[0]["trips"], [{"type": "critical", "temp_c": 104.0}])
        self.assertEqual(crashlog.fans(root), [{"name": "PNP0C0B:00", "rpm": 2100}, {"name": "PNP0C0B:01", "rpm": 2150}])
        self.assertEqual(crashlog.boot_id(root), BOOT_A)
        empty = self.tmp / "nothing"
        self.assertEqual((crashlog.psi(empty), crashlog.thermal(empty), crashlog.fans(empty), crashlog.boot_id(empty)),
                         ({}, [], [], ""))

    def test_gpu_power_tolerates_na(self):
        g = crashlog.gpu_power(Runner([("nvidia-smi", (0, "[N/A], 12.50, [N/A], 611, 611\n"))]))
        self.assertEqual(g, {"temp_c": None, "power_w": 12.5, "power_limit_w": None, "sm_clock_mhz": 611.0,
                             "max_sm_clock_mhz": 611.0})
        self.assertEqual(crashlog.gpu_power(Runner()), {})

    def test_journald_settings_and_timespans(self):
        text = "# /etc/systemd/journald.conf\n[Journal]\n#Storage=auto\nSyncIntervalSec=5m\n\n" \
               "# /etc/systemd/journald.conf.d/50-crash.conf\n[Journal]\nStorage=persistent\nSyncIntervalSec=5s\n"
        self.assertEqual(crashlog.journald_settings(text), {"Storage": "persistent", "SyncIntervalSec": "5s"})
        self.assertEqual([crashlog.parse_timespan(x) for x in ("5min", "1min 30s", "5s", "300", "soon", "")],
                         [300.0, 90.0, 5.0, 300.0, None, None])

    def test_on_sample_adds_the_probes_and_keeps_the_record(self):
        root = fake_root(self.tmp, psi_some=1.5)
        run = Runner([("nvidia-smi", (0, "61, 80.5, 140.00, 2405, 3003"))])
        crash = crashlog.CrashLog(self.tmp / "state", runner=run, root=root, fsync=lambda fd: None)
        p = crash.on_sample({"t": T0 + 1, "available": 30.0, "total": 121.7}, "glm53")
        self.assertEqual(p["psi"]["some10"], 1.5)
        self.assertEqual(p["temp_c"], 65.0)
        self.assertEqual(p["fans"], [2100, 2150])
        self.assertEqual(p["gpu"]["sm_clock_mhz"], 2405.0)
        self.assertEqual(p["serving"], "glm53")
        for i in range(2, 6):
            crash.on_sample({"t": T0 + i * 2, "available": 30.0}, "glm53")
        self.assertEqual(sum(1 for c in run.calls if c[0] == "nvidia-smi"), 1, "nvidia-smi every 5th sample")
        pts = crash.ring.read()
        self.assertEqual(len(pts), 5)
        self.assertTrue(all("gpu" in q and q["boot_id"] == BOOT_A for q in pts))
        self.assertEqual(crash.boots.boots()[-1]["serving"], {"key": "glm53"})


class HealthTests(Base):
    def check(self, root, gpu="61, 80.5, 140.00, 2405, 3003", serving=None, available=60.0, extra=()):
        run = Runner([*extra, ("nvidia-smi", (0, gpu) if gpu else (127, "missing")), ("is-active", (0, "inactive"))])
        crash = crashlog.CrashLog(self.tmp / "state", runner=run, root=root)
        return crash.health(None, serving=serving or "", available_gib=available)

    def codes(self, findings):
        return [f["code"] for f in findings]

    def test_a_healthy_box_has_nothing_to_say(self):
        self.assertEqual(self.check(fake_root(self.tmp)), [])

    def test_fans_at_zero_mean_the_latch(self):
        got = self.check(fake_root(self.tmp, fan_rpm=(0, 0)))
        self.assertEqual(self.codes(got), ["gpu_latched"])
        f = got[0]
        self.assertEqual(f["level"], "critical")
        self.assertIn("low clock", f["title"])
        self.assertIn("Both fans read 0 RPM", f["detail"])
        self.assertIn("unplug its power for 1–5 minutes", f["fix"])
        self.assertIn("chrony without rtcsync", f["fix"])
        self.assertEqual(set(f) >= {"level", "code", "title", "detail", "fix"}, True)
        # one fan still spinning isn't the latch; no fans at all (not a GB10) isn't either
        self.assertEqual(self.check(fake_root(self.tmp / "a", fan_rpm=(0, 1900))), [])
        self.assertEqual(self.check(fake_root(self.tmp / "b", fan_rpm=())), [])

    def test_a_capped_clock_or_power_limit(self):
        got = self.check(fake_root(self.tmp), gpu="45, 18.0, 20.00, 611, 611")
        self.assertEqual(self.codes(got), ["gpu_latched"])
        self.assertIn("611 MHz", got[0]["detail"])
        self.assertIn("20 W", got[0]["detail"])
        self.assertEqual(self.check(fake_root(self.tmp / "a"), gpu="45, 18.0, 140.00, 611, [N/A]"), [])

    def test_a_journal_that_loses_the_last_minutes(self):
        got = self.check(fake_root(self.tmp, journal_dir=False, sync=None))
        self.assertEqual(sorted(self.codes(got)), ["journal_sync_slow", "journal_volatile"])
        self.assertTrue(all(f["action"] == "journald" for f in got))
        slow = next(f for f in got if f["code"] == "journal_sync_slow")
        self.assertIn("5 minutes", slow["title"])
        self.assertEqual(self.codes(self.check(fake_root(self.tmp / "a", sync="5m"))), ["journal_sync_slow"])
        cat = ("systemd-analyze cat-config", (0, "# /etc/systemd/journald.conf\n[Journal]\nStorage=volatile\n"
                                                "SyncIntervalSec=2s\n"))
        self.assertEqual(self.codes(self.check(fake_root(self.tmp / "b"), extra=[cat])), ["journal_volatile"])

    def test_low_headroom_and_heat(self):
        got = self.check(fake_root(self.tmp), serving="glm53", available=4.1)
        self.assertEqual(self.codes(got), ["low_headroom"])
        self.assertIn("4.1 GiB", got[0]["detail"])
        self.assertEqual(self.check(fake_root(self.tmp / "a"), serving=None, available=1.0), [], "nothing serves")
        hot = self.check(fake_root(self.tmp / "b", temps=(("soc", 97500),)))
        self.assertEqual(self.codes(hot), ["hot"])
        self.assertEqual(hot[0]["level"], "warn")
        self.assertEqual(self.check(fake_root(self.tmp / "c", temps=(("soc", 101000),)))[0]["level"], "critical")

    def test_status_from_the_engine(self):
        eng = FakeEngine(self.tmp, active="glm53", available=3.0)
        run = Runner([("nvidia-smi", (0, "61, 80.5, 140.00, 2405, 3003")), ("is-active", (0, "inactive"))])
        crash = crashlog.CrashLog(self.tmp / "state", runner=run, root=fake_root(self.tmp))
        got = crashlog.health(eng, crash=crash)
        self.assertEqual(self.codes(got), ["low_headroom"])
        self.assertIn("GLM-5.3-Flash", got[0]["title"])
        self.assertIs(crash.health(eng), got, "kept for 30 s")

    def test_an_unclean_previous_boot(self):
        root = fake_root(self.tmp, boot=BOOT_A)
        b = crashlog.Boots(self.tmp / "state", root=root)
        b.note_boot("glm53")
        write(root / "proc/sys/kernel/random/boot_id", BOOT_B + "\n")
        got = self.check(root, extra=[("journalctl -k", (0, KERNEL_LOG)), ("journalctl -b", (0, JOURNAL_NO_SHUTDOWN))])
        self.assertEqual(self.codes(got), ["unclean_shutdown"])
        self.assertEqual(got[0]["level"], "critical")
        self.assertEqual(got[0]["boot_id"], BOOT_A)
        self.assertIn("no shutdown", got[0]["detail"])

    def test_a_clock_sync_that_writes_the_hardware_clock(self):
        got = self.check(fake_root(self.tmp, chrony="pool ntp.ubuntu.com iburst\nrtcsync\n"))
        self.assertEqual(self.codes(got), ["rtc_sync"])
        self.assertEqual(got[0]["level"], "info")
        self.assertEqual(self.check(fake_root(self.tmp / "a", chrony="pool x\n# rtcsync\n")), [])
        self.assertIs(crashlog.chrony_rtcsync(fake_root(self.tmp / "b")), None)


if __name__ == "__main__":
    unittest.main()
