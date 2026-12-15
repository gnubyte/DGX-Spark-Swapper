"""Download YoungAi-DeepSeek-V4.1-Flash for Spark Swapper's card, without the hf CLI or a virtualenv.

    python3 youngai_fetch.py DIR

DIR gets model/ (the base GGUF, joined from its 40 parts; the vision tower; ds4-server; the coding sidecar) and
deepseek-engram/ (the two official n-gram shards of deepseek-ai/DeepSeek-V4.1-Flash), what wenzhouwu's install.sh
lays out under --dir. Every file comes from a pinned revision and is checked: the base's parts against the
repository's SHA256SUMS (each part is appended and deleted at once, so the disk never holds two copies), the joined
GGUF, the vision tower, the server binary and the n-gram shards against their Hugging Face LFS sha256, the sidecar's
files against the sizes and hashes the repository lists. Interrupted downloads resume; a finished file is never
fetched or hashed again (its .ok stamp). Official n-gram shards already in the Hugging Face cache are hard-linked
instead of downloaded. DIR/.youngai-complete is written last.

Written for Spark Swapper (catalog card "youngai"); the catalog carries this file's text, and a test keeps the two
the same. Standard library only. HF_ENDPOINT points it at a mirror.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request

EP = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
REPO = "wenzhouwu/YoungAi-DeepSeek-V4.1-Flash"
REV = "d35da1132ccb3245b6081bfd27935192e3928c34"
BASE_REPO = "deepseek-ai/DeepSeek-V4.1-Flash"
BASE_REV = "314113f8a7dadb388215396ba5fbee2c610a04d6"
GGUF = "DeepSeek-V4.1-Flash-vq8sh14-q4k-mtpnative.gguf"
GGUF_BYTES = 113556639424
GGUF_SHA = "9469cfa9ff47c5b9f1e2bbf31b4226ef11b4de9ddb92a0c7641c4a9b623e4654"
NPART, PART_BASE, PART_EXTRA = 40, 2838915985, 24      # parts 1-24 are one byte longer than 25-40 (split -n 40)
FILES = [  # (path in the repository, bytes, sha256 or None)
    ("SHA256SUMS", 5153, None),
    ("DeepSeek-V4.1-Flash.vision.gguf", 971066016, "b50974c405aafbd941f8e8767cf90231b522aa4f2fcb506eaea68fbf8b409af5"),
    ("bin/ds4-server", 19440616, "56ebf0e210dff7e8be0cc8c41595eabced9cfe613dd58c59285a0ea71c2ee862"),
]
SIDECAR = "DeepSeek-V4.1-Flash-vq8sh14-q4k-mtpnative-grrb-code_fit_n15360-engine"
SHARDS = [
    ("model-00047-of-00048.safetensors", 101535150936, "824db4881320407ac340736d14dcee5ecd748c27d0f5836b8127ecc2e3781b0f"),
    ("model-00048-of-00048.safetensors", 101537926640, "976330f4954338e1ad8b508c32aa912032c7ad908959fd53c8307650fe4520ed"),
]
CHUNK = 8 * 2 ** 20
TRIES = 6


def say(msg: str) -> None:
    print(f"[youngai {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg: str) -> None:
    print(f"[youngai] ERROR: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def url_of(repo: str, rev: str, path: str) -> str:
    return f"{EP}/{repo}/resolve/{rev}/{path}"


def size_of(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def stamped(path: str, size: int, sha: str | None) -> bool:
    """A file checked before: its size, and the hash its .ok stamp holds."""
    if size_of(path) != size:
        return False
    if not sha:
        return True
    try:
        with open(path + ".ok") as fh:
            return fh.read().strip() == sha
    except OSError:
        return False


def stamp(path: str, sha: str | None) -> None:
    if sha:
        with open(path + ".ok", "w") as fh:
            fh.write(sha + "\n")


def verify(path: str, size: int, sha: str | None, what: str) -> None:
    got = size_of(path)
    if got != size:
        os.remove(path)
        die(f"{what} is {got} bytes, not {size}; deleted — run the install again")
    if sha:
        digest = sha256_of(path)
        if digest != sha:
            os.remove(path)
            die(f"{what} does not match its sha256 (got {digest[:12]}…, want {sha[:12]}…); deleted — run again")
    stamp(path, sha)


def fetch(url: str, path: str, size: int, what: str) -> None:
    """Download `url` to `path` (resuming `path`.partial), `size` bytes, with retries; progress every ~5%."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    part = path + ".partial"
    last_pct = -5
    for attempt in range(1, TRIES + 1):
        have = size_of(part)
        if have > size:
            os.remove(part)
            have = 0
        if have == size:
            break
        req = urllib.request.Request(url, headers={"User-Agent": "spark-swapper-youngai-fetch"})
        if have:
            req.add_header("Range", f"bytes={have}-")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                if have and resp.status != 206:      # the server ignored the range: start over
                    have = 0
                with open(part, "ab" if have else "wb") as out:
                    while True:
                        block = resp.read(CHUNK)
                        if not block:
                            break
                        out.write(block)
                        have += len(block)
                        pct = int(have * 100 / size) if size else 100
                        if size >= 256 * 2 ** 20 and pct >= last_pct + 5:
                            last_pct = pct - pct % 5
                            say(f"{what}: {pct}% of {size / 1e9:.1f} GB")
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            if attempt == TRIES:
                die(f"downloading {what} failed: {e}; run the install again to resume")
            say(f"{what}: {e} — retrying in {5 * attempt} s")
            time.sleep(5 * attempt)
            continue
        if size_of(part) == size:
            break
        if attempt == TRIES:
            die(f"{what} stopped at {size_of(part)} of {size} bytes; run the install again to resume")
    os.replace(part, path)


