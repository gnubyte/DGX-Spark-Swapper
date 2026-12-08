"""What a model card needs in memory, and how fast this box's memory lets it decode: estimates for the page's memory
and speed views.

They come from the card's catalog numbers, its "memory" and "speed_model" after the chosen build, window and switches
(Engine._apply_choices), and from the platform's bandwidth (hardware.bandwidth). This is arithmetic only, with no I/O,
so it can run on every status poll. A missing or broken number leaves its part out instead of raising.

Units: memory in GiB (2^30 bytes), as the start gates (min_free_gib, gpu_gib) count it; bandwidth in GB/s and the data
read per token in GB (10^9 bytes), as bandwidth figures are published.
"""
from __future__ import annotations

import math

import hardware

GIB = 2**30
GB = 1e9
# What Engine.wait_memory waits for when a card doesn't give its "min_free_gib"
DEFAULT_FREE_GIB = 95
# Where the speed curve is worked out (tokens already in the chat), up to the card's window, which ends it
CURVE_POINTS = (0, 8192, 32768, 131072, 524288, 2097152)


def num(x) -> float | None:
    """`x` as a finite number of at least 0, or None: missing, negative, or not a number (true and false aren't)."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    x = float(x)
    return x if math.isfinite(x) and x >= 0 else None


def _tokens(x) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) and x > 0 else None


def window_label(m: dict, tokens) -> str:
    """"128K" for 131072 tokens: the card's own label for that window when it has one."""
    contexts = m.get("contexts") if isinstance(m, dict) else None
    for c in contexts if isinstance(contexts, list) else []:
        if isinstance(c, dict) and _tokens(c.get("tokens")) == _tokens(tokens) and isinstance(c.get("label"), str) \
                and c["label"]:
            return c["label"]
    tokens = _tokens(tokens)
    if not tokens:
        return "?"
    return f"{tokens // 1048576}M" if tokens % 1048576 == 0 else f"{tokens // 1024}K"


def gate(m: dict, platform: str) -> tuple[str, float]:
    """What a card's start is checked against: ("gpu", its gpu_gib) for a llama.cpp card on a Strix Halo, which doesn't
    start without that much GPU memory (Engine.preflight); else ("free", its min_free_gib), the memory that must be
    available before it starts (Engine.wait_memory)."""
    gpu = num(m.get("gpu_gib"))
    if m.get("kind") == "llamacpp" and platform == hardware.AMD_STRIX_HALO and gpu:
        return "gpu", gpu
    free = num(m.get("min_free_gib"))
    return "free", DEFAULT_FREE_GIB if free is None else free


def memory_plan(m: dict, platform: str, context_tokens: int | None = None) -> dict:
    """The card's start gate split into what fills it, for the memory strip: {"need_gib", "gate": "free" | "gpu",
    "parts": [{"part", "label", "gib"}], "over": bool, "estimate": True}.

    need_gib is the gate after the choices (gate()). The parts are the weights, the KV cache at `context_tokens` (the
    card's window by default), the per-chat state, the vision projector and the drafter, then "engine": the engine's
    own buffers and the headroom the gate keeps, which is whatever the others leave, so the parts add up to need_gib.
    When the others come to more than the gate, "engine" is 0 and "over" is true. A card without a "memory" entry is a
    single part, "total"."""
    kind, need = gate(m, platform)
    need_t = round(need * 10)
    out = {"need_gib": need_t / 10, "gate": kind, "parts": [], "over": False, "estimate": True}
    mem = m.get("memory") if isinstance(m.get("memory"), dict) else None
    if not mem:
        out["parts"] = [{"part": "total", "label": "Needs", "gib": need_t / 10}]
        return out
    tokens = _tokens(context_tokens) or _tokens(m.get("context"))
    streams = max(1, int(num(mem.get("streams")) or 1))
    known: list[tuple[str, str, float | None]] = [("weights", "Weights", num(mem.get("weights_gib")))]
    per_token, pool = num(mem.get("kv_bytes_per_token")), num(mem.get("kv_pool_tokens"))
    if per_token and pool:
        # an engine that reserves its KV cache up front (vLLM, SGLang) holds the whole pool, whatever the window
        known.append(("kv", f"KV cache · {window_label({}, int(pool))}-token pool", per_token * pool / GIB))
    elif per_token and tokens:
        chats = 1 if mem.get("kv_shared") else streams    # llama.cpp's --kv-unified: the chats share one window
        known.append(("kv", f"KV cache · {window_label(m, tokens)}" + (f" × {chats}" if chats > 1 else ""),
                      per_token * tokens * chats / GIB))
    state = num(mem.get("state_mib"))
    if state is None:
        state = num(mem.get("state_mib_per_stream"))
    if state:
        known.append(("state", "Per-chat state", state * streams / 1024))
    known += [("mmproj", "Vision projector", num(mem.get("mmproj_gib"))),
              ("draft", "Drafter", num(mem.get("draft_gib")))]
    if kind == "free" and mem.get("offload_in_page_cache") is True:
        # tables the engine reads from the disk as it needs them, which the free-memory gate counts (page cache)
        known.append(("offload", "Tables read from the disk", num(mem.get("offload_gib"))))
    # each part to the nearest tenth of a GiB; "engine" takes what they leave, so the strip adds up to need_gib exactly
    known = [(p, label, round(g * 10)) for p, label, g in known if g]
    parts = [{"part": p, "label": label, "gib": t / 10} for p, label, t in known if t > 0]
    rest = need_t - sum(t for _, _, t in known)
    parts.append({"part": "engine", "label": "Engine and headroom", "gib": max(rest, 0) / 10})
    out.update(parts=parts, over=rest < 0)
    return out


