"""Build GLM-5.3-Flash's single-Spark abliterated overlay for Spark Swapper's card "glm53".

    python3 glm53_ablit.py PARENT OUT

PARENT is the recipe's 2.5bpw checkpoint (Mia-AiLab/GLM-5.3-Flash-EXL3-2.5bpw at f286c77a, which the card's install
links into ~/.cache/glm53-single-spark/model). OUT becomes a tree the recipe serves as MODEL_SOURCE=local: the
parent's weights with layers 15-43's self_attn.o_proj replaced by the BF16 ones the recipe's Ablit weights carry
(Mia-AiLab/GLM-5.3-Flash-EXL3-4bpw-TensorFold-Ablit: drowzeys's Keys tensors, the refusal direction projected out).

The recipe's own ABLIT=1 serves that whole ~164 GiB 4bpw tree, which needs two Sparks, and its scripts/graft.py moves
o_proj between trees of one layout. Here the parent's o_proj is EXL3 (a 5-bit trellis) and the donor's BF16, so:
  - only the 29 tensors are fetched, as byte ranges of the gated repository's shards (2.3 GiB, not 164), each checked
    against the sha256 the repository's ABLIT_META.json records for it, and ABLIT_META.json against the git blob id
    pinned here (layer 15's hash must also start as the repository's README says);
  - they go into one new shard, model-ablit-o_proj.safetensors;
  - each parent shard that holds those layers' EXL3 o_proj is copied with a header that leaves them out, padded to
    its old length, so the data bytes are the parent's and every other tensor keeps its offset (TensorFold allows
    bytes no tensor names); the other files are hard links, so OUT costs those copies (~67 GiB) and the new shard;
  - model.safetensors.index.json maps the new names.
TensorFold takes each projection's format from what is stored (a .trellis is EXL3, else the .weight), so those
layers load a BF16 o_proj, packed to 8 bits at load by the recipe's DENSE=q8: ~0.5 GiB more than the parent.

Needs HF_TOKEN from an account that accepted the Ablit repository's terms. A rerun resumes (finished tensors and
shards are kept in OUT.partial); OUT appears whole, with its completion stamp, or not at all.

Written for Spark Swapper (the glm53 card's "ablit" switch); the catalog carries this file's text, and a test keeps
the two the same. Standard library only. HF_ENDPOINT points it at a mirror.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import sys
import time
import urllib.error
import urllib.request

EP = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
DONOR = "Mia-AiLab/GLM-5.3-Flash-EXL3-4bpw-TensorFold-Ablit"
DONOR_REV = "57edefd2f5d9b371c8345883304d5af68b52fa24"
META, META_BYTES, META_BLOB = "ABLIT_META.json", 21786, "17d7fa92eb0631d68213bc0df920d4a6df79d25b"
LAYER15_SHA = "1b46d7388815c0d7"            # the Ablit README: "Layer 15 sha256 begins 1b46d7388815c0d7"
PARENT_REV = "f286c77acef9b5bfe7db601b137a4c496afd6bd8"
LAYERS = range(15, 44)                     # the edited layers the 2.5bpw tree has (it has no MTP layer 45)
MODULE = "model.language_model.layers.%d.self_attn.o_proj"
NEW_SHARD = "model-ablit-o_proj.safetensors"
INDEX = "model.safetensors.index.json"
DONE = ".ablit-%s-%s" % (DONOR_REV[:8], PARENT_REV[:8])
SKIP = {".revision", ".downloading", ".cache", INDEX}
CHUNK = 8 * 2 ** 20
TRIES = 6
NAME = re.compile(r"layers\.(\d+)\.self_attn\.o_proj")
HEX = re.compile(r"[0-9a-f]{64}")
SHARD = re.compile(r"model-\d+-of-\d+\.safetensors")
GATE = ("1. Open https://huggingface.co/%s signed in, read its Responsible Use Agreement and submit the form. "
        "2. Save a read token of that account on Spark Swapper's Settings tab ▸ Hugging Face. 3. Start again." % DONOR)


def say(msg: str) -> None:
    print(f"[glm53-ablit {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg: str) -> None:
    print(f"[glm53-ablit] ERROR: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def open_url(path: str, token: str, rng: tuple[int, int] | None = None):
    """GET a file of the donor at its pinned revision. The token goes to Hugging Face only: a gated file answers
    with a redirect to a signed address, which gets the Range header but not the token."""
    req = urllib.request.Request(f"{EP}/{DONOR}/resolve/{DONOR_REV}/{path}",
                                 headers={"User-Agent": "spark-swapper-glm53-ablit"})
    if rng:
        req.add_header("Range", f"bytes={rng[0]}-{rng[1] - 1}")
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        resp = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            e.close()
        if e.code == 401:
            die(f"Hugging Face does not accept the saved token (401). {GATE}")
        if e.code == 403:
            die(f"The saved token may not read {DONOR} yet (403): its account has not accepted the terms, or a "
                f"fine-grained token lacks read access to public gated repositories. {GATE}")
        if e.code == 404:
            die(f"Hugging Face has no {path} in {DONOR} at {DONOR_REV[:12]} (404).")
        raise
    if rng and resp.status != 206:
        resp.close()
        die(f"Hugging Face ignored the byte range asked for in {path}.")
    return resp


def fetch_bytes(path: str, token: str, rng: tuple[int, int] | None = None) -> bytes:
    for attempt in range(1, TRIES + 1):
        try:
            with open_url(path, token, rng) as resp:
                return resp.read()
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            if attempt == TRIES:
                die(f"reading {path} failed: {e}; start again to resume")
            say(f"{path}: {e} - retrying in {5 * attempt} s")
            time.sleep(5 * attempt)
    raise AssertionError


def read_header(fh) -> tuple[int, dict]:
    fh.seek(0)
    n = struct.unpack("<Q", fh.read(8))[0]
    return n, json.loads(fh.read(n))


def remote_header(shard: str, token: str) -> tuple[int, dict]:
    n = struct.unpack("<Q", fetch_bytes(shard, token, (0, 8)))[0]
    if not 2 <= n <= 128 << 20:
        die(f"{shard}: a header of {n} bytes is not a safetensors header")
    return n, json.loads(fetch_bytes(shard, token, (8, 8 + n)))


def read_meta(doc) -> tuple[dict, dict]:
    """Each layer's sha256 values and shard names, wherever ABLIT_META.json keeps them: in a record that names one
    layer's o_proj (by a value, a key or an integer "layer"), or anywhere inside one."""
    hashes: dict[int, set] = {}
    shards: dict[int, set] = {}

    def note(layer: int, value) -> None:
        if isinstance(value, str):
            if HEX.fullmatch(value.lower()):
                hashes.setdefault(layer, set()).add(value.lower())
            elif SHARD.fullmatch(value):
                shards.setdefault(layer, set()).add(value)

    def walk(node, ctx) -> None:
        if isinstance(node, list):
            for v in node:
                walk(v, ctx)
            return
        if not isinstance(node, dict):
            if ctx is not None:
                note(ctx, node)
            return
        named = {int(m.group(1)) for v in node.values() if isinstance(v, str) for m in [NAME.search(v)] if m}
        if not named and isinstance(node.get("layer"), int) and not isinstance(node.get("layer"), bool):
            named = {node["layer"]}
        here = next(iter(named)) if len(named) == 1 else (ctx if not named else None)
        for k, v in node.items():
            m = NAME.search(k) if isinstance(k, str) else None
            walk(v, int(m.group(1)) if m else here)

    walk(doc, None)
    return hashes, shards