def get(repo: str, rev: str, path: str, dest: str, size: int, sha: str | None) -> None:
    if stamped(dest, size, sha):
        return
    if size_of(dest) == size and sha:          # a whole file without a stamp (an earlier run): check it
        say(f"checking {path}")
        if sha256_of(dest) == sha:
            stamp(dest, sha)
            return
        os.remove(dest)
    say(f"{path} ({size / 1e9:.2f} GB)")
    fetch(url_of(repo, rev, path), dest, size, path)
    verify(dest, size, sha, path)


def part_name(i: int) -> str:
    return f"{GGUF}.part{i:02d}-of-{NPART}"


def parts_len(k: int) -> int:
    return k * PART_BASE + min(k, PART_EXTRA)


def part_bytes(i: int) -> int:
    return PART_BASE + (1 if i <= PART_EXTRA else 0)


def join_base(model: str) -> None:
    """The 40 parts, one at a time: download, check against SHA256SUMS, append, delete."""
    final = os.path.join(model, GGUF)
    if stamped(final, GGUF_BYTES, GGUF_SHA):
        say("base model already assembled")
        return
    sums = {}
    with open(os.path.join(model, "SHA256SUMS")) as fh:
        for line in fh:
            bits = line.split()
            if len(bits) == 2:
                sums[bits[1].lstrip("*")] = bits[0]
    if size_of(final) != GGUF_BYTES:
        out, prog = final + ".merging", os.path.join(model, ".merge-progress")
        k = 0
        try:
            with open(prog) as fh:
                k = int(fh.read().strip() or 0)
        except (OSError, ValueError):
            k = 0
        if size_of(out) < parts_len(k):
            # a crash between appending a part and recording it: go back to the last part that is wholly there
            k = max(j for j in range(NPART + 1) if parts_len(j) <= size_of(out))
            say(f"the joined base holds {k} whole parts; going on from part {k + 1}")
        with open(out, "ab") as fh:
            fh.truncate(parts_len(k))
        for i in range(k + 1, NPART + 1):
            name = part_name(i)
            want = sums.get(name)
            if not want:
                die(f"SHA256SUMS has no line for {name}")
            p = os.path.join(model, name)
            say(f"base part {i}/{NPART}")
            fetch(url_of(REPO, REV, name), p, part_bytes(i), name)
            verify(p, part_bytes(i), want, name)
            with open(p, "rb") as src, open(out, "ab") as dst:
                shutil.copyfileobj(src, dst, CHUNK)
                dst.flush()
                os.fsync(dst.fileno())           # on the disk before the progress says so, and before the part goes
            with open(prog + ".tmp", "w") as fh:
                fh.write(f"{i}\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(prog + ".tmp", prog)
            os.remove(p)
            for extra in (p + ".ok",):
                if os.path.exists(extra):
                    os.remove(extra)
        if size_of(out) != GGUF_BYTES:
            die(f"the joined base is {size_of(out)} bytes, not {GGUF_BYTES}")
        os.replace(out, final)
        if os.path.exists(prog):
            os.remove(prog)
    say("checking the joined base model (about two minutes)")
    verify(final, GGUF_BYTES, GGUF_SHA, GGUF)
    say(f"base model assembled: {GGUF}")


def sidecar(model: str) -> None:
    listing = f"{EP}/api/models/{REPO}/tree/{REV}/{SIDECAR}"
    try:
        with urllib.request.urlopen(urllib.request.Request(listing, headers={"User-Agent": "spark-swapper"}),
                                    timeout=60) as resp:
            entries = json.load(resp)
    except (urllib.error.URLError, OSError, ValueError) as e:
        die(f"cannot list the coding sidecar ({e}); run the install again")
    files = [e for e in entries if isinstance(e, dict) and e.get("type") == "file"]
    if not files:
        die("the coding sidecar's listing is empty")
    say(f"coding sidecar: {len(files)} files")
    for e in files:
        path = e["path"]
        sha = (e.get("lfs") or {}).get("oid") or (e.get("lfs") or {}).get("sha256")
        get(REPO, REV, path, os.path.join(model, path), int(e.get("size") or 0), sha)


def link_cached_shard(name: str, size: int, dest: str) -> bool:
    """An official shard already in a Hugging Face cache: hard-link it (no copy, no download)."""
    roots = {os.path.expanduser("~/.cache/huggingface/hub"), os.environ.get("HF_HUB_CACHE") or ""}
    for root in filter(None, roots):
        for cand in glob.glob(os.path.join(root, "models--deepseek-ai--DeepSeek-V4.1-Flash", "snapshots", "*", name)):
            real = os.path.realpath(cand)
            if size_of(real) == size:
                try:
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    os.link(real, dest)
                    say(f"{name}: linked from the Hugging Face cache")
                    return True
                except OSError:
                    continue
    return False


def disk_check(dest: str) -> None:
    model = os.path.join(dest, "model")
    need = 0
    if size_of(os.path.join(model, GGUF)) != GGUF_BYTES:
        need += GGUF_BYTES - size_of(os.path.join(model, GGUF + ".merging")) + PART_BASE + 1
    for path, size, _ in FILES:
        need += max(0, size - size_of(os.path.join(model, path)))
    for name, size, _ in SHARDS:
        need += max(0, size - size_of(os.path.join(dest, "deepseek-engram", name)))
    free = shutil.disk_usage(dest).free
    if free < need + 5 * 10 ** 9:
        die(f"needs {need / 1e9:.0f} GB more on the disk of {dest}; only {free / 1e9:.0f} GB free")
    say(f"disk ok: {need / 1e9:.0f} GB still to download, {free / 1e9:.0f} GB free")


def main() -> None:
    if len(sys.argv) != 2:
        die("usage: youngai_fetch.py DIR")
    dest = os.path.abspath(sys.argv[1])
    os.makedirs(dest, exist_ok=True)
    model, engram = os.path.join(dest, "model"), os.path.join(dest, "deepseek-engram")
    os.makedirs(model, exist_ok=True)
    # official shards already in the Hugging Face cache are linked first, so the disk check doesn't count them
    for name, size, sha in SHARDS:
        dest_shard = os.path.join(engram, name)
        if size_of(dest_shard) != size:
            link_cached_shard(name, size, dest_shard)
    disk_check(dest)
    for path, size, sha in FILES:
        get(REPO, REV, path, os.path.join(model, path), size, sha)
    os.chmod(os.path.join(model, "bin", "ds4-server"), 0o755)   # downloads don't keep the executable bit
    sidecar(model)
    join_base(model)
    for name, size, sha in SHARDS:
        get(BASE_REPO, BASE_REV, name, os.path.join(engram, name), size, sha)
    with open(os.path.join(dest, ".youngai-complete"), "w") as fh:
        fh.write(f"{REPO}@{REV}\n{BASE_REPO}@{BASE_REV}\n")
    say(f"YoungAi-DeepSeek-V4.1-Flash is downloaded into {dest}")


if __name__ == "__main__":
    main()
