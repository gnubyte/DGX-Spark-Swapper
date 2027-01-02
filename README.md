# Spark Swapper

A calm, multi-user web control panel for local LLM boxes — the **NVIDIA DGX Spark**
and the **AMD Strix Halo** (Ryzen AI Max+ 395, 128 GB). Switch between the models it
serves with one click, install new ones with their published speed and context in
front of you, make pictures and videos with models on the box, connect Vision and your
coding tools, and let it keep itself up to date — all over HTTPS with a self-signed
certificate.

On a Strix Halo PC running **Windows**, the [Windows edition](#windows-edition-amd-strix-halo) does the
same from an MSI: no administrator rights, nothing to set up but the AMD graphics driver.

Built with Python (standard library only) + a small vanilla-JS frontend. No pip,
no npm on the host.

![Setup](docs/screenshots/00-setup.png)
![Dashboard](docs/screenshots/02-dashboard.png)
![Provisioning](docs/screenshots/04-provisioning.png)
![Users](docs/screenshots/05-users.png)
![Credentials](docs/screenshots/03-credentials.png)

---

## What it does

**Models tab**

- Shows which model is serving right now (or that the box is idle/loading), with a
  live memory meter (stacked by what holds the memory: the chat model, the voice, pictures,
  the Images and Video servers, the rest) and health dots for the HTTPS front and the
  OpenClaw gateway.
- Every model the box can run, with its **context window and speed**: the speed its
  recipe publishes (one request, and the total across several at once), and the speed
  Spark Swapper **measured on this box** the last time it loaded the model. Each card also
  shows what the model holds in memory and how fast the box's memory bandwidth lets it go
  (see [Memory and speed](#memory-and-speed)).
- **Install** on a model that isn't on the box yet: clones its recipe, builds or pulls
  its image, downloads its weights (resumable, checksum-verified) — and streams the log.
- **Switch to this**: stops the running model, waits for memory to free up, starts the
  other one, checks it answers (and times it), and repoints OpenClaw at it
  (`agents.defaults.model.primary`, image, compaction and memory-flush models, via
  `openclaw config patch`, then restarts the gateway). If the new model fails to load,
  the previous one is brought back automatically.
- **＋ Add from Hugging Face** (admin): paste a model's link. Spark Swapper looks the repo
  up, says whether this box can run it (format, size, memory, disk) and with which engine,
  then downloads it into the shared Hugging Face cache and sets the engine up — a card
  appears and **Switch to this** works like any other. See [Adding models from Hugging
  Face](#adding-models-from-hugging-face).
- **Delete…** (admin): takes a model off the box and frees its disk — container, weights,
  engine image, recipe checkout, kernel caches, measured speed, its OpenClaw provider
  entry — after showing exactly what goes and what stays because another installed model
  uses it.

**Images and Video tabs** — picture and video models, each tab running one at a time as a server
of its own on the box (vLLM-Omni on the DGX Spark, stable-diffusion.cpp's `sd-server` on the Strix
Halo, Linux and Windows): beside the chat model when there's memory for both, or instead of it.
Install them (accepting the license where one asks), start them, try a prompt, remove them. See
[Images and Video](#images-and-video-picture-and-video-models).

**Music tab** (DGX Spark) — music models as a server of their own: ACE-Step 1.5 (songs with vocals, about 8 s a
song), MiniMax Music 3 and YuE2 3B (lyrics to song, instead of the chat model) and Stable Audio Open (instrumental).
Install, start, give a style and lyrics, play and download the song. See [Music](#music-songs-from-a-style-and-lyrics).

**3D tab** (DGX Spark) — Sandflow's Dust models turn a description or pictures into a 3D object (GLB) you can turn
around and download. See [3D](#3d-objects-from-words-or-pictures).

**Memory tab** — what holds the box's memory and how that changed over the last hour: the whole memory by kind and
by who holds it, a chart with every switch and container start marked, what changed, and each container's and
process's share. See [The Memory tab](#the-memory-tab).

**Voice tab** — what Vision Server (Sparkia) speaks and hears with, in the Vision apps and on
the phone: Kokoro, **NVIDIA Magpie TTS Multilingual** or **Magpie TTS Zeroshot** for speaking,
**Parakeet TDT** v2 (English), v3 or Ultra (25 languages) for listening. Install, use and remove
the downloaded ones; Vision Server follows the choice from its next conversation. See
[Voice](#voice-what-vision-server-speaks-and-hears-with).

**Storage tab** — how full the disk is (with the models' share of it), what each model
takes (weights, image, recipe, caches — expandable), how much deleting it would really give
back, and a list of **other things on the disk** that no model accounts for (old
checkpoints, unused docker images, docker's build cache) with a button to remove each.
Every model card also shows its size on disk, and the Models tab footer a disk meter.

**Connect tab** — everything another app needs: the OpenAI-compatible base URL, API
key and current model ID (with a **Test** button), **connection codes for Vision**,
ready-to-paste setup for curl, Python, JavaScript, Continue, Cline / Roo / Kilo, Aider,
OpenCode, Qwen Code, Claude Code (with a model that speaks the Anthropic API) and
OpenClaw, and how to trust the certificate on macOS, Windows, Linux, Node, Python and AWS.

**Provisioning tab** — detects what's present and installs what's not. It adapts to the
hardware:

| | DGX Spark | Strix Halo |
|---|---|---|
| git | ✓ | ✓ |
| Docker + NVIDIA GPU passthrough | ✓ | |
| AMD GPU drivers (Mesa RADV, Vulkan) | | ✓ |
| llama.cpp — Unsloth's Vulkan build with MTP drafts, checksum-verified | | ✓ |
| stable-diffusion.cpp — `sd-server`'s Vulkan build, for the Images and Video tabs, checksum-verified | | ✓ |
| GPU memory limit (`ttm.pages_limit`, ~108 GiB; needs a reboot) | | ✓ |
| DeepSeek 1214 host setup (headless boot, `kho=off`, GB10 sysctls, spark-attic; may need a reboot) | ✓ | |
| OpenClaw (Node.js + the `openclaw` npm package) | ✓ | ✓ |
| HTTPS front: nginx on `:11443`, **requires the API key** | ✓ | ✓ |

On the DGX Spark, llama.cpp comes with the models that use it: installing the Qwen4 or Ripple
card builds its image from llama.cpp's official CUDA release. vLLM-Omni comes the same way, with
the first picture or video model.

**Users tab** (admin) — add users, reset passwords, remove accounts.

**Settings tab** (admin) — updates (see below), a Hugging Face token for gated models, an
NGC API key for NVIDIA's speech models, what this box is, which version it runs and the day
that came out, and this browser's theme.

**Theme** — in the page footer for everyone, and under *This browser* on the Settings tab:
Evergreen (the default, light or dark as the system is), Evergreen light, Evergreen dark, or
one of four dark terminal themes, Phosphor, Neon, Mono and Ice. Each browser keeps its own.

---

## Models

Speeds are tokens per second for one request (decode), from each recipe's own
benchmarks; "across 8" is the total with eight requests at once. Spark Swapper also
measures every model on your box when it loads it, and shows that next to these. Each card
also shows what it holds in memory and the fastest the box's memory bandwidth lets it decode
([Memory and speed](#memory-and-speed)).

### DGX Spark (NVIDIA GB10, 128 GB)

| Model | Recipe | Context | Speed |
|---|---|---:|---|
| **Qwen3.8 27B** (TensorFold, DFlash2) | [MiaAI-Lab/Qwen3.8-27B-DGX-Spark-TensorFold](https://github.com/MiaAI-Lab/Qwen3.8-27B-DGX-Spark-TensorFold) | 262,144 | 58.3 prose · 136.9 code · 220.6 across 8 |
| **Qwen3.8 Flash Next** (TensorFold v1.2.7 Zig engine, NVIDIA FP4, MTP) — images; video, PDFs and abliterated optional | [MiaAI-Lab/Qwen3.8-Flash-Next-Single-DGX-Spark-TensorFold](https://github.com/MiaAI-Lab/Qwen3.8-Flash-Next-Single-DGX-Spark-TensorFold) | 262,144 or 131,072; 524,288 or 1,048,576 on its long-context build | 58.5 prose · 51.9 code · 230.1 across 5 (prefill ≈2,300/s); long-context build 64.4 · 200.9 across 8 at 262K |
| **Qwen4 35B-A3B** UD-Q4_K_XL, UD-Q5_K_M, UD-Q6_K or UD-Q8_K_XL (llama.cpp b12973 CUDA, MTP) — takes images · *experimental* | [unsloth/Qwen4-35B-A3B-GGUF](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF) · [Unsloth's guide](https://unsloth.ai/docs/models/qwen4) | 131,072 to 1,048,576 (262,144 by default) | UD-Q4_K_XL 75–81 with MTP, 62.8–65.5 without (Unsloth's RTX Spark runs); UD-Q5_K_M ≈65, UD-Q6_K ≈60, UD-Q8_K_XL ≈45 estimated; measured on your box · 25–41 GB of weights + an 11.5–22 GB engram read from the disk |
| **Qwen4 35B-A3B NVFP4** (vLLM Qwen4 image, MTP drafts) — takes images · *experimental* | [RadixArk/Qwen4-35B-A3B-NVFP4](https://huggingface.co/RadixArk/Qwen4-35B-A3B-NVFP4) · [tonyd2wild/Qwen4-35B-A3B-DGX-Spark](https://github.com/tonyd2wild/Qwen4-35B-A3B-DGX-Spark) | 262,144 (131,072 or 524,288) | 48.1 prose · 140.9 across 4, a ~9.6K-token prompt in 1.79 s (tonyd2wild's Spark runs) · 46.9 GB of weights, the SGLang card's download |
| **Qwen4 35B-A3B NVFP4** (SGLang Qwen4 branch, DFlash2 drafts) — takes images · *experimental* | [RadixArk/Qwen4-35B-A3B-NVFP4](https://huggingface.co/RadixArk/Qwen4-35B-A3B-NVFP4) + [RadixArk/Qwen4-35B-A3B-Dflash2](https://huggingface.co/RadixArk/Qwen4-35B-A3B-Dflash2) · [SGLang cookbook](https://docs.sglang.io/cookbook/autoregressive/Qwen/Qwen4-35B-A3B) | 262,144 (131,072 or 524,288) | 49.1 prose · 115.6 across 4 ([tonyd2wild's Spark runs](https://github.com/tonyd2wild/Qwen4-35B-A3B-DGX-Spark)); SGLang's 104.1 is at the drafter card's acceptance (4.35 a step, against 2.09 on prose) · 46.9 GB of weights |
| **Ripple 65B Preview** AD-Q4_K_M, AD-Q6_K or Q8_0 (llama.cpp b12973 CUDA, DFlash2 drafts optional) — text only · *experimental* | [AtomicChat/Ripple-65B-Preview-GGUF](https://huggingface.co/AtomicChat/Ripple-65B-Preview-GGUF) + [Beinsezii/Ripple-65B-Preview-DFlash2-GGUF](https://huggingface.co/Beinsezii/Ripple-65B-Preview-DFlash2-GGUF) · [Ricursive's model card](https://huggingface.co/ricursiveAI/Ripple-65B-Preview) | 32,768 to 262,144 (131,072 by default) | ≈5.4 AD-Q4_K_M, ≈3.6 AD-Q6_K, ≈3.0 Q8_0, all estimates from Myric's Spark runs on another build; 16.9 with DFlash2 drafts in greedy runs, much less at the card's temperature 1.0; measured on your box · 40–69 GB of weights + a 4.3 GB drafter |
| **DeepSeek V4.1 Flash 1017** (ds4-dfm-rs, VQ-GGUF ~1.6-bit experts, MTP) — images, tool calls · *experimental* | [dedene/DeepSeek-V4.1-Flash-1017-DGX-Spark](https://github.com/dedene/DeepSeek-V4.1-Flash-1017-DGX-Spark) · [Baekpica/DeepSeek-V4.1-Flash-1017-VQ-GGUF](https://huggingface.co/Baekpica/DeepSeek-V4.1-Flash-1017-VQ-GGUF) | 1,048,576 (the model's own; the engine refuses --ctx) | 39.4 decode · 1,145 prefill at ~32K (dedene's Spark agent benchmark, io_uring on); measured on your box · 105.8 GiB of weights in memory + 189 GiB of Engram tables read from the SSD |
| **DeepSeek V4.1 Flash 1214** (TensorFold dsv41-serve, EXL3 1.55bpw, native CUDA Vision; DSpark off for reliable swaps) — images, parallel tool calls, OpenAI + Anthropic APIs · *experimental; dedicated headless Spark* | [MiaAI-Lab/DeepSeek-V4.1-Flash-1214-One-DGX-Spark](https://github.com/MiaAI-Lab/DeepSeek-V4.1-Flash-1214-One-DGX-Spark) v2.0.0 · [EXL3 checkpoint](https://huggingface.co/Mia-AiLab/DeepSeek-V4.1-Flash-1214-One-DGX-Spark) | 1,048,576, four chats sharing the KV pool | ~29 decode without DSpark · 2,653 prefill at 32K (recipe benchmarks); measured on your box · 104.7 GiB of weights + 1.75 GiB shared KV · ~600 GiB install working space |
| **YoungAi DeepSeek V4.1 Flash** (YoungAi ds4-server, VQ-GGUF vq8sh14 + q4_K, MTP, coding sidecar) — images, tool calls · *experimental* | [wenzhouwu/YoungAi-DeepSeek-V4.1-Flash](https://huggingface.co/wenzhouwu/YoungAi-DeepSeek-V4.1-Flash) | 1,048,576 (the model's own) | 45.5 decode · 1,055 prefill (the author's Spark figures); measured on your box · 105.8 GiB of weights in memory + 203 GB of n-gram tables read from the SSD |
| **MedGemma 2** 26B-A4B UD-Q8_K_XL (llama.cpp b12973 CUDA; UD-Q4_K_XL, BF16 or E4B in Options…) — *Medical*, images, tool calls · *experimental* | [unsloth/medgemma-2-26B-A4B-it-GGUF](https://huggingface.co/unsloth/medgemma-2-26B-A4B-it-GGUF) · [Unsloth's guide](https://unsloth.ai/docs/models/medgemma-2) | 131,072 or 65,536 | not published — measured on your box · 25.7 GiB of weights + a 1.1 GiB vision projector · not for clinical use |
| **Mistral 5 Nano** Preview, 95B-A7B MXFP4_MOE (llama.cpp built from `80ca635e`, the commit that added the architecture; MTP drafts in Options…) — images, tool calls, reasoning effort low/high/max · *experimental* | [loom-fun/NemoChonk-Nano-95B-A7B-Preview-GGUF](https://huggingface.co/loom-fun/NemoChonk-Nano-95B-A7B-Preview-GGUF) of [mistralai/NemoChonk-Nano-95B-A7B-Preview](https://huggingface.co/mistralai/NemoChonk-Nano-95B-A7B-Preview) · [Mistral's announcement](https://mistral.ai/news/mistral-5/) | 262,144, 131,072, or 1,048,576 (experimental) | not published for a GB10 — measured on your box · 49.7 GiB of weights + a 3.1 GiB vision projector (+3.3 GiB MTP head) · Mistral 5 Ecosystem Open-Weight License (a modified MIT: Model-as-a-Service and US$1B+ companies need Mistral's commercial license). Mistral 5 Flash (422B) has no card: its smallest quantization is 196 GiB |
| **Hy4.1 Flash** 220B-A12B Q4_K_M (llama.cpp b13681 CUDA, Engram table read from the SSD) — images, tool calls, thinking on or off · *experimental* | [Xylolabs/Hy4.1-flash-GGUF](https://huggingface.co/Xylolabs/Hy4.1-flash-GGUF) of [tencent/Hy4.1-flash](https://huggingface.co/tencent/Hy4.1-flash) | 131,072, 65,536, or 262,144 (experimental) | not published — measured on your box · 91.1 GiB of weights + a 1 GiB vision projector + a 35.6 GB Engram table read from the SSD · Tencent Hy License (businesses with over US$50M a year, or products with over 100M monthly users, need Tencent's license to serve it to others) |
| **GLM-5.3-Flash** (TensorFold 1.3.0 native Zig engine, 1210 release pinned, EXL3 2.5bpw, DFlash2) — images and video, tool calls · *experimental* | [gnubyte/GLM-5.3-Flash-1210-DGX-Spark](https://github.com/gnubyte/GLM-5.3-Flash-1210-DGX-Spark) (Spark Swapper's stability fork of [MiaAI-Lab's](https://github.com/MiaAI-Lab/GLM-5.3-Flash-1210-DGX-Spark)) · [Mia-AiLab/GLM-5.3-Flash-EXL3-2.5bpw](https://huggingface.co/Mia-AiLab/GLM-5.3-Flash-EXL3-2.5bpw) | 327,680 auto-fitted (the largest that fits, up to 320K), or a fixed 262,144 or 131,072 | 44.7 decode · 76.0 across 4 · 1,865 prefill at 32K (the recipe's sparkDash figures); measured on your box · ~100.3 GiB of weights in memory + a ~2 GiB DFlash2 drafter |
| **Nemotron 3.5 Bolt** 74B-A9B (TensorFold Zig engine, IQ2_XXS + NVFP4, LiLiCorr drafts) | [MiaAI-Lab/Nemotron-3.5-Bolt-TensorFold-DGX-Spark](https://github.com/MiaAI-Lab/Nemotron-3.5-Bolt-TensorFold-DGX-Spark) | 262,144 | 73.7 prose · 137.3 code · 240.3 across 8 · 16 streams, 23 GB of weights |
| **Nemotron 3.5 Lightning** 30B-A3B (SGLang, DSpark) | [MiaAI-Lab/Nemotron3.5-Lightning-DGX-Spark-RTX-5090-6000-PRO](https://github.com/MiaAI-Lab/Nemotron3.5-Lightning-DGX-Spark-RTX-5090-6000-PRO) | 1,048,576 | ≈124 · ≈355 across 8 (community measurement with vLLM; the recipe publishes none) |
| **Laguna S 2.1** 118B (vLLM 0.25.1, NVFP4, DFlash) | [MiaAI-Lab/Laguna-S-2.1-DGX-Spark-RTX-6000-PRO](https://github.com/MiaAI-Lab/Laguna-S-2.1-DGX-Spark-RTX-6000-PRO) | 262,144 | 76.7 · 139.6 across 4 (the recipe's chart) |
| **Inkling 2 Mini** 26B-A3B looped MoE (vLLM Inkling build, NVFP4 + MXFP8, DSpark) — takes images | [thinkingmachines/Inkling-2-Mini](https://huggingface.co/thinkingmachines/Inkling-2-Mini) · [vLLM recipe](https://recipes.vllm.ai/thinkingmachines/Inkling-2-Mini) | 262,144 (1,048,576 native) | ≈35.9 · ≈80.9 across 4 (a Spark owner's [forum measurement](https://forums.developer.nvidia.com/t/inkling-2-mini/389745) on another engine; measured on your box) · 20 GB of weights |
| Ornith 1.5 122B EXL3 4-bit (ExLlamaV3 + TabbyAPI) — *experimental* | [Mia-AiLab/Ornith-1.5-122B-EXL3-EAQv1-4-bpw](https://huggingface.co/Mia-AiLab/Ornith-1.5-122B-EXL3-EAQv1-4-bpw) | 131,072 (262,144 native) | not published — measured on your box |
| Qwen3.8 Flash Next, NVIDIA FP4 (vLLM b12x) | [nvidia/Qwen3.8-Flash-Next-FP4-Local](https://huggingface.co/nvidia/Qwen3.8-Flash-Next-FP4-Local) | 262,144 | not published — measured on your box; shares its weights with the TensorFold recipe |
| Qwen3.8 27B (SGLang, EAGLE) | [MiaAI-Lab/Qwen3.8-27B-SGLang-DGX-Spark](https://github.com/MiaAI-Lab/Qwen3.8-27B-SGLang-DGX-Spark) | 1,000,000 | 24.2 code · ~18 prose |
| Qwen3.8 Flash Next (vLLM) — *superseded by the TensorFold recipe* | [MiaAI-Lab/Qwen3.8-Flash-Next-Single-DGX-Spark](https://github.com/MiaAI-Lab/Qwen3.8-Flash-Next-Single-DGX-Spark) | 524,288 | 48.7 · 162.9 across 8 |

Flash Next's TensorFold recipe serves NVIDIA's quantization-aware-distilled FP4 checkpoint
(GPQA Diamond 91.5 % against 92.2 % for bf16) on TensorFold v1.2.7: against the v1.1.4 build,
decode is 1 % faster alone and 37 % faster across five chats, and time to the first token is less
than half. A start needs about 108 GiB free (it loads ~81 GiB) and ~160 GB of disk. TensorFold
v1.2.7 has no YaRN, so the card's 512K and 1M windows run the recipe's long-context build instead
(below). Its options (window, abliterated, video, PDFs) are under [Model options](#model-options). Spark
Swapper measures every model on your box when it loads it and shows that next to the published
figure.

The TensorFold and Nemotron recipes run as the box's user (who is added to the
`docker` group), bound to `127.0.0.1`; other machines reach them through the HTTPS
front, which checks the API key. The TensorFold Flash Next and Bolt servers also check it
themselves (`TENSORFOLD_API_KEY`); the 27B and Lightning ones have no key of their own.
The front proxies a request under the box's public address as its `Host`, and the TensorFold
engine refuses a `Host` it doesn't recognise on a loopback bind (a DNS-rebinding check), so
the Flash Next, Bolt and GLM cards pass that address as `--allowed-host`; without it the first
request from another machine comes back a 403. The vLLM and TabbyAPI models are containers
Spark Swapper creates itself, with `--api-key`, bound to `127.0.0.1`.

Inkling 2 Mini isn't supported by a vLLM release yet, so its card runs vLLM's own
Inkling build (`vllm/vllm-openai:inkling-2-mini`, the arm64 image pinned to commit
`7cb5dae`) with the vLLM recipe's DGX Spark settings: 262,144 tokens of context, the
`inkling` reasoning and tool-call parsers, DSpark drafts from the checkpoint's own MTP
head. It claims half the Spark's memory (`--gpu-memory-utilization 0.5`). Images go in as
`image_url` parts (up to 8 per request, each side 40–4,096 px). It reasons at *high*
effort by default; send `chat_template_kwargs: {"reasoning_effort": "low"}` (or `none`,
`minimal`, `medium`, `xhigh`, `max`) for less. Replies are capped at 32,768 tokens unless
the request sets `max_tokens`, because the model card warns of long reasoning loops. If
the DSpark drafts won't start on your box, drop `--speculative-config` in a site override.

Qwen4 35B-A3B (released 3 December 2026) needs llama.cpp b12969 or newer, which no Spark
engine image has yet, so its card runs llama.cpp **b12973** from the project's own arm64
CUDA 13.5 release, which carries kernels for the Spark's GB10 (`sm_121a`). The install
builds a small image (`swapper/llama-cpp-cuda:b12973`) from that release and its CUDA
runtime libraries, checking both against the SHA-256 the release publishes (nothing is
compiled), and downloads one quantization and the `mmproj-BF16` vision projector at a
pinned commit, not the repo's other quantizations. **Options…** chooses which: `UD-Q4_K_XL`
(36 GB, the fastest), `UD-Q5_K_M` (42 GB, the default), `UD-Q6_K` (51 GB) or `UD-Q8_K_XL`
(62 GB, the closest to the original). Each is its own download, kept when another is chosen;
`UD-Q6_K` and `UD-Q8_K_XL` share their engram, so the second of them takes 22 GB less. Each
quantization is two files: the model with its built-in MTP head (drafts at depth 2), and
the engram, an n-gram table llama.cpp keeps on the CPU side and reads from the disk
as it's needed (`--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU`, as in
Unsloth's guide), so the first prompts after a start are slower. Thinking is on by
default; send `reasoning_effort` (`xhigh`, `high`, `low` or `off`) at the top level of a
request to change it. llama-server also speaks the Anthropic API, so Claude Code can use it.
This card drafts with Qwen4's own MTP head; RadixArk's DFlash2 drafter and the NVFP4 weights run on
SGLang, on the next card.

Unsloth rewrote the GGUF repo's history after the release, so the commit 2.4 pinned
(`a1d33fca`) is gone from Hugging Face and a fresh install failed. The card now pins
`85a51187`, which holds the same files. A box that downloaded `UD-Q5_K_M` at the old commit
has those files linked into the new one when Spark Swapper starts (`carry_from`): nothing is
downloaded again.

**Qwen4 35B-A3B NVFP4** is the setup behind SGLang's Spark figures: RadixArk's NVFP4
checkpoint (experts in FP4, the n-gram table in FP8; 46.9 GB, all of it in memory) with
RadixArk's DFlash2 drafter, which proposes a block of 8 tokens that SGLang checks at once.
DFlash2 reads hidden states that only SGLang's open Qwen4 pull request
([sgl-project/sglang#55182](https://github.com/sgl-project/sglang/pull/55182)) captures; the
published `lmsysorg/sglang:qwen4` image was built without them. So the install builds
`swapper/sglang-qwen4:pr55182-b69214f`: that image, pinned by digest, with the pull request's
Python source at commit `b69214f` laid over it, the download checked against its SHA-256.
The pull request pins the same sglang-kernel and flashinfer the image has, so nothing is
compiled. The card runs the cookbook's Spark settings (`--mem-fraction-static 0.65`, eight
chats at once, an FP8 indexer, flashinfer linear attention) and keeps SGLang's compiled
kernels in `~/.cache/sglang-qwen4`, so only the first start takes 9–13 minutes. On a Spark
this setup measured 49.1 tok/s for one chat on ordinary prompts and 115.6 across four, with
2.09 tokens accepted per verification step
([tonyd2wild/Qwen4-35B-A3B-DGX-Spark](https://github.com/tonyd2wild/Qwen4-35B-A3B-DGX-Spark)).
SGLang's 104.1 tok/s goes with the acceptance on the drafter's card, 4.35, pooled over maths,
code and chat benchmarks: 49.1 × 4.35 / 2.09 ≈ 102. So expect about 50 on prose and more on
predictable text. vLLM with the same NVFP4 weights and MTP measured 48.1 alone and 140.9 across
four on the same box. The DFlash2 drafter's model card names no license.

**Qwen4 35B-A3B NVFP4 on vLLM** runs the same checkpoint on the image vLLM's own Qwen4 recipe
points to, `vllm/vllm-openai:qwen4` (vLLM `0.1.dev26393+gf247de72b`: Qwen4 support,
[vllm-project/vllm#71659](https://github.com/vllm-project/vllm/pull/71659), wasn't merged yet).
The install pins it by the digest of its manifest list and tags it `swapper/vllm-qwen4:f247de7`,
adding nothing, so a re-pushed tag can't change what the card runs. It follows the setting
tonyd2wild's runs call the best all-round: Qwen4's MTP head drafting one token a step,
`--gpu-memory-utilization 0.62` (0.75 froze the box), an FP8 KV cache (the model's own FP4
cache needs FlashInfer sources the image doesn't ship) and the n-gram table read from the disk
(`--engram-config '{"disk_offload":true}'`), which leaves room for ~3.5M tokens of KV cache.
It measured 48.1 tok/s alone, 140.9 across four and a ~9.6K-token prompt in 1.79 s: about 2%
behind SGLang with DFlash2 for one chat, ahead with several, and ready in about 2 minutes
instead of 9–13. The weights are the SGLang card's download, so with one card installed the
other adds only its image. Neither setup's accuracy has been measured on a Spark; the drafts
(MTP or DFlash2) don't change what the model says, so any difference from the FP8 model comes
from the NVFP4 weights.

**Ripple 65B Preview** (Ricursive Intelligence, Apache-2.0, released 4 November 2026) is a dense 65B
model for coding and agents: text only, with tool calls in its GGUF's own ChatML template. Its card
runs AtomicChat's imatrix GGUFs at a pinned commit on the same llama.cpp b12973 image as Qwen4
(llama.cpp has Ripple's architecture and DFlash2 drafts from b12416), one chat at a time. Dense
means every token reads all of the weights, so expect about 5 tok/s at 4-bit and 3 at 8-bit, and
less as a chat fills the window. Those are estimates: Myric measured 5.4 tok/s on a Spark with a
slightly smaller Q4_K_M on an earlier, patched build, and no AD-Q6_K or Q8_0 run on a Spark is
published. The **DFlash2 drafts** switch (*experimental*, off by default) adds Beinsezii's DFlash2
drafter, which proposes up to 16 tokens a step for llama.cpp to check; Myric's greedy runs reached
16.9 tok/s (about 8.5 sustained in an agent loop), but the card samples at Ricursive's temperature
1.0, where drafts help much less. Ripple decides for itself whether to think (its answer then opens
with `<think>`); llama.cpp's `--reasoning off` doesn't stop it, so the card doesn't pass it.
Ricursive's own Spark launcher (`spark.py`: SGLang with the NVFP4 weights and DFlash2 tree drafts,
about 19.5 tok/s in their figures, at most 131,072 tokens, run outside Docker) is faster but isn't
packaged here. Not yet run on a Spark with Spark Swapper.

**DeepSeek V4.1 Flash 1017** (DeepSeek's October 17 update of V4.1 Flash, MIT) is Baekpica's
vector-quantized GGUF sized for one 128 GB Spark: routed experts at about 1.6 bits a weight,
everything else q4_K, the model's own three-tower MTP drafter embedded in the base, and the
**1017 Engram tables** (189 GiB) read from the SSD a row at a time as they are needed. It runs
on **ds4-dfm-rs** v0.1.3, the engine the recipe
([dedene/DeepSeek-V4.1-Flash-1017-DGX-Spark](https://github.com/dedene/DeepSeek-V4.1-Flash-1017-DGX-Spark))
was built for; the install builds that engine from its pinned commit (`make cuda-spark`, sm_121a)
and downloads about 318 GB — the 113.6 GB base joined from 40 parts in place, the two 1017 Engram
shards and the 0.9 GB vision sidecar — each file checked against the recipe's pinned SHA256SUMS.
The window is the model's own 1,048,576 tokens: ds4-server reads it from the model and refuses
`--ctx`, and serves **one request at a time** (concurrent requests queue). The server takes about
110 GB of the Spark's 121, so stop every other model server first; the card's start waits for 115
GiB free. The container runs Docker's default seccomp profile with the three io_uring syscalls
allowed (the engine reads Engram rows with io_uring; without it prefill drops from ~1,100 to
~147 tok/s). The quantization is lossy on purpose — the recipe's card says it picks the same next
token as the full model 69–79% of the time — and the engine is young (v0.1.3). Thinking is off
unless the request asks for it (a top-level `"thinking": {"type": "enabled"}` or
`reasoning_effort`); the reasoning comes back in `message.reasoning_content`. DeepSeek recommends
temperature 1.0 and top_p 1.0. dedene's Spark agent benchmark (thinking off, one request at a
time) measured 39.4 tok/s decode weighted over code, prose and tool calls, 1,145 prefill at ~32K
and 12.1 agent-loop steps per minute; its prompt-injection resistance was the best of the five
models compared there. The Engram tables must be the 1017 shards this card downloads: the V4.1
ones load without an error and quietly run a mismatched model.

**DeepSeek V4.1 Flash 1214** now uses
[MiaAI-Lab's one-DGX-Spark TensorFold recipe v2.0.0](https://github.com/MiaAI-Lab/DeepSeek-V4.1-Flash-1214-One-DGX-Spark),
pinned at `6616215`, instead of the older llama.cpp/Unsloth card. It serves Mia's EXL3 1.7.1
`mul1` 1.55bpw checkpoint with 168 GB10 engine patches and native streaming
BF16 CUDA Vision. The recipe's held-out evaluation reports 93.43% top-1 agreement with the
source weights and 98.8% of the two-Spark 2.9bpw macro benchmark. DSpark is **off by default**:
its ~3 GiB allocation repeatedly crossed the engine's hard floor on later swaps. With DSpark off,
the full 1M context and native Vision remain, and the recipe gives about 29 tok/s (32.2 in Spark
Swapper's live test) instead of 55.5 alone / 103.8 across four with DSpark. Four chats share a full
1M-token FP8 KV pool; OpenAI and Anthropic Messages APIs, parallel tool calls, and up to 50 images
/ 40,000 visual tokens a request are supported.

This model needs a **dedicated, headless Spark**. Its full 1M KV + DSpark + Vision configuration
fits only with `kho=off`, `spark-attic` lending the 2,044 MiB display carveout, and
`vm.watermark_boost_factor=0`, `vm.swappiness=1`, `vm.compaction_proactiveness=0`. The model's
**Install** button applies and stages all of this, downloads the checksum-pinned spark-attic
0.1.9 release, and then prepares the model. If the desktop is running, **reboot once** when the
install says so: headless boot and `kho=off` take effect and attic installs automatically. The
desktop remains disabled on later boots. **Switch** refuses to stop the current model until
these checks pass; after the reboot it is again one click. No other model, container, notebook,
browser, IDE or large file transfer should share the box while it serves. Provisioning ▸
**DeepSeek 1214 host setup** reports the same state. To restore a desktop later, use
`sudo systemctl set-default graphical.target` and remove `kho=off` from `/etc/default/grub`
(the install keeps `grub.spark-swapper-dsv41.bak`), then rebuild GRUB and reboot.

Allow about **600 GiB of free NVMe** (the card budgets 650 GB): ~109 GiB of checkpoint, ~189 GiB
each of original and packed Engram shards, ~108 GiB for the first start's prepared fast-load
cache, plus the engine and build caches. Install downloads the checkpoint and only Engram
shards 47/48 at pinned Hugging Face revisions, hard-links them into the recipe, builds the
engine, packs Engram and generates the AOT assets. `PREPARE=0`, `AUTO_DOWNLOAD=0` and
`HF_HUB_OFFLINE=1` ensure a later switch does no installation work. The first switch writes the
fast-load cache; later starts are much faster. After stopping the old model, Spark Swapper performs
the same procfs operations as `setup-host-gb10.sh` in its trusted root code to drop caches and
compact memory before loading, without executing the user-owned checkout as root.
The server itself binds to loopback without a second API key; Spark Swapper's HTTPS front
enforces the site key for remote clients, and `--allowed-host` trusts the public hostname those
proxied requests carry. The old Unsloth 1214 files are not shared and can be
removed from **Storage**.

**GLM-5.3-Flash** (Z.AI's mixture of experts, MIT) runs from Mia's AI Lab's EXL3 quantization — routed
experts at 2.5 bpw, the dense, attention and output weights at their native 5/6-bit EXL3 — on TensorFold's
native Zig/CUDA server — TensorFold 1.3.0 (`81de26f6`) with the 96 engine patches of the recipe's 1210
release (`ccfc2be6`), from Spark Swapper's stability fork of the recipe, which the card pins (an unpinned checkout that moved would change the engine image's hash
and rebuild the engine, about an hour, inside a switch), built on the box for the GB10 at install. A switch
refuses to start until the image the pinned recipe runs (`prepare.sh --label`) is built. One Spark, one rank (TP=1): about 100 GiB of weights in memory, images and video in, tool calls,
thinking on request, and a 320K window, auto-fitted: if the engine refuses it for memory, the recipe starts
once more at the largest window that fits. The recipe's own 768K fits only with its 4.5 GiB reserve, and that
thin margin let a box run out of memory and freeze, so the fork keeps 7 GiB for the host (the page pool then
holds about 420K tokens; the model's native 1M needs its four-Spark build).
**Options…** picks the auto-fitted 320K (the default) or a fixed 256K or 128K, a **Tool-call guard** switch (on:
the recipe's `TF_TOOL_CALL_GUARD=1`, its fix for raw `<tool_call>` text in replies), and two more switches: **Thinking by
default** (off — a request asks for thinking with a top-level `thinking` field or `reasoning_effort`) and
**DFlash2 drafts** (on — incoai's drafter, ~2 GiB, **CC BY-NC-ND 4.0, non-commercial**; off serves without
it, slower, and keeps no non-commercial weights on the box). The install downloads the ~95 GiB checkpoint
and the drafter with Spark Swapper's own resumable, checksum-verified downloader and hard-links them into
the recipe's cache, so the recipe never needs the host's `hf` CLI; it then builds the engine image (~40 GiB,
about an hour). The recipe guards its own memory: it refuses to start with under 100 GiB available, and the
fork's memory guard checks every second, without starting other programs, and kills the engine outright when
available memory falls under 2 GiB or stays under 3.5 GiB for 2 s (the engine container is also the kernel OOM
killer's first choice, and Spark Swapper's own low-memory guard stops it at 1.5 GiB). The card's start waits for 110 GiB
free first. The server checks the API key (`TENSORFOLD_API_KEY`, which Spark Swapper sets) and binds to
127.0.0.1; other machines reach it through the HTTPS front, which proxies the request under the box's public
address as its `Host`. The engine refuses a `Host` it doesn't recognise on a loopback bind (a DNS-rebinding
check), so the card passes that address as `--allowed-host` — without it the first request from another
machine comes back a 403. The recipe's two-Spark and four-Spark modes and its block-FP8 and 4bpw checkpoints
need more than this box, so they aren't offered here.

**Abliterated** (off; *experimental*, admins only): the recipe's own abliterated weights (`ABLIT=1`,
[Mia-AiLab/GLM-5.3-Flash-EXL3-4bpw-TensorFold-Ablit](https://huggingface.co/Mia-AiLab/GLM-5.3-Flash-EXL3-4bpw-TensorFold-Ablit):
drowzeys's Keys tensors, layers 15–43's attention output projections with the refusal direction projected out)
are a ~164 GiB 4bpw tree that needs two Sparks. The switch serves them on one instead: before the first start
it builds an overlay of the 2.5bpw checkpoint in `~/.cache/glm53-single-spark/model-ablit` with those 29 BF16
`o_proj` tensors in place of its own 5-bit EXL3 ones, and the recipe serves it as `MODEL_SOURCE=local`. Only the 29
tensors are downloaded (2.3 GiB of byte ranges, never the whole repository), each checked against the sha256 the
repository's `ABLIT_META.json` records for it (that file against a pinned git blob id). The 10 shards that held
those layers are copied with headers that leave the old tensors out, their data unchanged; the rest are hard
links, so the overlay costs ~70 GB of disk. TensorFold reads each projection in the format it's stored in, and
packs BF16 ones to 8 bits at load, so it takes ~0.5 GiB more memory (~100.8 GiB). *The model has had its safety
refusals removed.* The weights are gated: accept their Responsible Use Agreement on Hugging Face while signed in,
and save a read token on **Settings ▸ Hugging Face**. The recipe measured its refusal and quality numbers on the
4bpw tree across two Sparks, not on this overlay.

Weights live in the shared Hugging Face cache (`~/.cache/huggingface/hub`), so two models
that use the same checkpoint — the Flash Next recipe and the vLLM FP4 card — take the disk
space once, and **Delete** keeps a checkpoint while another installed model still uses it.

### Strix Halo (AMD Ryzen AI Max+ 395, 128 GB)

llama.cpp's `llama-server` with the Vulkan backend, run as a systemd unit
(`swapper-llama-<model>`), with the models' own MTP heads (or, for Ripple, a DFlash2 drafter) for
speculative decoding.

| Model | Weights | Context | Speed |
|---|---|---:|---|
| **Qwen3.8 27B** Q4_K_M | [lmstudio-community/Qwen3.8-27B-GGUF](https://huggingface.co/lmstudio-community/Qwen3.8-27B-GGUF) (16.8 GB) | 131,072 | 26.5 ([yandaq/qwen3.8-27b-strix-halo](https://github.com/yandaq/qwen3.8-27b-strix-halo)) |
| Qwen3.8 27B UD-Q8_K_XL | [unsloth/Qwen3.8-27B-GGUF](https://huggingface.co/unsloth/Qwen3.8-27B-GGUF) (31.5 GB) | 131,072 | 15.2 (same source) |
| Qwen3.8 Flash Next UD-Q3_K_XL + MTP head | [unsloth/Qwen3.8-Flash-Next-GGUF](https://huggingface.co/unsloth/Qwen3.8-Flash-Next-GGUF) (~93 GB) | 131,072 | not published — estimated 30–50; measured on your box after the first load |
| Qwen4 35B-A3B UD-Q5_K_M (built-in MTP head) — takes images; **Options…** picks UD-Q4_K_XL to UD-Q8_K_XL | [unsloth/Qwen4-35B-A3B-GGUF](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF) (37–63 GB with the vision projector; UD-Q5_K_M ~43 GB) | 131,072 to 1,048,576 | not published — estimated 40–60 for UD-Q5_K_M; measured on your box after the first load |
| Ripple 65B Preview AD-Q4_K_M — text only; **Options…** picks AD-Q5_K_M or AD-Q6_K and DFlash2 drafts · *experimental* | [AtomicChat/Ripple-65B-Preview-GGUF](https://huggingface.co/AtomicChat/Ripple-65B-Preview-GGUF) (40–58 GB) + [Beinsezii's DFlash2 drafter](https://huggingface.co/Beinsezii/Ripple-65B-Preview-DFlash2-GGUF) (4.3 GB) | 32,768 to 262,144 (131,072 by default) | ≈5.3 for AD-Q4_K_M, an estimate from others' Strix Halo runs on other builds (HIP, and plain Q4_K_M on Vulkan); prompts at ≈140 tok/s; measured on your box after the first load |

Flash Next needs the GPU to map ~96 GiB: run **Provisioning ▸ GPU memory limit** once
and reboot. llama.cpp comes from [unslothai/llama.cpp](https://github.com/unslothai/llama.cpp)
releases because mainline llama.cpp has no MTP drafting for these models yet; every
build is checked against the SHA-256 the release publishes. Qwen4 35B-A3B needs Unsloth's
b12966 build (4 December 2026, which merges Qwen4 support ahead of mainline's b12969) or
newer: its card refuses to start on an older one and says to update llama.cpp on the
Provisioning tab.

The Strix Halo's **Ripple 65B Preview** card (Linux and the Windows edition) needs that b12966
build or newer too. Everything is read into GPU memory: 52 GiB with AD-Q4_K_M at 128K, drafter
included. It decodes at about 5 tok/s (others measured 5.3 with this AD-Q4_K_M on HIP and 5.58 with
a plain Q4_K_M on upstream Vulkan; nothing on Unsloth's build or on Windows) and reads prompts at
about 140 tok/s, so a full 128K prompt takes about 16 minutes before the first word; agent tools that
send their whole history every turn feel that most. Its DFlash2 drafts propose up to 8 tokens a step
(9.6 tok/s in one greedy run on HIP, with an older drafter). Not yet run on a Strix Halo with Spark
Swapper.

### Changing the API key

Set `"api_key"` in `/etc/spark-swapper/models.json` (letters, digits, `.`, `_`, `-`), then
`sudo systemctl restart spark-swapper`, run *Provisioning ▸ HTTPS front* again, and switch
models once (the SGLang container is recreated with the new key automatically). Connected
apps need the new key — Vision users paste a new connection code.

Other switches in that file: `"allow_open_front": true` lets key-less models start behind a
front that doesn't check the key (not recommended); `"llamacpp_sandbox": false` runs
llama-server as root if its sandbox can't reach the GPU on your system.

### Adding or changing models

Models live in `swapper/catalog.json`, which ships with every release — so an update
brings new models to boxes installed long ago. To change one on a single box, add an
entry with the same key under `"models"` in `/etc/spark-swapper/models.json`: its
fields are merged over the catalog's (yours win). `"hidden_models"` hides catalog
models; `"platform"` forces `nvidia-gb10` or `amd-strix-halo` instead of detecting it.

A catalog entry's `kind` says how it runs: `recipe-script` (a recipe's `start.sh` /
`stop.sh`), `docker` (a container Spark Swapper creates from the entry's `docker_run`
arguments: vLLM, SGLang, TabbyAPI, llama.cpp's CUDA server), `llamacpp` (Strix Halo) or the
legacy `flash-vllm` / `sglang-docker`. Install steps include `git`, `run`, `docker_pull`,
`docker_build` (an image built from a Dockerfile held in the catalog's `builds`),
`hf_snapshot` (a whole repo into the Hugging Face cache, resumable and checksummed; with
`"include"` patterns, only the files that match, such as one quantization of a GGUF repo),
`hf_files` (GGUF files), `mkdirs`. A `llamacpp` entry can name a vision projector
(`mmproj_file`) and the oldest llama.cpp build it runs on (`llamacpp_min_build`); its `args`
go to `llama-server` as written, except the load flags llama.cpp replaced in b10875
(`--no-mmap`, `--mmap`, `--mlock`, `--direct-io`), which are passed as the `--load-mode` they
stood for. An entry's
`footprint` lists what it leaves on the disk beyond what its steps make, so **Storage** can
measure it and **Delete** can remove it. Install `"ready"` checks can name `file`, `hf_snapshot`,
`docker_image_or_container`, `git_head` or `recipe_image`. For `recipe_image`, `label_cmd`
prints the recipe's content hash and `label` checks the matching Docker label; `tag_prefix`
handles tags such as `dsv41-mul1-tp1-<hash>`. A card with `host_preflight: "dsv41"` also
requires the shared DeepSeek host probe before a switch and runs its root-only memory setup
after the previous model stops.

A `docker` entry's `docker_run` can hold `{{ARGS:name}}` places, each with its default
arguments in `"arg_slots"`; a window (`"args"`), a switch (`"on_args"`/`"off_args"`) or a
build (its `"arg_slots"`) puts its own arguments there instead, so one container card can
offer windows, drafts and quantizations. Builds the page chooses between are the card itself,
named by `"own_build"`, and its `"variants"` marked `"choosable": true`, each with its own
`install`. An `hf_snapshot` step's `"carry_from"` lists commits a moved pin had before, whose
files are the same: what was downloaded at one of them is linked into the new commit instead
of being downloaded again.

A card's `"memory"` (`weights_gib`, `kv_bytes_per_token`, `state_mib`, `mmproj_gib`, `draft_gib`,
`streams`) and `"speed_model"` (`read_gb_per_token`, `efficiency`, and the `drafts` speed-up) feed
the [memory and speed](#memory-and-speed) views; a build, a window or a switch that is on lays its
own over the card's, key by key. They're estimates, and their `"source"` says where each came from.

### Adding models from Hugging Face

Models ▸ **＋ Add from Hugging Face** (admin) takes a link or `owner/name`. It asks
Hugging Face what the repo is and decides how to run it from its format:

| The repo is | On a | Runs with |
|---|---|---|
| safetensors weights (`config.json` + `*.safetensors`) | DGX Spark | vLLM, from the community Spark image (`eugr/spark-vllm-b12x`, pinned) |
| EXL3 (tags `exl3`, `quantization_config.quant_method: exl3`) | DGX Spark | ExLlamaV3 behind TabbyAPI, in an image built on the box |
| GGUF | Strix Halo | llama.cpp (Vulkan), like the built-in GGUF models |

It shows the size, the model's own context limit, the license, whether the box has the memory
and disk for it, and warnings (gated, brand-new architecture); you choose the card's name, the
context window (default 64K or the model's limit if smaller), the GGUF file where there are
several, and — for vLLM — extra `vllm serve` arguments (split like a shell would, never run
through one) and *trust remote code*. The model is pinned to the commit you looked at. A repo
that one of the catalog's models already covers (both Hugging Face links in the table above) is
recognised and offered as that card instead. Other formats are refused with the reason.
Models added this way are marked *experimental* and kept in `/var/lib/spark-swapper/custom_models.json`;
Delete removes them completely.

Gated models need you to accept their terms on huggingface.co and a token with read access,
saved on **Settings ▸ Hugging Face** (or `"hf_token"` in the site config, `HF_TOKEN`, or the box
user's own `hf auth login`). The token is sent to huggingface.co only — never along to the CDN
Hugging Face redirects file downloads to.

### Disk space and deleting models

**Storage** measures in the background (and on **Measure again**): the disks the models, the
Hugging Face cache and docker use, and for each model its recipe checkout, weights, engine
image(s) and caches. A thing two models use is shown under both and only deleted with the last
installed model that uses it; the **Free up N GB** on a model is what deleting it really gives
back. **Delete** refuses the model that is serving, and removes only things inside the box
user's home, the Hugging Face cache and the Swapper's download folder — never the cache
folders themselves, never anything a link points at. **Other things on the disk** lists
checkpoints and images that no model accounts for (such as the INT4 Flash Next checkpoint
older recipes left) so they can be cleaned up too. What the Voice, Images and Video tabs
downloaded counts as theirs, not as something left over.

### Model options

**Options…** on a card changes what that model starts with, for the cards whose catalog entry
offers any (builds, `contexts` and `switches`). A model that isn't serving keeps the choice for the next
time it's switched to; the one that is serving restarts with it, as a job with steps and a log,
and comes back as it was if it won't start. Choices are kept per model in the state dir
(`builds`, `contexts` and `switches` in `state.json`), so they survive restarts and updates; the site
config isn't touched. The card's chips and the *Now serving* line say what's set.

**Qwen4 35B-A3B** (llama.cpp):

- **Quantization: UD-Q4_K_XL, UD-Q5_K_M, UD-Q6_K or UD-Q8_K_XL.** On a card with nothing
  installed yet, choose one and press **Install** on the card. Once one is installed, another
  is installed first (**Install it** beside it in Options…) while the model keeps serving, and
  then chosen; the others stay on the disk. **Delete…** removes them all.
- **Context window: 128K, 256K, 512K or 1M.** Four chats share one KV cache (`--kv-unified`),
  and any one of them can use all of it. 1M (~22 GiB of cache) leaves no room for Qwen-Image.
- **MTP drafts**: on, Qwen4's own head drafts two tokens a step (`--spec-type draft-mtp`); off
  decodes plainly.

The Strix Halo's **Qwen4 35B-A3B** card (Linux and the Windows edition) offers the same
quantizations, windows and MTP switch. One chat at a time; a larger window needs more GPU
memory (256K +3 GiB, 512K +8, 1M +19 over the 34–49 GiB the quantization needs at 128K).

**Qwen4 35B-A3B NVFP4** (vLLM):

- **Context window: 128K, 256K or 512K**, eight chats at once. vLLM takes 62% of the memory
  whatever the window, so pictures don't fit beside it. The native 1M wasn't started on a
  Spark, so it isn't offered.
- **MTP drafts**: on, Qwen4's own head drafts one token a step (`--speculative-config`, method
  `mtp`); off decodes plainly.

**Qwen4 35B-A3B NVFP4** (SGLang):

- **Context window: 128K, 256K or 512K**, eight chats at once. SGLang takes 65% of the memory
  whatever the window, so pictures don't fit beside it.
- **DFlash2 drafts**: on, RadixArk's block drafter (8 tokens a block, a BF16 KV cache); off,
  Qwen4's built-in MTP head drafts instead (`NEXTN`, 3 steps), with the model's own FP4 KV cache.

**Ripple 65B Preview** (llama.cpp, on the Spark and the Strix Halo):

- **Quantization:** AD-Q4_K_M (40 GB, the default and the fastest), AD-Q6_K (58 GB) or Q8_0 (69 GB)
  on the Spark; AD-Q4_K_M, AD-Q5_K_M (48 GB) or AD-Q6_K on the Strix Halo. Each downloads on its own,
  with the drafter, and is installed the way Qwen4's quantizations are.
- **Context window: 32K, 128K or 256K**, one chat at a time. At 128K a start needs 58, 74 or 84 GiB
  free on the Spark, and 52, 59 or 68 GiB of GPU memory on the Strix Halo, for the three
  quantizations; 32K takes 6 GiB off and 256K adds 9. These count the drafter, on or off.
- **DFlash2 drafts** (*experimental*, off by default): Beinsezii's DFlash2 drafter (Q8_0) proposes up
  to 16 tokens a step on the Spark and 8 on the Strix Halo (`--spec-type draft-dflash2`), and Ripple
  checks them, so the answers don't change. Off decodes plainly. On the Strix Halo, a llama.cpp whose
  `--help` doesn't list `draft-dflash2` runs the model without them, and the log says so.

**Qwen3.8 Flash Next (TensorFold)**:

- **Context window: 256K, 128K, 512K or 1M.** 256K, five chats at once, is the recipe's default and
  the longest window TensorFold v1.2.7 serves. 128K serves two chats and raises the engine's memory
  reserve (`TENSORFOLD_MEMORY_RESERVE_GIB` 28 instead of 9) so ~28 GiB stay free: room for
  Qwen-Image beside it. The prompt cache is smaller then, and while a picture is being drawn the
  n-gram table has less page cache, so decode can slow.
- **512K and 1M: the long-context build.** v1.2.7 refuses a scaled rope, so the longer windows run
  the recipe's earlier build: TensorFold `db281878` with azampatti's INT4-AutoRound checkpoint
  (branch `zig-int4-ar`, pinned to `5b2422f`), which applies Qwen's YaRN ×4 past 262,144 tokens
  (`TF_FLASHNEXT_YARN=4`). It is a separate checkout (`~/Qwen3.8-Flash-Next-TensorFold-LongContext`)
  with its own container (`qwen38-flash-next-tf-long`), state folder and ~122 GiB checkpoint
  (~160 GB of disk, 1–2 hours): **Install it** next to those windows in Options… installs it while
  the serving model keeps serving. Apps keep the same model ID, `Qwen3.8-Flash-Next`. Its memory
  pool (~30 GiB) holds one full 1M window (17.5 GiB of fp8 cache) or three 512K ones, so 1M serves
  up to two chats and 512K three. It reads images and video but has no abliterated or PDF input
  (turn those off first). Its recipe measured 64.4 tok/s alone and 200.9 across eight at a 262K
  window and publishes no run past 262K; the INT4 checkpoint scores about 10 % lower in general on
  its authors' harness than NVIDIA's FP4.
- **Abliterated** (`ABLIT=1`): drowzeys's Keys house-qsa overlay, the 12 attention layers' output
  projections with the refusal direction projected out. *The model has had its safety refusals
  removed.* The overlay is gated: accept its Responsible Use Agreement at
  [huggingface.co/drowzeys/keys-Qwen3.8-Flash-Next-NVFP4-FP4-QAD-house-qsa-L3-47](https://huggingface.co/drowzeys/keys-Qwen3.8-Flash-Next-NVFP4-FP4-QAD-house-qsa-L3-47)
  while signed in, and save a read token on **Settings ▸ Hugging Face**. The first start downloads
  its ~190 MB sidecar (the checkpoint isn't downloaded again). Only an admin signed in to the page
  can turn it on; app connections can't. The token goes to the recipe only while this switch is on.
  The recipe has booted it, but its accuracy and refusal checks haven't been run on it yet.
- **Video input** (`VIDEO=1`, experimental) and **PDF input** (`PDF=1`): video parts and PDF
  document parts, through the image path (they share its 50-image budget). The recipe builds both
  but hasn't run a live video request yet.
- **Thinking by default** (`THINKING`): on, as the recipe ships it; off answers without reasoning
  unless a request asks for it (`chat_template_kwargs`).

**Measure speed** on the serving card times one reply again (thinking off) without restarting it.
A switch or restart that is running has a **Cancel** button: it stops at the next safe point
(while it waits for memory or for the model to answer) and brings back what was serving, the
way a failed switch does.

Abliterated, video and PDF need the v1.2.7 recipe. A box that installed Flash Next earlier
offers **Update recipe…** in the card's Details: it pulls the recipe and runs its `prepare.sh`,
which builds the new engine image (about an hour; no image is published for v1.2.7 yet) without
downloading the weights again. The model keeps serving meanwhile and uses the new version on its
next start.

### Memory and speed

Every chat card in the catalog carries what it holds in memory and how many bytes it reads for each
token it writes, so the page can show where the memory goes and how fast this box can go:

- **On each card**, a strip shows what the model needs against the box's memory, part by part
  (weights, KV cache at the chosen window, per-chat state, vision projector, drafter, and the engine
  with its headroom), and the free space after it; Details has the numbers in GiB. **Options…** shows
  what each window or build adds.
- **In Details**, the speed the box's memory bandwidth allows: the fastest this model can decode, how
  that falls as a chat fills the window, what drafts add when they're on, and what Spark Swapper
  measured.
- **The footer's memory meter** stacks what holds the memory now: the chat model, the voice, pictures,
  the Images and Video servers, everything else, and what's free.

| | Peak bandwidth | A decode reaches about | Memory |
|---|---:|---:|---|
| DGX Spark (GB10) | 273 GB/s | 220 GB/s | LPDDR5x, 256-bit, 8533 MT/s |
| Strix Halo | 256 GB/s | 210 GB/s; 195 on Windows | LPDDR5X, 256-bit, 8000 MT/s |

Writing a token means reading the weights it uses (all of them for a dense model; the shared part and
the chosen experts for a mixture of experts) and the KV cache so far. So the ceiling is the peak
bandwidth, times the share of it a decode of that kind of model reaches (0.8 for a dense model, often
less for a mixture of experts), divided by those bytes. Ripple 65B at 4-bit reads 38.5 GB of weights a
token, plus 0.4 GB of per-chat state: 273 GB/s × 0.8 ÷ 38.9 GB ≈ 5.6 tok/s on a Spark, and 4.6 once
128K tokens are in the chat. With drafts on, the page also shows the speed-up the card's runs measured.

- These are **estimates** from file sizes, model configs and the bandwidth, and the page labels them
  so; the speed Spark Swapper measures is the one to trust. Measurements are kept per build, so one
  taken with UD-Q8_K_XL isn't shown for UD-Q4_K_XL.
- What a card needs is the start gate Spark Swapper checks: free memory on the Spark and for containers,
  GPU memory for llama.cpp on a Strix Halo. "Engine and headroom" is what's left of the gate after the
  known parts.
- Windows decodes about 7–9% slower than Linux on the same box, hence 195 GB/s on the Windows edition.
  On a PC that isn't a Strix Halo these are still a Strix Halo's figures, and the page says so. If you
  know your box's peak, set `"bandwidth_gbs"` in the site config; the rest scales with it.
- On Windows the footer meter is rough: memory set aside for the GPU (Variable Graphics Memory) counts
  as available, so a model that sits in it doesn't show as used.
- Apps get the same numbers: each model in `/api/status` has `memory` (`need_gib`, `gate`, `parts`)
  and `speed` (`ceiling_tok_s`, `curve`, `drafts`, `measured_tok_s`), and the status has `bandwidth`
  and `memory_use`.

### Pictures and the context window

**Options & pictures** on the Models tab shows the serving model's window and settings, and the
pictures switch. With a Qwen3.8 Flash Next (vLLM) model serving:

- **Context window: 256K or 512K.** 256K is the model's native window; its KV pool is smaller
  (`HOST_RESERVE_GIB` 37 instead of the recipe's 26), which leaves ~11 GiB more free — room for
  Qwen-Image next to it. 512K stretches the model with YaRN and takes that room back. Changing it
  restarts the model (about 11 minutes) as a job with steps and a log; if it won't start with the new
  window, it comes back with the old one. The choice is kept per model in the state dir, so it
  survives restarts and updates, and applies to a model that isn't serving the next time it's
  switched to.
- **Pictures on/off** for Qwen-Image: ComfyUI as the box user's `qwen-image.service`, which
  `~/.local/bin/qwen-image` starts when a picture is asked for (and refuses to start with less than
  22 GiB free, so it can't push the model under its watchdog's floor). Off stops ComfyUI at once;
  on is refused at a window without room for it (512K on the vLLM card, 256K on the TensorFold
  one), and switching to such a window turns pictures off first. The checks under it say
  what's in the way, and **Activity** shows what changed and the service's own log.

`deploy/pictures/` has that setup: the `qwen-image` command (`--status` says whether a picture can be
made now, as JSON), its units, and the ComfyUI node that loads a GGUF text encoder for Qwen-Image 2.1.

This is the picture tool Vision Server uses today. The Images tab ([below](#images-and-video-picture-and-video-models))
runs other picture models, and video models, as servers of their own; it doesn't change this switch.

### Images and Video: picture and video models

The **Images** and **Video** tabs install picture and video models and run them as servers of their
own, beside the chat model or instead of it. Each tab runs one model at a time, on 127.0.0.1 only:
pictures at `http://127.0.0.1:8898/v1`, videos at `http://127.0.0.1:8899/v1`. They're never on the
chat model's port, never behind the HTTPS front and never in the model list, and they check the chat
model's API key.

| | DGX Spark | Strix Halo (Linux and the Windows edition) |
|---|---|---|
| Engine | [vLLM-Omni](https://github.com/vllm-project/vllm-omni) v0.34.0: the `vllm/vllm-omni:v0.34.0` image (14.5 GB, shared by every card), pulled with the first card | [stable-diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp)'s `sd-server`, release `master-1204-682da3a`, Vulkan: **Provisioning ▸ stable-diffusion.cpp** installs it, checked against its SHA-256 |
| Runs as | a container, `swapper-media-images` or `swapper-media-videos`, published on 127.0.0.1 only, `--restart no` | a sandboxed systemd unit of that name on Linux, as llama.cpp runs; a background process on Windows |
| Weights | a snapshot at a pinned commit, in the Hugging Face cache | GGUF and safetensors files at pinned commits, in the download folder like a llama.cpp card's; all of them in GPU memory |
| Pictures | Z-Image Turbo, Qwen-Image 2.1 Turbo, FLUX.2 [klein] 4B, Qwen-Image-2512 | Z-Image Turbo, Qwen-Image 2.1 Turbo, FLUX.2 [klein] 4B, FLUX.3 Image Klein |
| Video | Wan 2.2 TI2V-5B, LTX-2.5 (distilled, with sound), MiniMax H3 (the full model in FP8: about 110 GiB, so instead of the chat model only, and about 36 minutes a clip in vLLM-Omni's own Spark recipe) | Wan 2.2 TI2V-5B, LTX-2.5 (dev, with sound), MiniMax H3 (4-bit), HyperFlow H3 Flash 14B (H3 in 6 steps), HunyuanVideo 1.5 |

On Linux, stable-diffusion.cpp's build is made on Ubuntu 26.04 and needs a C library (glibc) at
least that new; on an older system the install stops and says so.

**Beside or instead.** Each card says how much memory it needs free to start, what it holds while it
works and, on a Strix Halo, how much GPU memory. **Start** runs it beside the chat model only when that
much is free with 4 GiB to spare, and on a Strix Halo only when the GPU memory left beside the serving
model and the other tab's server covers it. When it doesn't fit, or for a card that only runs instead
(MiniMax H3 on the Spark), **Run instead of the chat model** stops the chat model, the NVIDIA voice and
the other tab's server, waits for the memory and starts it: a job with steps, a log and **Cancel**,
like a switch, and a failed or cancelled start brings the chat model back. Switching back
(**Switch back to …** on the tab, or **Switch to this** on the Models tab) is an ordinary switch,
which stops the picture or video server first.

- A model switch, or a restart with new options, pauses a server that runs beside the chat model
  before the new model loads, and starts it again afterwards, after the voice, if it still fits. A
  picture or video problem never fails or holds up a switch.
- After a reboot, the server that ran beside starts again once the chat model is up, if there's room.
  One that ran instead isn't started again, and the chat model comes back.

**Licenses.** Each card shows its license. Where one asks to be accepted, **Install** shows it first,
the install goes ahead only once an admin accepts it, and Spark Swapper keeps who accepted it and when.
That's a record, not a check: whether a license lets you use the model where you are is for you to
judge.

| Cards | License | In short |
|---|---|---|
| Z-Image Turbo, FLUX.2 [klein] 4B, Qwen-Image-2512, Wan 2.2 TI2V-5B | Apache-2.0 | free to use, commercially too |
| Qwen-Image 2.1 Turbo | Qwen Research License | research and evaluation only, no commercial use |
| FLUX.3 Image Klein | FLUX Kommunity License | free for non-commercial use, and commercially under US$5M annual revenue; accepted at install |
| LTX-2.5 | LTX-2 Community License | free under US$10M annual revenue; its files are **gated** on Hugging Face |
| MiniMax H3, HyperFlow H3 Flash 14B | MiniMax H3 Community License | not licensed in the USA, the EU, the UK or South Korea without a separate license from MiniMax; accepted at install |
| HunyuanVideo 1.5 | Tencent Hunyuan Community License | not licensed in the EU, the UK or South Korea; accepted at install |

*Gated* means Hugging Face hands out the files only after you accept the terms on huggingface.co while
signed in: do that, and save a read token on **Settings ▸ Hugging Face**. Without a token the install
stops and says so.

**Try it.** The running model's card has a **Try it** panel. For pictures: a prompt, the size, steps
and seed, and the picture comes back with the time it took and a download link. For video: a prompt and
the length, then the job's progress and a player. App connections can do the same:

- `GET /api/media`: both tabs' cards, what runs, and the memory.
- `POST /api/media/start {"section": "images" | "videos", "key": …}` and
  `POST /api/media/stop {"section": …}`.
- `POST /api/media/instead {"section": …, "key": …}`: a job, like a switch. To switch back,
  `POST /api/swap`.
- `POST /api/media/generate {"section": "images", "prompt": …}` (and `size`, `steps`, `seed`,
  `negative_prompt`) answers with the picture as a `data:image/png;base64,…` URL. It can take up to
  15 minutes.
- `POST /api/media/generate {"section": "videos", "prompt": …}` (and `seconds`, `size`, and `image`
  for a first frame) answers 202 with a job `id`. `GET /api/media/jobs/<id>` says how it's going, and
  `GET /api/media/jobs/<id>/content` is the video. The last 20 are kept.
- Installing and removing are for admins signed in to the page; app tokens are refused:
  `POST /api/media/install {"section": …, "key": …, "accept_license": true}` and
  `POST /api/media/remove {"section": …, "key": …}`.

**For Vision Server.** `/api/status` has a `media` block, shaped like `voice`:

```json
"media": {
  "image": {"key": "z-image-turbo", "title": "Z-Image Turbo", "kind": "openai-images",
            "url": "http://127.0.0.1:8898/v1", "model": "z-image-turbo", "ready": true, "state": "running",
            "detail": "…", "api_key": true, "defaults": {"size": "1024x1024", "steps": 9, "cfg_scale": 0.0},
            "sizes": ["1024x1024", "512x1024"], "tasks": ["text-to-image"], "instead": false},
  "video": null
}
```

`kind` is `openai-images` (`POST /v1/images/generations`), `vllm-omni-videos` (`POST /v1/videos`, then
`GET /v1/videos/{id}` and its `/content`) or `sdcpp-videos` (sd-server's `POST /sdcpp/v1/vid_gen` and
`GET /sdcpp/v1/jobs/{id}`). `api_key: true` means the chat model's key goes in `Authorization: Bearer`.
sd-server lists its model as `sd-cpp-local`, whatever `model` says. Vision Server doesn't read this
block yet: its picture tool still runs Qwen-Image through the Pictures switch above, and it has no video
tool.

**Not tested yet.** None of these models has run on a DGX Spark or a Strix Halo with Spark Swapper,
and every card says so (`"tested": false`). Their files and flags follow the engines' own guides and
recipes; a card marked *experimental* goes beyond them (the engine has no recipe for that model on that
kind of GPU, or the file isn't the one its guide links) or has failed on such hardware before. Most
memory figures are estimates, the timings are other people's runs or estimates (the Strix Halo's video
cards have none yet), and each card's notes say which. **Storage** counts these downloads as the tabs',
and removing a model keeps an image or file another one still uses.

The catalog's `"images"` and `"videos"` sections hold the cards: `kind` `docker` (with `image` and
`docker_run`, whose `{{PORT}}`, `{{SERVED_ID}}` and `{{API_KEY}}` are filled in at start) or `sdcpp`
(with `files` and `args`, where `{{FILE:n}}` is the local path of `files[n]`), `mode` (`beside`,
`instead` or `either`), `need_gib`, `peak_gib`, `gpu_gib`, `license` (`commercial`, `gated`, `ack`,
`notice`), `perf`, `defaults`, `sizes`, `tested` and `experimental`.

### Music: songs from a style and lyrics

The Music tab (DGX Spark only) runs one music model at a time as its own server on 127.0.0.1:8897, like the Images and
Video tabs: beside the chat model when there's room, or instead of it.

| Model | Engine | Vocals | Longest | Runs | License |
|---|---|---|---:|---|---|
| **ACE-Step 1.5** (turbo, 1.7B lyrics LM) | its own API server, built on the box (CUDA 13, aarch64) | yes, 50+ languages | 10 min | beside (needs 24 GiB) | MIT |
| **MiniMax Music 3** *experimental* | vLLM-Omni v0.34.0, `/v1/audio/speech` | yes | 5 min | instead | MiniMax-Music3 Community (attribution) |
| **YuE2 3B** *experimental* | vLLM-Omni v0.34.0, `/v1/audio/speech` | yes, zh/en | 6 min | instead | CC BY-NC 4.0 |
| **ACE-Step 1.5 XL base** | the same server and image, the 4B base DiT, 50 guided steps | yes | 10 min | beside (needs 32 GiB) | MIT |
| **Stable Audio Open 1.0** *experimental* | vLLM-Omni v0.34.0, `/v1/audio/generate` | no | 47 s | beside | Stability AI Community (gated) |
| **Stable Audio 3 medium** *experimental* | vLLM-Omni v0.34.0, `/v1/audio/generate` (from a prepared folder) | no | 6 min 20 s | beside | Stability AI Community + Gemma terms (gated) |

Give it a style ("warm indie pop, female vocals, 110 BPM") and, for a model that sings, lyrics with `[Verse]` and
`[Chorus]` tags. A song is a job: the tab follows it, plays it in the page and keeps the newest 20 on the box
(`GET /api/media/jobs/<id>/content`). Vision Server reads the running one from `/api/status` → `media.music`, with
the API it speaks (`acestep`, `vllm-omni-speech` or `vllm-omni-generate`).

### 3D: objects from words or pictures

The 3D tab (DGX Spark only) runs one of Sandflow's **Dust** models (9B, 4B or 2B; CC BY-NC 4.0, non-commercial) on
vLLM at 127.0.0.1:8896. Describe an object, or give one to four pictures of it (they're scaled to Dust's 512×512 on
white), and Dust writes a Sand3D program — Python that builds the object part by part. The Swapper runs that
program in a sealed executor container (no network, no capabilities, 8 GB) and keeps the GLB: hard-surface objects,
plants, rocks, CAD parts, with per-part colours and materials (no image textures). The page turns it on a canvas and
offers the GLB and the program. A program that fails is retried at temperature 0.2, then 0.6.

The executor needs Blender's `bpy`, which has no Linux Arm build, so it is an x86-64 image run through QEMU: install
**x86-64 emulation** on the Provisioning tab (Ubuntu's `qemu-user-static`; a 3D install asks for it).

### Unloading one model to load another

Pictures, video, music and 3D each run one model at a time, beside the chat model while there's room. When the one
you start doesn't fit, the tab says which of the other tabs' models would make room by unloading — **Unload … and
start** does that in one click. The Memory tab's **Loaded now** lists everything loaded beside the chat model with
an **Unload** button each; the chat model itself is switched on the Models tab.

### The Memory tab

Everything on a DGX Spark shares one pool of memory, so the Memory tab shows all of it, sampled every 2 seconds with
the last hour kept (`GET /api/memory?since=<time>`):

- **By kind**: the whole of MemTotal split into GPU and driver allocations (memory no process's pages account for:
  on a Spark, what CUDA allocated — the models' weights and KV caches), programs' own memory, shared memory, the
  kernel, the page cache (given back on demand; memory-mapped weights live here), free pages parked on the per-CPU
  lists after a large free, and free memory.
- **By who holds it**: the memory bar's tenants (the chat model, voice, pictures, video, music, everything else).
- **Over time**: those as a chart over 5, 15 or 60 minutes, by kind or by container, with the memory in use as a
  line and every switch, container start and stop, and jump of 6 GiB or more marked.
- **What changed** over that window, the largest change first, and the events.
- **Containers** (their cgroup's own pages, page cache and — where the GPU says — GPU memory) and the **largest
  processes**.

The start gates count available memory as GB10 engines do: MemAvailable plus the parked pages.

### Crash logs and diagnostics

A DGX Spark that runs out of unified memory, overheats or hits a firmware fault can go down hard, and leaves almost
nothing behind: the journal reaches the disk only every 5 minutes by default, and sysstat samples every 10. Spark
Swapper keeps the evidence itself (`swapper/crashlog.py`, `swapper/lowmem.py`):

- **The memory ring.** Every Memory-tab sample (every 2 s) also goes to `state_dir/memring/mem-<UTC hour>.jsonl`,
  with memory pressure (PSI some and full), the kernel's OOM-kill and reclaim-stall counters, the hottest thermal
  zone, both fans' RPM and, every 30 s, the GPU's temperature, power, power limit and clocks. It's written to the
  disk (fsync) every 10 s, and on every sample while under 12 GiB is available, memory pressure is above 5 % or the
  chip is at 90 °C or more: those are the minutes before a crash. 48 hours are kept. The Memory tab's **Before the
  last boot** shows the last hour of the boot before this one from it.
- **The boot record.** `state_dir/boots.json` notes each boot, what served and the last sample's time; a boot ends
  cleanly only when systemd shuts the host down (a restart of the Swapper doesn't count). At start the Swapper judges
  the boot before from that record, the ring and that boot's journal (`journalctl -b <its id>`), and keeps the verdict
  in `state_dir/crashes/<boot id>.json`. NVRM's "Out of memory [NV_ERR_NO_MEMORY]" lines are reported as GPU-driver
  messages, not as an OOM kill.
- **No autostart after a crash.** When the last boot ended without a shutdown while a model was serving, that model
  isn't started again by itself (`"boot_autostart_after_crash": false` in the site config, the default): the Models
  and Memory tabs show a banner ("The box went down at 20:20 while GLM-5.3-Flash was serving — 5.8 GiB available,
  hottest 71 °C at the last sample") with **Export crash log**, **Start it anyway** and **Dismiss**.
- **The crashed run's log.** Before a recipe card starts again while its container sits exited, its `docker logs
  --timestamps` (the last 100,000 lines) and its redacted `docker inspect` are copied to
  `state_dir/crashes/<boot id>/`, so the recipe's own cleanup can't erase them.
- **A last-resort low-memory guard.** A thread reads `/proc/meminfo`, `/proc/zoneinfo` and
  `/proc/pressure/memory` every 0.5 s (no command per look). When a model serves and available memory (MemAvailable
  plus the parked pages) stays under 1.5 GiB for two looks, or memory pressure ("full" avg10) stays at 40 % or more
  for 3 s, it kills the serving container at once (`cgroup.kill`; `docker kill -s KILL` where there's none), stops
  Docker from reviving it, writes `state_dir/crashes/guard-<time>.json` and an activity line, and the model isn't
  started again by itself. Its floor is under the recipes' own guards (GLM-5.3-Flash's fork kills its engine under
  2 GiB, or 3.5 GiB for 2 s), which act first. Site config: `"low_memory_guard": {"enabled": true, "gib": 1.5, "psi_full": 40}`.
- **Settings ▸ Diagnostics** (admins on the page): what looks wrong now — a GPU stuck at its fail-safe clock (both
  fans at 0 RPM, the clock capped under 1000 MHz, or, on a box whose firmware exposes no fans, the GPU busy but under
  900 MHz for about a minute and a half: the GB10 firmware fault that only unplugging the power for 1–5
  minutes clears; let the box idle a minute or two after heavy GPU work before rebooting, and use chrony without
  `rtcsync`), a journal that isn't kept or syncs slowly, thin memory headroom, heat, an unclean end of the last boot
  — with what to do about each. **Keep the last minutes before a crash** writes
  `/etc/systemd/journald.conf.d/50-spark-swapper.conf` (`Storage=persistent`, `SyncIntervalSec=15s`), makes
  `/var/log/journal` and restarts systemd-journald. A latched GPU also shows as a banner on the Models tab.
- **Export crash log** (1, 6 or 24 hours) downloads `spark-swapper-crashlog-<host>-<UTC time>.tar.gz`: the ring,
  the boot verdicts, the activity and start logs, the recipes' logs and memguard samples, `docker logs` and
  inspects, the kernel's log of this boot and the one before, and the host's memory, sysctl, thermal and journald
  settings. Every file goes through redaction (the API key, the Hugging Face and NGC tokens, every secret-named
  setting and card env, and patterns for tokens, keys and passwords), and `secret.key`, `users.json`,
  `tokens.json`, TLS keys, `.env` files and `local.sh` never enter it. The newest three are kept in
  `state_dir/exports` (mode 0600).

Routes (admin, signed in to the page; app tokens are refused): `GET /api/diagnostics`,
`GET /api/diagnostics/export?hours=6` (or `?name=` for a kept one), `POST /api/diagnostics/ack`
(`{"what": "crash"|"guard"}`), `POST /api/diagnostics/journal`. `GET /api/memory?boot=prev` (anyone signed in)
returns the previous boot's last hour of ring points, and `/api/status` carries `last_crash`, `guard_stop` and
`critical`.

**Provisioning ▸ Crash safety** (optional, on a Spark) makes a box that runs out of memory recover and leave
evidence instead of freezing: `/etc/sysctl.d/60-spark-swapper-crash.conf` has the kernel reclaim earlier
(`vm.min_free_kbytes` 512 MiB or more, `vm.watermark_scale_factor` 20 — about 1 GiB less for model KV pools) and
panic when a task has hung for 5 minutes, rebooting 3 minutes later so the chip cools first (`kernel.hung_task_panic`,
`kernel.panic=180`); the journal is kept and synced every 15 s; and chrony without `rtcsync` replaces
systemd-timesyncd (its NTP servers carried over), so the kernel never writes the hardware clock. Undo: delete that
file and the journald drop-in, and run `sysctl --system`.

### Voice: what Vision Server speaks and hears with

Vision Server (Sparkia's assistant, behind the Vision apps and Vision for Android) talks with two speech
models: one turns its replies into speech, one turns what you say into text. Out of the box both run on the
CPU inside Vision Server — **Kokoro v1.0** (53 voices, 9 languages) and **NVIDIA Parakeet TDT 0.6B v2**
(English). The **Voice** tab adds bigger and more multilingual ones and switches between them:

| Role | Model | Where it runs | Memory | Install |
|---|---|---|---|---|
| Speaks | Kokoro v1.0 | inside Vision Server, CPU | small | built in |
| Speaks | **NVIDIA Magpie TTS Multilingual** (DGX Spark) — more natural, 12 languages, voices with emotions | NVIDIA's speech NIM, GPU, `swapper-voice-magpie` on 127.0.0.1:8897 | ~18 GiB while on | ~30 GB, 20–45 min, needs an NGC API key |
| Speaks | **NVIDIA Magpie TTS Zeroshot** (DGX Spark) — a woman's and a man's voice, English only here; NVIDIA approves access on request | the same NIM image, `swapper-voice-magpie-zeroshot` on 127.0.0.1:8896 | ~18 GiB while on | ~30 GB (only its model if Magpie Multilingual is installed), 20–45 min, needs an NGC API key |
| Hears | NVIDIA Parakeet TDT 0.6B v2 (English) | inside Vision Server, CPU | small | built in |
| Hears | **NVIDIA Parakeet TDT 0.6B v3** — 25 European languages, found by itself | inside Vision Server, CPU (sherpa-onnx int8) | small | ~1 GB, a minute |
| Hears | **Parakeet TDT 0.6B Ultra** (Moondream) — the same 25 languages, better than v3 at German, French and Spanish | inside Vision Server, CPU (sherpa-onnx int8) | small | ~1 GB, a minute or two |

- **Magpie** needs a free NGC API key (org.ngc.nvidia.com/setup/api-keys, with *NGC Catalog* access) on the
  Settings tab. The install signs in to nvcr.io with a throwaway docker config, pulls the container, starts it
  (`NIM_TAGS_SELECTOR=name=magpie-tts-multilingual`, the model cache in `~/.cache/nim/magpie-tts-multilingual`)
  and waits until `/v1/health/ready` answers; the first start downloads the model. While it's chosen it holds
  about 18 GiB beside the language model (NVIDIA's figures for the default profile: 5.2 GiB host + 12.6 GiB GPU).
  **A model switch pauses it** while the new model loads, then starts it again if at least ~20 GiB are free;
  otherwise it stays paused (*Start it* on its card tries again) and Vision speaks with Kokoro meanwhile.
  After a reboot the Swapper starts it again once the model is up (docker doesn't revive it by itself, so the
  two never load at once). Choosing Kokoro stops it, so its memory goes back to the model. NVIDIA watermarks every clip it makes (Perth).
- **Magpie TTS Zeroshot** runs from the same container image as Multilingual, with its own container, port
  (8896), profile (`name=magpie-tts-zeroshot,batch_size=8`) and model cache (`~/.cache/nim/magpie-tts-zeroshot`),
  so with one of them installed the other downloads only its model. NVIDIA grants access to the Zeroshot model
  on request: *Apply for access* on its NGC page, with the account behind your NGC API key. Until that's
  approved its first start fails (the container can't download the model) and Vision keeps speaking with
  Kokoro. It holds about 18 GiB (NVIDIA's figures for this profile: 4.0 GB host + 13.1 GB GPU) and pauses
  around model switches as Multilingual does. Its voices are `Magpie-ZeroShot-Multilingual.Female` and `.Male`;
  Vision Server works out a voice's language from names like `Magpie-Multilingual.EN-US.Aria`, so it's English
  only for now. The model can also copy a voice from a short clip, but Vision Server doesn't send one.
- **One NVIDIA voice runs at a time.** Choosing one while the other runs stops the running one first (two
  loading at once could run the box out of memory), counts the memory it gives back, and starts it again if
  the new one won't start. Removing one keeps the container image while the other is installed or running; the
  last one removed takes it.
- **Parakeet v3** and **Parakeet Ultra** are downloaded at a pinned commit: on Linux into the box user's Hugging
  Face cache, on the Windows edition as four plain files in `%LOCALAPPDATA%\Spark Swapper\runtime\models\<owner>\<name>`
  (the cache links its files, and Windows allows links only with Developer Mode on). Vision Server loads the
  chosen one from there, between conversations.
- **Parakeet Ultra** is Moondream's further training of v3 (CC-BY-4.0), in sherpa-onnx's int8 export. On FLEURS
  it has lower word error rates than v3 in German (5.20 % against 6.84 %), French (7.48 % against 8.69 %) and
  Spanish (3.81 % against 4.55 %). For English, v2 is still the better ear: 6.48 %, against 8.51 % for Ultra and
  11.16 % for v3. This export predates sherpa-onnx's int8 fix
  ([k2-fsa/sherpa-onnx#4179](https://github.com/k2-fsa/sherpa-onnx/pull/4179)), worth about 2 points of English
  word error rate in that fix's own test; no fixed int8 package is published yet.
- Neither Zeroshot nor Ultra has run yet: Zeroshot not on a Spark, Ultra not in Vision Server.
- Vision Server follows the choice once it's connected to this Spark Swapper (Vision Server's Models page, with
  a connection code). Whatever isn't ready — not installed, starting, paused — it replaces with its built-in
  model, so a conversation never goes silent. Vision for Android needs nothing: it plays the 24 kHz audio and
  lists the voices the server gives it.

`/api/status` carries the choice for Vision Server:

```json
"voice": {
  "speak": {"key": "magpie", "title": "NVIDIA Magpie TTS Multilingual", "kind": "riva-tts", "ready": true,
            "state": "ready", "detail": "…", "url": "http://127.0.0.1:8897",
            "default_voice": "Magpie-Multilingual.EN-US.Aria"},
  "hear":  {"key": "parakeet-v3", "title": "NVIDIA Parakeet TDT 0.6B v3", "kind": "sherpa-transducer",
            "ready": true, "state": "ready", "detail": "…",
            "folder": "/home/<user>/.cache/huggingface/hub/models--csukuangfj--…/snapshots/<commit>"}
}
```

`kind` is `builtin` (use your own), `riva-tts` (NVIDIA's speech NIM HTTP API at `url`) or `sherpa-transducer`
(the encoder/decoder/joiner/tokens files in `folder`); `state` is `ready`, `starting`, `paused`, `stopped` or
`not_installed`. A `riva-tts` or `sherpa-transducer` model that isn't `ready` means "use your own" too. On the
Windows edition `folder` is the plain folder, such as
`C:\Users\<you>\AppData\Local\Spark Swapper\runtime\models\csukuangfj\sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8`.

The models are the catalog's `"voices"` section: each entry has a `role` (`speak` or `hear`), a `kind`
(`builtin`, `nim` with its `image`, `profile`, `container`, `port`, `cache` and `need_gib`, or `hf-transducer`
with its `repo_id`, pinned `revision` and `include` files: the Hugging Face cache on Linux, plain files in the
download folder on Windows), `platforms`, and the card's `title`, `engine`, `tagline`, `languages`, `notes` and
`install` (`size_gb`, `time`, `requires`). NIMs are Linux-only (DGX Spark), and two that name the same `image`
share it.

---

## sparkctl: the terminal manager

[`sparkctl/`](sparkctl/README.md) is a full-screen terminal app (and a few script commands) for the whole Spark:
swap, install and configure the Swapper's models, manage the Sparkia Compose stack, its releases and firewall,
Docker containers, images and volumes, the systemd services, and follow any log. It ships as a `.deb` for
Ubuntu and Debian (`sudo apt install ./sparkctl_1.0.0_arm64.deb`, then `sparkctl`).

## Install (one click)

On the Spark or Strix Halo box (Ubuntu / DGX OS, Python 3.10+):

```bash
curl -fsSL https://raw.githubusercontent.com/gnubyte/DGX-Spark-Swapper/main/install-swapper.sh | bash
```

That script installs git if missing, clones this repo, and runs the host installer
(`deploy/install.sh`), which:

- copies the app to `/opt/spark-swapper`,
- renders `swapper/models.json` (the site template with `{{USER}}` / `{{PUBLIC_HOST}}`
  / `{{OPENCLAW_BIN}}` placeholders) into `/etc/spark-swapper/models.json` using real
  values (existing config wins),
- generates a 10-year self-signed cert in `/etc/spark-swapper` if none exists,
- installs and starts `spark-swapper.service` (runs as root — docker, systemd and the
  model recipes need it) and opens `8999/tcp` in ufw if active.

Then open **https://\<box-ip\>:8999** and create the admin login (one-time). On the
Provisioning tab, install what's missing (on a Strix Halo: the AMD drivers, llama.cpp
and the GPU memory limit), then install a model on the Models tab.

---

## Windows edition (AMD Strix Halo)

The same app for a **Strix Halo PC that runs Windows 11** (Ryzen AI Max+ 395, 128 GB), packaged as
an MSI. It shows the models this hardware can run — the Strix Halo's llama.cpp cards (Qwen4
35B-A3B with its quantizations, windows and MTP drafts, Ripple 65B Preview, Qwen3.8 27B, Qwen3.8
Flash Next) and GGUFs added from Hugging Face, the Images and Video tabs' stable-diffusion.cpp
models, and the Parakeet v3 and Ultra recognizers on the Voice tab — installs and runs them, and
keeps itself up to date.

**Install**

1. Download `SparkSwapper-<version>-win-x64.msi` from the
   [latest release](https://github.com/gnubyte/DGX-Spark-Swapper/releases/latest) and open it.
   It installs for your Windows account only: no administrator rights, no UAC prompt. The MSI
   isn't code-signed, so SmartScreen may ask first (*More info* ▸ *Run anyway*); its SHA-256 is
   in the release's `SHA256SUMS`.
2. When it finishes, Spark Swapper starts and opens **http://127.0.0.1:8999**. Create the admin
   login.
3. **Provisioning:** it checks the AMD graphics driver's Vulkan (install or update *AMD Software:
   Adrenalin Edition* from amd.com/support if it's missing), installs llama.cpp (Unsloth's Vulkan
   build for Windows, with MTP drafting, checked against its SHA-256) and shows how much memory
   the GPU may use. Raise it in *AMD Software* ▸ *Performance* ▸ *Tuning* ▸ **Variable Graphics
   Memory** and restart Windows. **64 GB** holds every Qwen4 quantization and window but
   UD-Q8_K_XL at 1M; **96 GB** holds all of them and Qwen3.8 Flash Next, and leaves Windows 32 GB.
   Ripple 65B needs 52 GiB with AD-Q4_K_M at 128K and up to 77 GiB with AD-Q6_K at 256K, so give it
   96 GB. For the Images and Video tabs, **stable-diffusion.cpp** installs `sd-server.exe` (the
   release's Vulkan build for Windows, checked against its SHA-256).
4. **Models:** on **Qwen4 35B-A3B**, open **Options…**, pick the quantization, window and MTP
   drafts, press **Install**, then **Switch to this**.

| Qwen4 35B-A3B | Download | GPU memory at 128K | Speed (estimate) |
|---|---:|---:|---|
| UD-Q4_K_XL | 37 GB | 34 GiB | 45–65 tok/s: the fastest, a little less exact |
| **UD-Q5_K_M** (default) | 43 GB | 36 GiB | 40–60 tok/s: close to the full model and quick |
| UD-Q6_K | 52 GB | 38 GiB | 38–54 tok/s |
| UD-Q8_K_XL | 63 GB | 49 GiB | 30–42 tok/s: as close to the original as a GGUF gets |

The speeds are estimates from the memory bandwidth, not measurements: the Windows edition hasn't
run Qwen4 on a Strix Halo yet. Spark Swapper measures the real one after the first load. Start with
UD-Q5_K_M, MTP drafts on and 128K or 256K.

**How it differs from Linux**

- Everything stays on this PC: the page is plain HTTP on 127.0.0.1:8999 (no certificate needed),
  and the model is an OpenAI-compatible API at **http://127.0.0.1:8888/v1** with its own key
  (`sk-local-…`, on the Connect tab, where the snippets are written for PowerShell). No nginx,
  no OpenClaw, no Docker cards (vLLM, SGLang, vLLM-Omni, NVIDIA's speech NIMs). The Voice tab has
  the built-in voices and the Parakeet v3 and Ultra recognizers.
- `llama-server.exe` runs in the background, not as a service. The dashboard's **Stop it** stops
  the model; **Settings ▸ Quit Spark Swapper** closes the page and leaves the model serving.
  Spark Swapper starts at sign-in (turn that off in Task Manager ▸ *Startup apps*); the Start
  menu's *Spark Swapper* starts it and opens the page.
- **Pictures and video:** `sd-server.exe` runs in the background the same way, on 127.0.0.1:8898
  (pictures) and 127.0.0.1:8899 (videos), with the chat model's key. Its models sit in GPU memory
  beside the chat model's, so a card starts beside the chat model only when the GPU memory left
  covers it; otherwise **Run instead of the chat model** stops the chat model first. None of the
  picture or video models has run on Windows yet.
- **Recognizers:** Parakeet v3 and Ultra download as four plain files into
  `runtime\models\<owner>\<name>` under `%LOCALAPPDATA%\Spark Swapper`, not into a Hugging Face
  cache (its links need Developer Mode on Windows), and Vision Server is given that folder.
- **Updates:** the same weekly check. The Windows edition downloads the release's MSI, checks it
  against `SHA256SUMS` (and a signature, as on Linux, once the copy ships `release-signers`)
  and installs it quietly; the page is back in a few seconds and models keep serving.
- **Where things are:** the program in `%LOCALAPPDATA%\Programs\Spark Swapper`; settings,
  logins, llama.cpp and sd-server builds, models and recognizers in `%LOCALAPPDATA%\Spark Swapper`
  (point the user environment variable `SWAPPER_HOME` elsewhere, e.g. a bigger drive, and restart
  Spark Swapper to move it). Logs: `state\logs\spark-swapper.log`,
  `state\logs\swapper-llama-<model>.log` and `state\logs\swapper-media-images.log` (or `-videos`)
  there.
- **Uninstall:** *Settings* ▸ *Apps* ▸ *Installed apps* ▸ *Spark Swapper* ▸ *Uninstall*. It stops
  the models and picture and video servers it started and removes the program; delete
  `%LOCALAPPDATA%\Spark Swapper` to remove the models and settings too. *Installed apps* shows the
  version as 26.12.800 for 2026.12.8 (see [Publishing a release](#updates)).
- It also runs on other Windows PCs with an AMD Radeon GPU (it was tested on a Radeon RX 6800 XT).
  On one that isn't a Strix Halo it's named after its graphics card (*AMD Radeon RX 6800 XT*, or
  *Windows PC* without an AMD one) and still shows the Strix Halo's models, though the big ones won't
  fit, and its bandwidth and speed figures stay a Strix Halo's.

**Building the MSI** (PowerShell, from the repository; needs the .NET SDK 6 or newer):

```powershell
powershell -ExecutionPolicy Bypass -File packaging\windows\build-msi.ps1
```

It downloads python.org's embeddable Python 3.15.2 (checked against its SHA-256) and WiX 5 (a
local dotnet tool, `packaging/windows/.config`), stages `SparkSwapper.exe` (Python's
`pythonw.exe`, renamed) beside the app in `swapper\`, and writes
`dist\SparkSwapper-<version>-win-x64.msi`. `packaging\windows\smoke-test.ps1 -Msi <msi>` installs,
starts and uninstalls it (with `-Old <older msi>`, it also updates in place, as the app does);
CI runs both on a Windows runner for every push, and releases carry the MSI.

---

## Updates

Spark Swapper keeps itself current. Every **Sunday** (at a minute after 03:00 local
time picked once per box) it asks GitHub for the latest release, and when there's a
newer one it **installs it automatically** — unless you opt out.

- **Opt out:** Settings tab ▸ untick *Install new versions automatically* (it then only
  tells you an update is available), or untick the weekly check altogether. At install
  time: `sudo SWAPPER_AUTO_UPDATE=0 bash deploy/install.sh`.
- **On demand:** Settings ▸ *Check now* / *Update now*.
- **How it's safe:** the release package is checked against the release's `SHA256SUMS`
  and compile-checked before anything changes; `deploy/update.sh` from the new release
  runs outside the service (via `systemd-run`), copies `/opt/spark-swapper` aside,
  installs, waits for the page to answer, and **puts the old version back** if it
  doesn't. Your config, logins, connections and certificate are kept. Models keep
  serving — only the web page restarts. The result shows on the Settings tab.
- A Swapper running in Docker can't replace itself: it shows that an update is out;
  pull the new image (`pull-docker.sh`).
- **Signed releases (recommended):** the checksum only proves the download wasn't
  damaged — it comes from the same GitHub release as the package. To make boxes install
  only releases you signed, create a key once and ship its public half:
  ```bash
  ssh-keygen -t ed25519 -f ~/.ssh/spark-swapper-release -C "Spark Swapper releases"
  printf 'spark-swapper-release namespaces="spark-swapper-release" %s\n' \
    "$(cut -d' ' -f1,2 ~/.ssh/spark-swapper-release.pub)" > swapper/release-signers
  ```
  Commit `swapper/release-signers`; from the release after that, boxes refuse any update
  without a valid `spark-swapper-<version>.tar.gz.sig`. Sign each release with
  `deploy/sign-release.sh <version> ~/.ssh/spark-swapper-release` (the key never touches
  GitHub), or store the private key in the repo secret `RELEASE_SIGNING_KEY` to have the
  release workflow sign — automatic, but it then trusts anyone who can push to `main`.

**Publishing a release** (maintainers): a release is named by the day it ships, `YYYY.M.D`
without leading zeros — `2026.12.8` came out on 8 December 2026. Another release the same day
adds `.1`, `.2`, … (`2026.12.8.1`, up to `.99`). Set `swapper/VERSION` to that and add a
`## <version>` section to `CHANGELOG.md`, then merge to `main`. `.github/workflows/release.yml`
checks the version (one spelling, a real date, newer than the latest release), runs the tests,
builds `spark-swapper-<version>.tar.gz` (`git archive`), builds the Windows edition's
`SparkSwapper-<version>-win-x64.msi` on a Windows runner and smoke-tests it (installed fresh, and
as an update over the latest release's MSI), writes `SHA256SUMS` for both, and publishes release
`v<version>`, marked latest, with that changelog section as its notes. The page shows the version
and the day it came out.

- Installed copies compare up to four numbers, so `2026.12.8.1` follows `2026.12.8`. Copies up
  to 2.8.0, from when releases were numbered `X.Y.Z`, compare three and see any dated release as
  newer than their own, so they update to it as usual.
- Windows Installer versions stop at 255.255.65535, so the MSI's own ProductVersion is
  `(YYYY-2000).M.(D×100+N)`: `26.12.800` for `2026.12.8`, `26.12.801` for `2026.12.8.1`. It's what
  Windows' *Installed apps* shows; the file name keeps the real version. These sort like the
  releases and stay above 2.8.0, so each MSI replaces the one before. `build-msi.ps1` works it out
  and stops on a version that doesn't fit; `build-msi.ps1 -SelfTest` checks the mapping (CI runs it).

To update by hand: `git -C ~/spark-swapper pull && sudo bash ~/spark-swapper/deploy/install.sh`.

---

## Connecting apps

**Vision (Mac and Windows):** Connect tab ▸ *Connect Vision* ▸ **Create connection code**, then
paste it into Vision's setup wizard (*My Spark Swapper*). The code carries the API address
and key, the certificate's SHA-256 fingerprint (Vision pins it — no "untrusted
certificate" dance), and an **app token** that lets Vision show what's serving and switch
models without your password. Revoke a connection on the same tab at any time.
(Vision was previously called DSH; connections made under the old name keep working.)

The code is `SSC1:` + base64url (no padding) of JSON:

```json
{"v": 1, "name": "DGX Spark (spark-3f2a)", "hostname": "spark-3f2a", "platform": "nvidia-gb10",
 "version": "2026.12.8", "swapper_url": "https://192.168.1.42:8999",
 "api_base": "https://192.168.1.42:11443/v1", "api_key": "…", "model": "Qwen3.8-27B",
 "context": 262144, "fingerprint": "3A:9F:…", "token": "sst_…", "user": "pat"}
```

App tokens go in `Authorization: Bearer sst_…` on any `/api/*` call a signed-in user can
make, except managing users, tokens, passwords and updates. Useful endpoints:
`GET /api/status` (models with `installed`, `perf`, `measured`, `context`),
`POST /api/swap {"target": key}`, `GET /api/connect`, `POST /api/models/install {"key": …}`,
`GET /api/pictures` / `POST /api/pictures {"enabled": bool}`, `POST /api/context {"key": …, "tokens": …}`,
`POST /api/settings {"key": …, "context"?: tokens, "switches"?: {"pdf": true, …}}` (202 with a job when
the model restarts; turning on an `admin_only` switch such as `ablit` needs an admin's browser
session), `POST /api/models/install {"key": …, "variant": "long"}` for a card's other build,
`POST /api/swap/cancel`, `POST /api/measure` (the serving model; `/api/status` says `measuring`)
and `GET /api/activity`. Each model in `/api/status` lists its `contexts`, `switches` and
`inputs`, and its `voice` block says what Vision Server speaks and hears with
([Voice](#voice-what-vision-server-speaks-and-hears-with)); `GET /api/voice` has the Voice tab's cards,
`POST /api/voice {"role": "speak"|"hear", "key": …}` chooses one and `POST /api/voice/install {"key": …}`
installs one.
`GET /api/media` has the Images and Video tabs' cards, and `POST /api/media/start`, `/stop`, `/instead` and
`/generate` work as on the page ([Images and Video](#images-and-video-picture-and-video-models)); the status's
`media` block says which picture and video servers run. `/api/status` also has `bandwidth`, `memory_use` and
each model's `memory` and `speed` ([Memory and speed](#memory-and-speed)). `GET /api/session` has `version`
(exactly `swapper/VERSION`) and `released`, the day it came out (`"2026-12-08"`, or null for a version that
isn't a date).
Everything about storage (`/api/storage`), deleting models, adding one from Hugging Face, removing a voice
model (`POST /api/voice/remove`), installing or removing a picture or video model (`POST /api/media/install`,
`/api/media/remove`) and the Hugging Face and NGC keys needs a signed-in browser session — app tokens are
refused, and the changes are admin-only.

**Anything OpenAI-compatible:** base URL `https://<box>:11443/v1`, the API key, and the
model ID — the Connect tab has copy-paste setups for common tools.

---

## Docker (pulled from GitHub Artifacts)

A container image is built on every push and stored as a GitHub Actions artifact.
To pull and run it:

```bash
export GH_TOKEN=github_pat_...   # fine-grained PAT with Actions read on this repo
bash pull-docker.sh             # finds the latest successful `docker` run, loads, and starts
```

`pull-docker.sh` downloads the artifact tarball, `docker load`s it as
`gnubyte/dgx-spark-swapper:latest`, and runs it on the host network with
`/var/run/docker.sock` and `/etc/spark-swapper` mounted (so it can drive the model
containers and keep its cert/state). You can also build it yourself:

```bash
docker build -t dgx-spark-swapper .
docker run -d --name spark-swapper --network host \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /etc/spark-swapper:/config -v /var/lib/spark-swapper:/state \
  dgx-spark-swapper
```

The container version drives Docker-based models; the recipe-script, llama.cpp, nginx
and update features need the host install.

---

## Trusting the self-signed SSL (AWS / EC2, macOS, Windows, curl)

This page and the `:11443` model front use a self-signed certificate. Browsers and AWS
tooling reject it until you add it to a trust store. Download it from the UI
(**Connect** tab → *Download the certificate*, or `https://<host>:8999/cert.crt`) and
check its fingerprint against the one the Connect tab shows
(`openssl x509 -in spark-swapper.crt -noout -fingerprint -sha256`), then:

1. **macOS** — open the `.crt`, drag it into **Keychain Access → System**. Select it,
   right-click → *Get Info* → *Trust* → set **"When using this certificate"** to
   **Always Trust**.
2. **Windows** — double-click the `.crt` → *Install Certificate* → place it in the
   **Trusted Root Certification Authorities** store (per-machine, or per-user).
3. **Linux / CLI** —
   ```bash
   sudo cp spark-swapper.crt /usr/local/share/ca-certificates/spark-swapper.crt
   sudo update-ca-certificates
   curl --cacert spark-swapper.crt https://<host>:8999/   # no -k needed
   ```
4. **Node.js tools** keep their own list: `export NODE_EXTRA_CA_CERTS=~/spark-swapper.crt`.
5. **AWS EC2 / Lightsail** (trust from an EC2 host or your AMI) — copy the cert to
   `/usr/local/share/ca-certificates/spark-swapper.crt` (bake it into the AMI, or run
   on each instance), then `update-ca-certificates`. For **ALB / CloudFront / API
   Gateway** you must use a *CA-signed* cert (Let's Encrypt / ACM) — a self-signed
   cert can't be attached there; trust it on the client side instead (steps 1–3).
6. **AWS SDK / boto3** (Python, from any host) —
   ```python
   import boto3, os
   os.environ["AWS_CA_BUNDLE"] = os.path.expanduser("~/spark-swapper.crt")
   s3 = boto3.client("s3")   # or pass verify=... to requests/urllib
   ```

---

## Security

- Passwords are hashed with scrypt (PBKDF2 fallback on libressl builds).
- Sessions are HMAC-signed cookies (`HttpOnly; Secure; SameSite=Strict`, 30 days).
  Changing a password signs out that user's other browsers (per-user epoch).
- App tokens (`sst_<id>_<secret>`) are stored only as SHA-256 hashes (`tokens.json`,
  0600); they act as their user minus user/token/password/update management, and are
  revoked when the user is removed. `spark-swapper-reset-login` clears them too.
- Multi-user: first visitor creates the **admin** login; admins add others via the
  Users tab. Non-admins get 403 on admin routes.
- Every state change is a JSON POST that must carry an `X-Swapper` header and a
  matching `Origin`; five wrong passwords from one address locks it out on a
  doubling interval (30 s → 1 h).
- The model servers listen on `127.0.0.1` only; the HTTPS front on `:11443` written by
  Spark Swapper refuses requests without the API key (Bearer or `x-api-key`). A fresh
  install gets its own random key. Models whose servers have no key of their own
  (TensorFold 27B, Nemotron) won't start while `:11443` is served by a front that doesn't
  check the current key — run *Provisioning ▸ HTTPS front* first.
- llama.cpp servers and `sd-server` (Strix Halo) run as a throwaway unprivileged user (`DynamicUser`)
  with a read-only system; the weights and builds live in `/var/lib/spark-swapper-runtime`.
- The picture and video servers listen on 127.0.0.1 only and check the API key. Their containers are
  published on loopback only (a `docker_run` that publishes anything else, or uses the host's network, is
  refused) with `--restart no`; finished videos reach the page from its own origin. Installing and removing
  them is admin-only and refused to app connections, and an accepted license is kept with who accepted it
  and when.
- Recipe scripts run as the box's user (via `setpriv`), with secrets passed in the
  environment rather than on the command line.
- `sudo spark-swapper-front` sets up the HTTPS front from a shell (Vision's Spark guide uses it);
  an update replaces a front written by the Windows app's own Spark guide with one that
  checks the key.
- Downloads (weights, llama.cpp, sd-server, updates) are verified against published SHA-256s
  before use; archives are unpacked with path checks. Hugging Face file names that would
  leave their folder are refused, and the Hugging Face token is not carried to the CDN
  that serves the files.
- Adding a model from a link, deleting models and removing leftovers are admin-only and not
  available to app connections. A link is parsed strictly (`owner/name`, never a path or a
  shell fragment); an added model can only use the catalog's engine templates, and what an admin
  types as extra arguments is passed as plain arguments, not through a shell.
- The NGC API key (for NVIDIA's speech NIM) is kept in the 0700 state dir. nvcr.io is signed in to with a
  throwaway docker config, deleted after the pull, so the key isn't left in root's `~/.docker`; the container
  gets it in its environment (as NVIDIA's docs run it), and its HTTP API listens on 127.0.0.1 only, with the
  gRPC port not published at all.
- Strict CSP (no inline scripts), TLS 1.2+ only, `X-Frame-Options: DENY`.
- **The first visitor creates the admin login, so open the page yourself right
  after installing** — anyone else on the LAN could claim it.

---

## Configuration & layout

- `swapper/catalog.json` — the models, voices and picture and video models: platforms, install
  steps, start/stop, speeds, memory and speed figures.
- `swapper/models.json` — the site template (ports, API key, OpenClaw paths, per-box
  overrides). Rendered once to `/etc/spark-swapper/models.json`.
- `swapper/VERSION` — this release's version: the day it shipped, `YYYY.M.D` (`2026.12.8`), with
  `.N` for another release that day ([Publishing a release](#updates)).
- `swapper/app.py` — the HTTPS server, auth, app tokens and routing.
- `swapper/engine.py` — the swap engine (stop/start/verify/measure models, repoint
  OpenClaw, boot reconcile).
- `swapper/installer.py` — provisioning: presence detection, infrastructure installs,
  model installs (and the delete jobs).
- `swapper/storage.py` — disk usage, what each model takes, safe deletion.
- `swapper/voice.py` — the Voice tab: the speech models Vision Server uses, the NVIDIA NIM containers,
  pausing them around model switches, and the `voice` block of `/api/status`.
- `swapper/media.py` — the Images and Video tabs: the picture and video servers (vLLM-Omni containers,
  `sd-server`), running them beside or instead of the chat model, and the `media` block of `/api/status`.
- `swapper/memplan.py` — what a model holds in memory and the speed the memory bandwidth allows
  (estimates for the page).
- `swapper/memwatch.py`, `crashlog.py`, `lowmem.py` — the Memory tab's sampler, the crash evidence (the memory
  ring on disk, the boot record, health checks, the redacted crash-log bundle) and the last-resort low-memory guard.
- `swapper/hfmodels.py` — Add from Hugging Face: inspect a repo, build a model entry from a profile.
- `swapper/updater.py` — the weekly update check and self-install.
- `swapper/hardware.py`, `config.py`, `fetch.py`, `tokens.py` — platform detection (with the
  machine's name and memory bandwidth), config merging, verified downloads, app tokens.
- `swapper/web/` — the static frontend (index.html, app.js, app.css).
- `deploy/install.sh`, `deploy/update.sh`, `deploy/spark-swapper.service` — host
  install, self-update with rollback, systemd unit.
- `install-swapper.sh` — the one-click bootstrap (installs git, clones, runs install).
- `pull-docker.sh` — pull the container from GitHub Artifacts and run it.
- `swapper/winplat.py`, `procs.py` — the Windows edition: its folders, the GPU and driver from the
  registry, and the background `llama-server.exe` and `sd-server.exe` processes (`processes.json`).
- `packaging/windows/` — the Windows edition's MSI: `SparkSwapper.wxs` (WiX 5), `build-msi.ps1`,
  `smoke-test.ps1`, `make-icon.py`.
- `tests/` — unit tests: `python3 -m unittest discover -s tests`.
- `.github/workflows/` — `test.yml` (tests, and the MSI built and smoke-tested on Windows),
  `release.yml` (releases on a VERSION bump: checks the date version, builds and smoke-tests both
  packages, publishes), `docker.yml` (container artifact).

Local UI preview with sample data (no root needed):

```bash
SWAPPER_DEMO=1 SWAPPER_DEMO_HTTP=1 SWAPPER_BIND=127.0.0.1 SWAPPER_PORT=18999 \
  SWAPPER_CONF=/tmp/ss/conf SWAPPER_STATE=/tmp/ss/state python3 swapper/app.py
# http://127.0.0.1:18999 — sign in as admin / admin. SWAPPER_DEMO_PLATFORM=amd-strix-halo for the Strix Halo view.
```

The Windows edition's demo shows the Strix Halo's catalog unless `SWAPPER_DEMO_PLATFORM` says otherwise. In
the demo a picture model runs and makes placeholder pictures; videos aren't made.

## Logs

- Host: `journalctl -u spark-swapper -f`
- llama.cpp models (Strix Halo): `journalctl -u swapper-llama-<model> -f`
- Updates: `/var/lib/spark-swapper/update.log`
- What changed (switches, context changes, pictures on/off, the Images and Video tabs):
  `/var/lib/spark-swapper/activity.log`
- Pictures (the Pictures switch's Qwen-Image): `journalctl --user -u qwen-image -f` (as the box user)
- The Images and Video tabs' servers: `docker logs -f swapper-media-images` (or `swapper-media-videos`) on the
  DGX Spark, `journalctl -u swapper-media-images -f` (or `-videos`) on a Strix Halo
- Magpie TTS (the Voice tab's NVIDIA voices): `docker logs -f swapper-voice-magpie` and
  `docker logs -f swapper-voice-magpie-zeroshot`
- Docker: `docker logs -f spark-swapper`
- Each recipe launch log is kept under the state dir (`/var/lib/spark-swapper/` or
  the `/state` volume).
- Crash evidence: the memory ring `/var/lib/spark-swapper/memring/`, the boot record `boots.json`, verdicts and
  crashed runs' container logs `crashes/`, crash logs exported from Settings ▸ Diagnostics `exports/`