def speed_plan(m: dict, platform: str, context_tokens: int | None = None, measured=None,
               bandwidth: dict | None = None) -> dict | None:
    """How fast the card can decode on this box's memory bandwidth, for the speed view, or None without a usable
    "speed_model": {"read_gb_per_token", "spec_gbs", "effective_gbs", "efficiency", "ceiling_tok_s", "curve",
    "drafts", "measured_tok_s", "estimate": True}.

    Each decoded token reads read_gb_per_token of weights, the chat's fixed state and the KV cache of the tokens
    already in the chat, so it can't go faster than spec_gbs × efficiency ÷ those GB: "ceiling_tok_s" at the start of
    a chat, and "curve" ([tokens in the chat, tok/s]) as the chat grows, up to the window `context_tokens`. "drafts"
    are the speed-ups its drafts give on top when they're on; "measured_tok_s" is this box's own figure (`measured`:
    the record or the number). `bandwidth` is hardware.bandwidth's answer for this box (the platform's by default).
    A card's efficiency is a Linux figure: a box that reaches a smaller share of its peak (the Windows edition) gets
    the same fraction less."""
    sm = m.get("speed_model") if isinstance(m.get("speed_model"), dict) else None
    if not sm:
        return None
    bw = bandwidth if isinstance(bandwidth, dict) else hardware.bandwidth(platform) or {}
    spec = num(bw.get("spec_gbs"))
    read = num(sm.get("read_gb_per_token"))
    if read is None:
        read = num(sm.get("gb_per_token"))
    if read is None and num(sm.get("active_params_b")) and num(sm.get("bits_per_weight")):
        read = sm["active_params_b"] * sm["bits_per_weight"] / 8
    if not spec or not read:
        return None
    effective = num(bw.get("effective_gbs")) or spec
    base = hardware.BANDWIDTH.get(platform) or {}
    usual = (num(base.get("effective_gbs")) or effective) / (num(base.get("spec_gbs")) or spec)
    eff = num(sm.get("efficiency"))
    if not eff or eff > 1:
        eff = usual            # no figure for this card: a plain decode's usual share of the peak
    eff = eff * (effective / spec) / usual
    mem = m.get("memory") if isinstance(m.get("memory"), dict) else {}
    state = num(mem.get("state_mib"))
    if state is None:
        state = num(mem.get("state_mib_per_stream"))
    fixed = read + (state or 0) * 2**20 / GB
    kv_gb = (num(mem.get("kv_bytes_per_token")) or 0) / GB
    window = _tokens(context_tokens) or _tokens(m.get("context"))
    points = sorted({p for p in CURVE_POINTS if p < window} | {window}) if window else [0]
    curve = [[p, round(spec * eff / (fixed + p * kv_gb), 1)] for p in points]
    drafts = sm.get("drafts")
    got = num(measured.get("decode") if isinstance(measured, dict) else measured)
    return {"read_gb_per_token": round(read, 2), "spec_gbs": bw.get("spec_gbs"),
            "effective_gbs": bw.get("effective_gbs"), "efficiency": round(eff, 3), "ceiling_tok_s": curve[0][1],
            "curve": curve,
            "drafts": dict(drafts) if isinstance(drafts, dict) else None,
            "measured_tok_s": round(got, 1) if got else None, "estimate": True}
