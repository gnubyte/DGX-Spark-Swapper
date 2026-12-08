# Spark Swapper

A calm, multi-user web control panel for local LLM boxes — the **NVIDIA DGX Spark**
and the **AMD Strix Halo** (Ryzen AI Max+ 395, 128 GB). Switch between the models it
serves with one click, install new ones with their published speed and context in
front of you, connect Vision and your coding tools, and let it keep itself up to date —
all over HTTPS with a self-signed certificate.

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
  live memory meter and health dots for the HTTPS front and the OpenClaw gateway.
- Every model the box can run, with its **context window and speed**: the speed its
  recipe publishes (one request, and the total across several at once), and the speed
  Spark Swapper **measured on this box** the last time it loaded the model.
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

**Voice tab** — what Vision Server (Sparkia) speaks and hears with, in the Vision apps and on
the phone: Kokoro or **NVIDIA Magpie TTS Multilingual** for speaking, **NVIDIA Parakeet TDT**
v2 (English) or v3 (25 languages) for listening. Install, use and remove the NVIDIA ones;
Vision Server follows the choice from its next conversation. See [Voice](#voice-what-vision-server-speaks-and-hears-with).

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
| GPU memory limit (`ttm.pages_limit`, ~108 GiB; needs a reboot) | | ✓ |
| OpenClaw (Node.js + the `openclaw` npm package) | ✓ | ✓ |
| HTTPS front: nginx on `:11443`, **requires the API key** | ✓ | ✓ |

On the DGX Spark, llama.cpp comes with the model that uses it: installing the Qwen4 card
builds its image from llama.cpp's official CUDA release.

**Users tab** (admin) — add users, reset passwords, remove accounts.

**Settings tab** (admin) — updates (see below), a Hugging Face token for gated models, an
NGC API key for NVIDIA's speech models, and what this box is.

---

## Models

Speeds are tokens per second for one request (decode), from each recipe's own
benchmarks; "across 8" is the total with eight requests at once. Spark Swapper also
measures every model on your box when it loads it, and shows that next to these.

### DGX Spark (NVIDIA GB10, 128 GB)

| Model | Recipe | Context | Speed |
|---|---|---:|---|
| **Qwen3.8 27B** (TensorFold, DFlash2) | [MiaAI-Lab/Qwen3.8-27B-DGX-Spark-TensorFold](https://github.com/MiaAI-Lab/Qwen3.8-27B-DGX-Spark-TensorFold) | 262,144 | 58.3 prose · 136.9 code · 220.6 across 8 |
| **Qwen3.8 Flash Next** (TensorFold v1.2.7 Zig engine, NVIDIA FP4, MTP) — images; video, PDFs and abliterated optional | [MiaAI-Lab/Qwen3.8-Flash-Next-Single-DGX-Spark-TensorFold](https://github.com/MiaAI-Lab/Qwen3.8-Flash-Next-Single-DGX-Spark-TensorFold) | 262,144 or 131,072; 524,288 or 1,048,576 on its long-context build | 58.5 prose · 51.9 code · 230.1 across 5 (prefill ≈2,300/s); long-context build 64.4 · 200.9 across 8 at 262K |
| **Qwen4 35B-A3B** UD-Q4_K_XL, UD-Q5_K_M, UD-Q6_K or UD-Q8_K_XL (llama.cpp b12973 CUDA, MTP) — takes images · *experimental* | [unsloth/Qwen4-35B-A3B-GGUF](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF) · [Unsloth's guide](https://unsloth.ai/docs/models/qwen4) | 131,072 to 1,048,576 (262,144 by default) | UD-Q4_K_XL 75–81 with MTP, 62.8–65.5 without (Unsloth's RTX Spark runs); UD-Q5_K_M ≈65, UD-Q6_K ≈60, UD-Q8_K_XL ≈45 estimated; measured on your box · 25–41 GB of weights + an 11.5–22 GB engram read from the disk |
| **Qwen4 35B-A3B NVFP4** (vLLM Qwen4 image, MTP drafts) — takes images · *experimental* | [RadixArk/Qwen4-35B-A3B-NVFP4](https://huggingface.co/RadixArk/Qwen4-35B-A3B-NVFP4) · [tonyd2wild/Qwen4-35B-A3B-DGX-Spark](https://github.com/tonyd2wild/Qwen4-35B-A3B-DGX-Spark) | 262,144 (131,072 or 524,288) | 48.1 prose · 140.9 across 4, a ~9.6K-token prompt in 1.79 s (tonyd2wild's Spark runs) · 46.9 GB of weights, the SGLang card's download |
| **Qwen4 35B-A3B NVFP4** (SGLang Qwen4 branch, DFlash2 drafts) — takes images · *experimental* | [RadixArk/Qwen4-35B-A3B-NVFP4](https://huggingface.co/RadixArk/Qwen4-35B-A3B-NVFP4) + [RadixArk/Qwen4-35B-A3B-Dflash2](https://huggingface.co/RadixArk/Qwen4-35B-A3B-Dflash2) · [SGLang cookbook](https://docs.sglang.io/cookbook/autoregressive/Qwen/Qwen4-35B-A3B) | 262,144 (131,072 or 524,288) | 49.1 prose · 115.6 across 4 ([tonyd2wild's Spark runs](https://github.com/tonyd2wild/Qwen4-35B-A3B-DGX-Spark)); SGLang's 104.1 is at the drafter card's acceptance (4.35 a step, against 2.09 on prose) · 46.9 GB of weights |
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
The vLLM and TabbyAPI models are containers Spark Swapper creates itself, with
`--api-key`, bound to `127.0.0.1`.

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
llama.cpp has no DFlash drafter; DFlash2 and NVFP4 run on SGLang, on the next card.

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

Weights live in the shared Hugging Face cache (`~/.cache/huggingface/hub`), so two models
that use the same checkpoint — the Flash Next recipe and the vLLM FP4 card — take the disk
space once, and **Delete** keeps a checkpoint while another installed model still uses it.

### Strix Halo (AMD Ryzen AI Max+ 395, 128 GB)

llama.cpp's `llama-server` with the Vulkan backend, run as a systemd unit
(`swapper-llama-<model>`), with the models' own MTP heads for speculative decoding.

| Model | Weights | Context | Speed |
|---|---|---:|---|
| **Qwen3.8 27B** Q4_K_M | [lmstudio-community/Qwen3.8-27B-GGUF](https://huggingface.co/lmstudio-community/Qwen3.8-27B-GGUF) (16.8 GB) | 131,072 | 26.5 ([yandaq/qwen3.8-27b-strix-halo](https://github.com/yandaq/qwen3.8-27b-strix-halo)) |
| Qwen3.8 27B UD-Q8_K_XL | [unsloth/Qwen3.8-27B-GGUF](https://huggingface.co/unsloth/Qwen3.8-27B-GGUF) (31.5 GB) | 131,072 | 15.2 (same source) |
| Qwen3.8 Flash Next UD-Q3_K_XL + MTP head | [unsloth/Qwen3.8-Flash-Next-GGUF](https://huggingface.co/unsloth/Qwen3.8-Flash-Next-GGUF) (~93 GB) | 131,072 | not published — estimated 30–50; measured on your box after the first load |
| Qwen4 35B-A3B UD-Q5_K_M (built-in MTP head) — takes images; **Options…** picks UD-Q4_K_XL to UD-Q8_K_XL | [unsloth/Qwen4-35B-A3B-GGUF](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF) (37–63 GB with the vision projector; UD-Q5_K_M ~43 GB) | 131,072 to 1,048,576 | not published — estimated 40–60 for UD-Q5_K_M; measured on your box after the first load |

Flash Next needs the GPU to map ~96 GiB: run **Provisioning ▸ GPU memory limit** once
and reboot. llama.cpp comes from [unslothai/llama.cpp](https://github.com/unslothai/llama.cpp)
releases because mainline llama.cpp has no MTP drafting for these models yet; every
build is checked against the SHA-256 the release publishes. Qwen4 35B-A3B needs Unsloth's
b12966 build (4 December 2026, which merges Qwen4 support ahead of mainline's b12969) or
newer: its card refuses to start on an older one and says to update llama.cpp on the
Provisioning tab.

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
measure it and **Delete** can remove it.

A `docker` entry's `docker_run` can hold `{{ARGS:name}}` places, each with its default
arguments in `"arg_slots"`; a window (`"args"`), a switch (`"on_args"`/`"off_args"`) or a
build (its `"arg_slots"`) puts its own arguments there instead, so one container card can
offer windows, drafts and quantizations. Builds the page chooses between are the card itself,
named by `"own_build"`, and its `"variants"` marked `"choosable": true`, each with its own
`install`. An `hf_snapshot` step's `"carry_from"` lists commits a moved pin had before, whose
files are the same: what was downloaded at one of them is linked into the new commit instead
of being downloaded again.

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
older recipes left) so they can be cleaned up too.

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

### Voice: what Vision Server speaks and hears with

Vision Server (Sparkia's assistant, behind the Vision apps and Vision for Android) talks with two speech
models: one turns its replies into speech, one turns what you say into text. Out of the box both run on the
CPU inside Vision Server — **Kokoro v1.0** (53 voices, 9 languages) and **NVIDIA Parakeet TDT 0.6B v2**
(English). The **Voice** tab adds NVIDIA's bigger ones and switches between them:

| Role | Model | Where it runs | Memory | Install |
|---|---|---|---|---|
| Speaks | Kokoro v1.0 | inside Vision Server, CPU | small | built in |
| Speaks | **NVIDIA Magpie TTS Multilingual** (DGX Spark) — more natural, 12 languages, voices with emotions | NVIDIA's speech NIM, GPU, `swapper-voice-magpie` on 127.0.0.1:8897 | ~18 GiB while on | ~30 GB, 20–45 min, needs an NGC API key |
| Hears | NVIDIA Parakeet TDT 0.6B v2 (English) | inside Vision Server, CPU | small | built in |
| Hears | **NVIDIA Parakeet TDT 0.6B v3** — 25 European languages, found by itself | inside Vision Server, CPU (sherpa-onnx int8, from the Hugging Face cache) | small | ~1 GB, a minute |

- **Magpie** needs a free NGC API key (org.ngc.nvidia.com/setup/api-keys, with *NGC Catalog* access) on the
  Settings tab. The install signs in to nvcr.io with a throwaway docker config, pulls the container, starts it
  (`NIM_TAGS_SELECTOR=name=magpie-tts-multilingual`, the model cache in `~/.cache/nim/magpie-tts-multilingual`)
  and waits until `/v1/health/ready` answers; the first start downloads the model. While it's chosen it holds
  about 18 GiB beside the language model (NVIDIA's figures for the default profile: 5.2 GiB host + 12.6 GiB GPU).
  **A model switch pauses it** while the new model loads, then starts it again if at least ~20 GiB are free;
  otherwise it stays paused (*Start it* on its card tries again) and Vision speaks with Kokoro meanwhile.
  After a reboot the Swapper starts it again once the model is up (docker doesn't revive it by itself, so the
  two never load at once). Choosing Kokoro stops it, so its memory goes back to the model. NVIDIA watermarks every clip it makes (Perth).
- **Parakeet v3** is downloaded into the box user's Hugging Face cache (pinned commit), and Vision Server loads
  it from there, between conversations, when it's chosen.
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
`not_installed`. Anything but a `ready` NVIDIA model means "use your own".

The models are the catalog's `"voices"` section: each entry has a `role` (`speak` or `hear`), a `kind`
(`builtin`, `nim` with its `image`, `profile`, `container`, `port`, `cache` and `need_gib`, or `hf-transducer`
with its `repo_id`, pinned `revision` and `include` files), `platforms`, and the card's `title`, `engine`,
`tagline`, `languages`, `notes` and `install` (`size_gb`, `time`, `requires`).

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
35B-A3B with its quantizations, windows and MTP drafts, Qwen3.8 27B, Qwen3.8 Flash Next) and GGUFs
added from Hugging Face — installs and runs them, and keeps itself up to date.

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
4. **Models:** on **Qwen4 35B-A3B**, open **Options…**, pick the quantization, window and MTP
   drafts, press **Install**, then **Switch to this**.

| Qwen4 35B-A3B | Download | GPU memory at 128K | Speed (estimate) |
|---|---:|---:|---|
| UD-Q4_K_XL | 37 GB | 34 GiB | 45–65 tok/s: the fastest, a little less exact |
| **UD-Q5_K_M** (default) | 43 GB | 36 GiB | 40–60 tok/s: close to the full model and quick |
| UD-Q6_K | 52 GB | 38 GiB | 38–54 tok/s |
| UD-Q8_K_XL | 63 GB | 49 GiB | 30–42 tok/s: as close to the original as a GGUF gets |

The speeds are estimates from the memory bandwidth, not measurements; Spark Swapper measures
the real one after the first load. Start with UD-Q5_K_M, MTP drafts on and 128K or 256K.

**How it differs from Linux**

- Everything stays on this PC: the page is plain HTTP on 127.0.0.1:8999 (no certificate needed),
  and the model is an OpenAI-compatible API at **http://127.0.0.1:8888/v1** with its own key
  (`sk-local-…`, on the Connect tab, where the snippets are written for PowerShell). No nginx,
  no OpenClaw, no Docker cards (vLLM, SGLang, NIM voices); the built-in voices only.
- `llama-server.exe` runs in the background, not as a service. The dashboard's **Stop it** stops
  the model; **Settings ▸ Quit Spark Swapper** closes the page and leaves the model serving.
  Spark Swapper starts at sign-in (turn that off in Task Manager ▸ *Startup apps*); the Start
  menu's *Spark Swapper* starts it and opens the page.
- **Updates:** the same weekly check. The Windows edition downloads the release's MSI, checks it
  against `SHA256SUMS` (and a signature, as on Linux, once the copy ships `release-signers`)
  and installs it quietly; the page is back in a few seconds and models keep serving.
- **Where things are:** the program in `%LOCALAPPDATA%\Programs\Spark Swapper`; settings,
  logins, llama.cpp builds and models in `%LOCALAPPDATA%\Spark Swapper` (point the user
  environment variable `SWAPPER_HOME` elsewhere, e.g. a bigger drive, and restart Spark Swapper to
  move it). Logs: `state\logs\spark-swapper.log` and `state\logs\<model>.log` there.
- **Uninstall:** *Settings* ▸ *Apps* ▸ *Installed apps* ▸ *Spark Swapper* ▸ *Uninstall*. It stops
  the models it started and removes the program; delete `%LOCALAPPDATA%\Spark Swapper` to remove
  the models and settings too.
- It also runs on other Windows PCs with an AMD Radeon GPU (it was tested on a Radeon RX 6800 XT);
  on one that isn't a Strix Halo it says so and still shows the models, though the big ones won't
  fit.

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
 "version": "2.0.0", "swapper_url": "https://192.168.1.42:8999",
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
Everything about storage (`/api/storage`), deleting models, adding one from Hugging Face, removing a voice
model (`POST /api/voice/remove`) and the Hugging Face and NGC keys needs a signed-in browser session — app
tokens are refused, and the changes are admin-only.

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
- llama.cpp servers (Strix Halo) run as a throwaway unprivileged user (`DynamicUser`)
  with a read-only system; the weights and builds live in `/var/lib/spark-swapper-runtime`.
- Recipe scripts run as the box's user (via `setpriv`), with secrets passed in the
  environment rather than on the command line.
- `sudo spark-swapper-front` sets up the HTTPS front from a shell (Vision's Spark guide uses it);
  an update replaces a front written by the Windows app's own Spark guide with one that
  checks the key.
- Downloads (weights, llama.cpp, updates) are verified against published SHA-256s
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

- `swapper/catalog.json` — the models: platforms, install steps, start/stop, speeds.
- `swapper/models.json` — the site template (ports, API key, OpenClaw paths, per-box
  overrides). Rendered once to `/etc/spark-swapper/models.json`.
- `swapper/VERSION` — this release's version.
- `swapper/app.py` — the HTTPS server, auth, app tokens and routing.
- `swapper/engine.py` — the swap engine (stop/start/verify/measure models, repoint
  OpenClaw, boot reconcile).
- `swapper/installer.py` — provisioning: presence detection, infrastructure installs,
  model installs (and the delete jobs).
- `swapper/storage.py` — disk usage, what each model takes, safe deletion.
- `swapper/voice.py` — the Voice tab: the speech models Vision Server uses, the NVIDIA NIM container,
  pausing it around model switches, and the `voice` block of `/api/status`.
- `swapper/hfmodels.py` — Add from Hugging Face: inspect a repo, build a model entry from a profile.
- `swapper/updater.py` — the weekly update check and self-install.
- `swapper/hardware.py`, `config.py`, `fetch.py`, `tokens.py` — platform detection,
  config merging, verified downloads, app tokens.
- `swapper/web/` — the static frontend (index.html, app.js, app.css).
- `deploy/install.sh`, `deploy/update.sh`, `deploy/spark-swapper.service` — host
  install, self-update with rollback, systemd unit.
- `install-swapper.sh` — the one-click bootstrap (installs git, clones, runs install).
- `pull-docker.sh` — pull the container from GitHub Artifacts and run it.
- `swapper/winplat.py`, `procs.py` — the Windows edition: its folders, the GPU and driver from the
  registry, and the background `llama-server.exe` processes (`processes.json`).
- `packaging/windows/` — the Windows edition's MSI: `SparkSwapper.wxs` (WiX 5), `build-msi.ps1`,
  `smoke-test.ps1`, `make-icon.py`.
- `tests/` — unit tests: `python3 -m unittest discover -s tests`.
- `.github/workflows/` — `test.yml` (tests, and the MSI built and smoke-tested on Windows),
  `release.yml` (releases on a VERSION bump), `docker.yml` (container artifact).

Local UI preview with sample data (no root needed):

```bash
SWAPPER_DEMO=1 SWAPPER_DEMO_HTTP=1 SWAPPER_BIND=127.0.0.1 SWAPPER_PORT=18999 \
  SWAPPER_CONF=/tmp/ss/conf SWAPPER_STATE=/tmp/ss/state python3 swapper/app.py
# http://127.0.0.1:18999 — sign in as admin / admin. SWAPPER_DEMO_PLATFORM=amd-strix-halo for the Strix Halo view.
```

## Logs

- Host: `journalctl -u spark-swapper -f`
- llama.cpp models (Strix Halo): `journalctl -u swapper-llama-<model> -f`
- Updates: `/var/lib/spark-swapper/update.log`
- What changed (switches, context changes, pictures on/off): `/var/lib/spark-swapper/activity.log`
- Pictures: `journalctl --user -u qwen-image -f` (as the box user)
- Magpie TTS (the Voice tab's NVIDIA voice): `docker logs -f swapper-voice-magpie`
- Docker: `docker logs -f spark-swapper`
- Each recipe launch log is kept under the state dir (`/var/lib/spark-swapper/` or
  the `/state` volume).