def git_blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def write_json(path: str, obj) -> None:
    with open(path + ".tmp", "w") as fh:
        json.dump(obj, fh, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(path + ".tmp", path)


def load_json(path: str, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def copy_range(src: int, dst: int, start: int, length: int) -> None:
    """`length` bytes of fd `src` from `start` to the same offsets of fd `dst` (in the kernel where it can), each
    piece dropped from the page cache once copied."""
    done, kernel = 0, hasattr(os, "copy_file_range")
    while done < length:
        n = min(CHUNK * 32, length - done)
        at = start + done
        got = 0
        if kernel:
            try:
                got = os.copy_file_range(src, dst, n, at, at)
            except OSError:
                kernel = False
        if not kernel:
            got = os.pwrite(dst, os.pread(src, n, at), at)
        if got <= 0:
            die(f"the copy stopped at byte {at}")
        if hasattr(os, "posix_fadvise"):
            os.posix_fadvise(src, at, got, os.POSIX_FADV_DONTNEED)
            os.posix_fadvise(dst, at, got, os.POSIX_FADV_DONTNEED)
        done += got


def main(parent: str, out: str) -> None:
    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        die(f"The Ablit weights ({DONOR}) are gated, and no Hugging Face token was given. {GATE}")
    try:
        with open(os.path.join(parent, ".revision")) as fh:
            rev = fh.read().strip()
    except OSError:
        rev = ""
    if rev != PARENT_REV:
        die(f"{parent} is not the 2.5bpw checkpoint at {PARENT_REV[:12]} (found {rev[:12] or 'no .revision'}): "
            "install GLM-5.3-Flash (or update it) first.")
    if os.path.isfile(os.path.join(out, DONE)):
        say(f"the overlay is already built: {out}")
        return
    work = out + ".partial"
    os.makedirs(work, exist_ok=True)

    meta = fetch_bytes(META, token)
    if len(meta) != META_BYTES or git_blob(meta) != META_BLOB:
        die(f"{META} is not the pinned file ({len(meta)} bytes, blob {git_blob(meta)[:12]}).")
    hashes, hinted = read_meta(json.loads(meta))
    if not any(h.startswith(LAYER15_SHA) for h in hashes.get(15, ())):
        die(f"{META} gives layer 15 no sha256 starting {LAYER15_SHA}: this builder cannot read it.")
    with open(os.path.join(work, META), "wb") as fh:
        fh.write(meta)

    with open(os.path.join(parent, INDEX)) as fh:
        index = json.load(fh)
    wm = index["weight_map"]
    plan = []                                # (layer, module, K, N, the parent's keys)
    for layer in LAYERS:
        module = MODULE % layer
        keys = [k for k in wm if k.startswith(module + ".")]
        if module + ".trellis" not in keys:
            die(f"{parent} has no EXL3 {module}: not the 2.5bpw checkpoint this builder knows.")
        with open(os.path.join(parent, wm[module + ".trellis"]), "rb") as fh:
            shape = read_header(fh)[1][module + ".trellis"]["shape"]
        plan.append((layer, module, shape[0] * 16, shape[1] * 16, keys))

    donor_map = None
    sources = {}                             # layer -> (shard, absolute byte range)
    headers: dict[str, tuple[int, dict]] = {}
    for layer, module, k, n, _ in plan:
        if not hashes.get(layer):
            die(f"{META} gives layer {layer} no sha256.")
        name = module + ".weight"
        shard = next(iter(hinted[layer])) if len(hinted.get(layer, ())) == 1 else None
        entry = None
        for _ in range(2):                   # the shard ABLIT_META.json names, else the one the index names
            if shard is None:
                if donor_map is None:
                    say(f"reading the Ablit repository's {INDEX}")
                    donor_map = json.loads(fetch_bytes(INDEX, token))["weight_map"]
                shard = donor_map.get(name)
                if not shard:
                    die(f"{DONOR} has no {name}.")
            if shard not in headers:
                headers[shard] = remote_header(shard, token)
            hlen, header = headers[shard]
            entry = header.get(name)
            if entry or donor_map is not None:
                break
            shard = None
        if not entry:
            die(f"{DONOR}'s {shard} has no {name}.")
        if entry.get("dtype") != "BF16" or entry.get("shape") != [n, k]:
            die(f"{name}: the donor's is {entry.get('dtype')}{entry.get('shape')}, the parent's o_proj is {n} x {k}.")
        a, b = entry["data_offsets"]
        if b - a != n * k * 2:
            die(f"{name}: {b - a} bytes for a {n} x {k} BF16 tensor.")
        sources[layer] = (shard, (8 + hlen + a, 8 + hlen + b))

    affected = sorted({wm[key] for *_, keys in plan for key in keys})
    removed = {key for *_, keys in plan for key in keys}
    new_tensors, pos = {}, 0
    for layer, module, k, n, _ in plan:
        new_tensors[module + ".weight"] = {"dtype": "BF16", "shape": [n, k], "data_offsets": [pos, pos + n * k * 2]}
        pos += n * k * 2
    head = json.dumps({"__metadata__": {"format": "pt", "source": f"{DONOR}@{DONOR_REV}"}, **new_tensors},
                      separators=(",", ":")).encode()
    head += b" " * (-len(head) % 8)
    shard_bytes = 8 + len(head) + pos

    progress_path = os.path.join(work, ".ablit-progress.json")
    progress = load_json(progress_path, {"tensors": [], "shards": []})
    need = shard_bytes + sum(os.path.getsize(os.path.join(parent, s)) for s in affected
                             if s not in progress["shards"])
    free = shutil.disk_usage(work).free
    if free < need + 2 * 2 ** 30:
        die(f"the overlay needs {need / 2 ** 30:.1f} GiB more disk in {os.path.dirname(work)}, and "
            f"{free / 2 ** 30:.1f} GiB is free.")

    # the new shard: its header, then each tensor straight into its place, hashed as it arrives
    new_path = os.path.join(work, NEW_SHARD)
    if os.path.exists(new_path) and os.path.getsize(new_path) == shard_bytes:
        with open(new_path, "rb") as fh:
            if fh.read(8 + len(head)) != struct.pack("<Q", len(head)) + head:
                progress["tensors"] = []
    else:
        progress["tensors"] = []
        with open(new_path, "wb") as fh:
            fh.write(struct.pack("<Q", len(head)) + head)
            fh.truncate(shard_bytes)
    base = 8 + len(head)
    with open(new_path, "r+b") as fh:
        for i, (layer, module, k, n, _) in enumerate(plan):
            if layer in progress["tensors"]:
                continue
            shard, (lo, hi) = sources[layer]
            say(f"layer {layer}: {(hi - lo) / 2 ** 20:.0f} MiB of BF16 o_proj from {shard} ({i + 1}/{len(plan)})")
            for attempt in range(1, TRIES + 1):
                digest = hashlib.sha256()
                fh.seek(base + new_tensors[module + ".weight"]["data_offsets"][0])
                got = 0
                try:
                    with open_url(shard, token, (lo, hi)) as resp:
                        while True:
                            block = resp.read(CHUNK)
                            if not block:
                                break
                            digest.update(block)
                            fh.write(block)
                            got += len(block)
                except (urllib.error.URLError, OSError, TimeoutError) as e:
                    if attempt == TRIES:
                        die(f"layer {layer}: {e}; start again to resume")
                    say(f"layer {layer}: {e} - retrying in {5 * attempt} s")
                    time.sleep(5 * attempt)
                    continue
                if got == hi - lo:
                    break
                if attempt == TRIES:
                    die(f"layer {layer}: {got} of {hi - lo} bytes arrived; start again to resume")
            if digest.hexdigest() not in hashes[layer]:
                die(f"layer {layer}'s o_proj does not match {META} (got {digest.hexdigest()[:16]}).")
            fh.flush()
            os.fsync(fh.fileno())
            progress["tensors"].append(layer)
            write_json(progress_path, progress)

    # the parent's shards that held those layers' EXL3 o_proj: their data as it is, under a header without them
    for s in affected:
        if s in progress["shards"]:
            continue
        src_path, dst_path = os.path.join(parent, s), os.path.join(work, s)
        say(f"copying {s} without the replaced o_proj ({os.path.getsize(src_path) / 2 ** 30:.1f} GiB)")
        with open(src_path, "rb") as src:
            hlen, header = read_header(src)
            kept = {key: v for key, v in header.items() if key not in removed}
            text = json.dumps(kept, separators=(",", ":")).encode()
            if len(text) > hlen:
                die(f"{s}: the new header does not fit the old one's {hlen} bytes")
            if os.path.exists(dst_path):
                os.remove(dst_path)
            dst = os.open(dst_path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            try:
                os.pwrite(dst, struct.pack("<Q", hlen) + text + b" " * (hlen - len(text)), 0)
                copy_range(src.fileno(), dst, 8 + hlen, os.path.getsize(src_path) - 8 - hlen)
                os.fsync(dst)
            finally:
                os.close(dst)
        if os.path.getsize(dst_path + ".tmp") != os.path.getsize(src_path):
            die(f"{s}: the copy is not the parent's size")
        os.replace(dst_path + ".tmp", dst_path)
        progress["shards"].append(s)
        write_json(progress_path, progress)

    # everything else hard-linked from the parent (the same files, no extra disk)
    for entry in sorted(os.listdir(parent)):
        src_path, dst_path = os.path.join(parent, entry), os.path.join(work, entry)
        if entry in SKIP or entry in affected or entry.startswith(".") or not os.path.isfile(src_path):
            continue
        real = os.path.realpath(src_path)
        if os.path.exists(dst_path):
            if os.path.samefile(real, dst_path):
                continue
            os.remove(dst_path)
        try:
            os.link(real, dst_path)
        except OSError as e:
            die(f"cannot hard-link {entry} into {work} ({e}); it must be on the parent's filesystem")

    new_map = {key: v for key, v in wm.items() if key not in removed}
    new_map.update({name: NEW_SHARD for name in new_tensors})
    index = {**index, "weight_map": dict(sorted(new_map.items()))}
    if isinstance(index.get("metadata"), dict) and isinstance(index["metadata"].get("total_size"), int):
        gone = 0
        for s in affected:
            with open(os.path.join(parent, s), "rb") as fh:
                gone += sum(v["data_offsets"][1] - v["data_offsets"][0]
                            for key, v in read_header(fh)[1].items() if key in removed)
        index["metadata"] = {**index["metadata"], "total_size": index["metadata"]["total_size"] - gone + pos}
    write_json(os.path.join(work, INDEX), index)

    os.remove(progress_path)
    write_json(os.path.join(work, DONE), {"donor": f"{DONOR}@{DONOR_REV}", "parent": PARENT_REV,
                                          "layers": [p[0] for p in plan], "shard": NEW_SHARD,
                                          "rewritten": affected})
    if os.path.lexists(out):
        shutil.rmtree(out) if os.path.isdir(out) and not os.path.islink(out) else os.remove(out)
    os.replace(work, out)
    say(f"built {out}: layers {LAYERS[0]}-{LAYERS[-1]} o_proj from the Ablit weights, {len(affected)} shards copied")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        die("usage: glm53_ablit.py PARENT OUT")
    main(os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2]))
