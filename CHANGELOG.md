# Changelog

## 2.8.0

- **Spark Swapper for Windows: an MSI for AMD Strix Halo PCs.** `SparkSwapper-2.8.0-win-x64.msi` installs the
  same app for one Windows account, with no administrator rights, and brings its own Python (python.org's 3.15.2
  embeddable). When the install finishes it starts and opens http://127.0.0.1:8999; after that it starts at
  sign-in. The README's *Windows edition* section has the steps.
  - **What it shows:** the Strix Halo's llama.cpp cards (Qwen4 35B-A3B, Qwen3.8 27B, Qwen3.8 Flash Next) and GGUFs
    added from Hugging Face. Docker, vLLM and SGLang cards and the NVIDIA voices stay Linux-only.
  - **Provisioning** checks the AMD graphics driver's Vulkan, installs Unsloth's llama.cpp for Windows (Vulkan, MTP
    drafts, checked against its SHA-256) and shows how much memory the GPU may use, with where to raise Variable
    Graphics Memory in AMD Software.
  - **Serving:** `llama-server.exe` runs in the background at http://127.0.0.1:8888/v1 with its own `sk-local-…` key.
    **Stop it** on the dashboard stops it; quitting or updating Spark Swapper leaves it serving, and the next start
    picks it up again.
  - **Updates** come as the release's MSI, checked against `SHA256SUMS` (and a signature once a copy ships
    `release-signers`) and installed quietly; the page is back within seconds and models keep serving.
  - **Uninstalling** stops the models it started and removes the program. Settings and models stay in
    `%LOCALAPPDATA%\Spark Swapper`.
  - Tested on Windows 11 with a Radeon RX 6800 XT: the install, llama.cpp b12966 over Vulkan, a GGUF from Hugging
    Face (Qwen3 0.6B, 284 tok/s), an update from 2.7.0 with the model serving, and the uninstall. Not yet run on a
    Strix Halo.
- **Qwen4 35B-A3B on the Strix Halo: choose the quantization, the window and MTP drafts**, on Linux and Windows,
  as on the Spark's card. **Options…** offers `UD-Q4_K_XL`, `UD-Q5_K_M` (the default, as before), `UD-Q6_K` and
  `UD-Q8_K_XL`, windows of 128K, 256K, 512K or 1M, and MTP drafts on or off. A larger window raises the GPU memory
  the card asks for. The speeds stay estimates until Spark Swapper measures your box.
- Releases carry the MSI as well, built and smoke-tested (install, start, update in place, uninstall) on a Windows
  runner, and `SHA256SUMS` covers both packages. `deploy/sign-release.sh` signs both.

## 2.7.0

- **A new card: Qwen4 35B-A3B NVFP4 on vLLM with MTP drafts**, the setup tonyd2wild's DGX Spark runs call the best
  all-round.
  - **What it runs:** RadixArk's NVFP4 checkpoint (the SGLang card's 46.9 GB download, so with that card installed
    only the image is fetched) on `vllm/vllm-openai:qwen4`, the image vLLM's own Qwen4 recipe points to. The
    install pins it by digest and tags it `swapper/vllm-qwen4:f247de7`, adding nothing. Qwen4's MTP head drafts one
    token a step, the KV cache is FP8 and the n-gram table is read from the disk, which leaves room for ~3.5M
    tokens of cache at 62% of the memory.
  - **Options…** chooses a window of 128K, 256K or 512K (eight chats at once) and turns MTP drafts on or off.
  - **What speed to expect:** on a Spark it measured 48.1 tok/s alone, 140.9 across four and a ~9.6K-token prompt
    in 1.79 s: about 2% behind SGLang with DFlash2 for one chat, ahead with several, and ready in about 2 minutes
    instead of 9–13.
  - Experimental, and not yet run on a box with Spark Swapper. Neither NVFP4 card's accuracy has been measured.
- The Qwen4 cards now sit llama.cpp, vLLM, SGLang in that order, and their notes point to each other.

## 2.6.0

- **Qwen4 35B-A3B on the DGX Spark: choose the quantization, the window and the drafts.** **Options…** on the card
  now offers:
  - **Four quantizations** of Unsloth's GGUFs: `UD-Q4_K_XL` (36 GB, the fastest: 75–81 tok/s with MTP in Unsloth's
    RTX Spark runs), `UD-Q5_K_M` (42 GB, the default, as before), `UD-Q6_K` (51 GB) and `UD-Q8_K_XL` (62 GB, the
    closest to the original). Each is its own download. On a card with nothing installed, choose one and press
    Install. Once one is installed, another is installed from Options… while the model keeps serving, then chosen.
    The others stay on the disk, and `UD-Q6_K` and `UD-Q8_K_XL` share their 22 GB engram.
  - **Windows of 128K, 256K, 512K or the native 1M.** Four chats share the KV cache, and the free memory a start
    needs grows with the window.
  - **MTP drafts** on or off.
- **A new card: Qwen4 35B-A3B NVFP4 on SGLang with DFlash2 drafts**, the setup behind SGLang's DGX Spark figures.
  - **What it runs:** RadixArk's NVFP4 checkpoint (46.9 GB) with RadixArk's DFlash2 block drafter, at 256K, 128K or
    512K and eight chats at once. Options… turns DFlash2 off in favour of Qwen4's own MTP head.
  - **Why it builds its own image:** DFlash2 needs a hidden-state capture that is only in SGLang's open Qwen4 pull
    request (sgl-project/sglang#55182). The install builds `swapper/sglang-qwen4:pr55182-b69214f`: SGLang's
    published Qwen4 image, pinned by digest, with that pull request's Python at commit `b69214f` laid over it and
    checked against its SHA-256. Nothing is compiled.
  - **What speed to expect:** on a Spark this setup measured 49.1 tok/s alone and 115.6 across four on ordinary
    prompts. SGLang's 104.1 tok/s goes with prompts the drafter predicts about twice as well (4.35 tokens accepted a
    step on its card's benchmarks, against 2.09).
  - Experimental, and not yet run on a box with Spark Swapper.
- **Fresh installs of the Qwen4 card work again.** Unsloth rewrote the GGUF repo's history, so the commit 2.4.0
  pinned (`a1d33fca`) is gone from Hugging Face and the download stopped at "Hugging Face has no model … at
  a1d33fca…". The card pins `85a51187` now, which holds the same files. A box that already downloaded `UD-Q5_K_M`
  has those files linked into the new commit when Spark Swapper starts, so nothing is downloaded again and the model
  keeps starting. The Strix Halo card pins the same commit; its files are kept by name, so nothing changes there.
- A quantization no longer counts as installed because another one of the same commit is: they share the vision
  projector, which alone used to satisfy the check.
- For catalog authors: a `docker` card's command line can have `{{ARGS:name}}` places, filled by the chosen build,
  window and switches (`arg_slots`, `args`, `on_args`/`off_args`). A card can offer builds to choose between
  (`own_build`, and `variants` marked `choosable`), and an `hf_snapshot` step can name `carry_from` commits.
  `/api/settings` takes `build`, and each card in `/api/status` lists its `builds`.

## 2.5.0

- **A Voice tab: choose what Vision Server speaks and hears with.** Until now its voice was fixed: Kokoro v1.0
  speaking (53 voices, 9 languages) and NVIDIA Parakeet TDT 0.6B v2 listening (English), both on the CPU inside
  Vision Server. The tab lists, for each role, what this box can use, installs and removes the NVIDIA ones, and
  switches between them. Vision Server (Sparkia) follows the choice when it's connected to this Spark Swapper and
  uses its own built-in models whenever a choice isn't ready, so a conversation never goes silent. Vision for Android
  needs no update: the phone still gets 24 kHz audio and the voice list from the server.
  - **NVIDIA Magpie TTS Multilingual** (DGX Spark): NVIDIA's speech NIM, which sounds more natural than Kokoro,
    speaks 12 languages and has voices with emotions (calm, happy, sad, angry, fearful). It runs on the GPU in its
    own container (`swapper-voice-magpie`, `nvcr.io/nim/nvidia/magpie-tts-multilingual:1.11.0`), with its HTTP API
    on 127.0.0.1:8897 only. It holds about 18 GiB while it's on, which fits beside Qwen4 35B-A3B and the other
    llama.cpp models with room to spare. A model switch pauses it while the new model loads and starts it again when
    there's room; it stays paused (and Vision speaks with Kokoro) next to a model that leaves too little. After a
    reboot it starts once the model is up, never at the same time. Installing
    it needs a free **NGC API key** (Settings ▸ NVIDIA NGC). The first start downloads the model (the whole install
    takes 20–45 minutes). NVIDIA watermarks every clip it makes (Perth), and that can't be turned off.
  - **NVIDIA Parakeet TDT 0.6B v3** (both platforms): the same recognizer as v2, now hearing 25 European languages.
    It's sherpa-onnx's int8 export (about 1 GB), downloaded into the Hugging Face cache, and Vision Server loads it on
    the CPU just as it loads v2.
- **`/api/status` has a `voice` block** (`speak` and `hear`: the chosen model's `key`, `kind`, `ready`, `state`,
  and its `url` or `folder`), which Vision Server reads. There are new routes too: `GET /api/voice`,
  `POST /api/voice {role, key}`, `POST /api/voice/install {key}`, and, admin only, `POST /api/voice/remove {key}`
  and `GET`/`POST /api/ngc/token`. App connections can't remove a voice model or see the key.
- Signing in to nvcr.io uses a throwaway docker config that's deleted after the pull, so the NGC key isn't left in
  root's `~/.docker`. The Storage tab treats the voice models' downloads as theirs rather than as leftovers.

## 2.4.1

- **Strix Halo: Qwen3.8 27B (4-bit and 8-bit), Qwen3.8 Flash Next and GGUF models added from Hugging Face start on
  the llama.cpp Spark Swapper installs.** Their cards passed `--no-mmap`, which llama.cpp replaced with `--load-mode`
  in b10875 (September 2026). Every Unsloth build the Provisioning tab installs is newer than that, and `llama-server`
  exits on an argument it doesn't know, so these models stopped at `error: invalid argument: --no-mmap`. The cards now
  pass `--load-mode none`, which does the same thing (the weights are read into memory, not memory-mapped). A model
  added from Hugging Face before this update has the flag rewritten when it starts, and so do `--mmap`, `--mlock` and
  `--direct-io` in a local override.
- **Qwen4 35B-A3B on Strix Halo runs on Unsloth's llama.cpp b12966-mix-e49c75f** (published 4 December 2026). That
  build merges Qwen4 support (ggml-org/llama.cpp#33626) into b12966, so the card no longer asks for b12969 and turns
  it away. Update llama.cpp on the Provisioning tab to get it.

## 2.4.0

- **Qwen4 35B-A3B** (Qwen, released 3 December 2026): a 35B mixture of experts with 3B active, a 1M native window,
  images in, thinking and tool calling, in Unsloth's `UD-Q5_K_M` GGUF (27 GB of weights plus a 15 GB engram). Marked
  experimental until it has run on more boxes.
  - **DGX Spark:** the first llama.cpp card on the Spark. Qwen4 needs llama.cpp b12969 or newer, which no Spark engine
    image has yet, so the install builds a small image (`swapper/llama-cpp-cuda:b12973`) from llama.cpp's own arm64
    CUDA 13.5 release, which has kernels for the GB10 (`sm_121a`). Both downloads are checked against the SHA-256 the
    release publishes, and nothing is compiled. The card serves 256K, four chats at once, with the built-in MTP head
    drafting (depth 2) and the engram read from the disk as it's needed, as Unsloth's guide runs it. It speaks the
    Anthropic API too. About 65 tok/s is expected (Unsloth's RTX Spark runs of the 4-bit quant); Spark Swapper
    measures it after the first load.
  - **Strix Halo:** a llama.cpp (Vulkan) card at 128K. It needs Unsloth's llama.cpp built on b12969 or newer and says
    so, rather than failing to load, until that build is installed (Provisioning ▸ llama.cpp).
- **One quantization, not the whole repo.** An `hf_snapshot` install step can name `include` patterns, as
  `hf download --include` takes them: Qwen4's card fetches `UD-Q5_K_M/*` and the vision projector (~43 GB) at a pinned
  commit, not the repo's other ~775 GB of quantizations and engram tables. Whether it is installed is judged by the
  same files, and another quantization of the same commit is kept track of alongside.
- llama.cpp cards can name a vision projector (`mmproj_file`) and the oldest llama.cpp build they run on
  (`llamacpp_min_build`).

## 2.3.1

- **Flash Next 512K / 1M installs again.** The INT4-AutoRound checkpoint's author squashed its Hugging Face history
  on 2026-11-01, so the commit the long-context recipe pins (`14642741`) is gone and `prepare.sh` stopped with
  "Revision not found". The install and both long windows now pass `MODEL_REVISION` = `8b145d7f`, the one commit
  left (same 125 files, 121.9 GiB, `qwen4_exp` GPTQ int4 g128).
- **Abliterated at 512K, on the vLLM Flash Next card.** TensorFold can't do it (its v1.2.7 build stops at 256K, and
  the long-context build's INT4 checkpoint can't take the abliteration overlay), but the vLLM recipe serves drowzeys's
  abliterated checkpoint with YaRN at 512K. *Options…* ▸ **Abliterated** on that card (admin only, Hugging Face token
  required): the first start downloads the gated ~99 GiB checkpoint with the recipe's `download.sh`, once. A switch can
  now name a checkpoint of its own to fetch before the start (`fetch`).
- **No engine phones home.** Every model start sets `VLLM_NO_USAGE_STATS=1`, `DO_NOT_TRACK=1`,
  `HF_HUB_DISABLE_TELEMETRY=1` and `TENSORFOLD_NO_UPDATE_CHECK=1`: in docker cards' containers (recreated once), in
  recipe scripts' environment, and into the vLLM Flash recipe's container through its `EXTRA_DOCKER_ARGS`. vLLM's
  anonymous usage reports (stats.vllm.ai) were on for the vLLM Flash Next, Laguna, Inkling and FP4 cards. None of
  the MiaAI-Lab recipes or the TensorFold builds they pin contacts a MiaAI host.

## 2.3.0

- **Qwen3.8 Flash Next on TensorFold v1.2.7.** The card follows its recipe's new build: 58.5 tok/s alone and 230.1
  across five on prose (51.9 / 206.8 on code), first tokens in less than half the time, prefill ≈2,300 tok/s. It reads
  images (data: URLs, up to 50 a request).
- **Longer windows on Flash Next: 512K and 1M.** TensorFold v1.2.7 has no YaRN, so those two windows run the recipe's
  long-context build — TensorFold db281878 with the INT4-AutoRound checkpoint and YaRN ×4, pinned to its
  `zig-int4-ar` branch — from its own checkout and container, under the same model ID. Options… installs it (~160 GB)
  while the serving model keeps serving. A catalog window can now name such a build (`variants`), and git install
  steps can pin a `branch` and `ref`.
- **Model options.** *Options…* on a card sets what the model starts with: its context window and on/off settings
  declared in the catalog (`contexts`, `switches`). A model that isn't serving keeps them for its next start; the
  serving one restarts with them as a job, and comes back as it was if it won't start. Flash Next (TensorFold) offers:
  - **256K or 128K**, or **512K / 1M** on the long-context build. 128K serves two chats and keeps ~28 GiB free, so
    Qwen-Image can draw beside it.
  - **Abliterated** (`ABLIT=1`, drowzeys's Keys house-qsa overlay; safety refusals removed). The overlay is gated: the
    Hugging Face token from Settings goes to the recipe only while this is on, and only an admin signed in to the page
    can turn it on.
  - **Video input** (experimental) and **PDF input**, and **thinking by default** on or off.
  The vLLM Flash Next card's 256K / 512K windows now come from the catalog the same way. OpenClaw is told the window
  a model really serves after a change, not its catalog default.
- **Update recipe…** in the Details of an installed recipe pulls its newest version and prepares it (for Flash Next:
  the v1.2.7 engine image, about an hour, the weights aren't downloaded again). The model keeps serving meanwhile.
- **Clearer pages.** Cards say what each model reads (*Images*, *Images & video*, *Images & PDFs*) instead of
  "Images & video" for every vision model, and show the options set differently from the default; *Now serving*
  says them too. The switch dialog names the window and options a model starts with. The Connect tab has an
  **Images** guide with a ready-to-paste Python and curl example for the model serving, and its Claude Code guide
  lists the models that speak the Anthropic API instead of naming two. Settings ▸ Hugging Face lists what needs a
  token, with a link to each gated repo's terms. The Users tab says who may change options.
- **Cancel a switch.** A switch or restart that is running has a Cancel button: it stops at the next safe point and
  brings back what was serving, as a failed switch does.
- **Measure speed** on the serving card times one reply again without a restart.
- **Users** shows each account's last sign-in.
- The demo, and the API tests with it, now start on Windows and macOS too (the certificate's host name no longer
  needs `os.uname`).
- API: `POST /api/settings {key, context?, switches?}`, `POST /api/swap/cancel`, `POST /api/measure`,
  `POST /api/models/install {key, variant}`; models in `/api/status` carry `contexts`, `switches`,
  `inputs` and `updatable`; `/api/connect` carries the serving model's `inputs`, `anthropic_models` and
  `vision_models`.

## 2.2.1

- **Inkling 2 Mini.** Thinking Machines' looped 26B MoE (3.4B active) in about 20 GB,
  multimodal: it takes images, so OpenClaw uses it as its image model too. It runs on vLLM's
  own Inkling build (arm64 image and checkpoint both pinned) with the vLLM recipe's DGX Spark
  settings: 262K context, reasoning and tool calling, DSpark drafts, half the Spark's memory.
  Installing, switching, the speed check, Storage and Delete all handle it like the other
  vLLM cards. A catalog entry's `template_kwargs` can now name the template's own way to
  switch thinking off (Inkling uses `reasoning_effort`, not `enable_thinking`).

## 2.2.0

- **Pictures & context** (Models tab). Qwen3.8 Flash Next's recipe can serve **256K** — its native window, with a
  smaller KV pool that leaves ~11 GiB more free, room for Qwen-Image next to it — or **512K** (YaRN, the recipe's own
  pool, no room for pictures). The window is a per-card choice kept in the state dir (`contexts` in `state.json`) and
  put into the card's env at load (`YARN`, `MAX_MODEL_LEN` / `YARN_MAX_MODEL_LEN`, `HOST_RESERVE_GIB`); the site config
  isn't touched. Changing it on the serving model restarts it as a job like a switch — steps, a log, and the old
  window back if the new one won't start; switching to 512K turns pictures off first.
- **Pictures on/off.** A switch for Qwen-Image (ComfyUI as the box user's `qwen-image.service`, started on demand by
  `~/.local/bin/qwen-image`): off writes `~/qwen-image/enabled.json` and stops ComfyUI at once, so its memory goes back
  to the model; on is refused while the model serves 512K. The panel shows each check (installed, switched on, the
  window, memory free against the 22 GiB a picture needs to start, ComfyUI loaded) and the last picture.
- **Activity and logs.** `activity.log` in the state dir records switches, context changes and the pictures switch;
  the panel shows it with the end of `qwen-image.service`'s journal.
- API (sessions and app tokens): `GET /api/pictures` (status, checks, `log`, `activity`), `POST /api/pictures
  {enabled}`, `POST /api/context {key, tokens}` (202 with a job when the model restarts; 200 when it isn't serving —
  saved for its next switch — or already serves that window), `GET /api/activity`. `GET /api/status` carries
  `pictures`, and each Flash Next model its `contexts`.
- `deploy/pictures/` keeps the box's picture setup: the `qwen-image` command, its units and the ComfyUI node that loads
  a GGUF text encoder for Qwen-Image 2.1.

## 2.1.2

- **Add from Hugging Face through an app connection.** An admin's app connection (the connection code Vision Server
  takes) may check a Hugging Face model and add it (`/api/hf/inspect`, `/api/hf/add`), so models can be added from
  Vision's Models page. It adds them with the recipe's own launch settings only: extra launch arguments and
  `trust_remote_code` stay with the admin signed in to this page, and app connections still can't set the Hugging Face
  token, delete models or touch storage.

## 2.1.1

- **Vision Server.** A box can replace OpenClaw with Vision Server (Vision's agent as a service, with real-time voice and
  the memory and skills brought over from OpenClaw). When OpenClaw's gateway unit is disabled — or `"enabled": false` is
  set in the site config's `"openclaw"` section — switching models no longer repoints OpenClaw or restarts its gateway
  (which started it again), and neither does a rollback; Vision Server follows the serving model by itself. The footer
  shows Vision Server's health (`"vision_port"`, default 8443) with a link to it, in place of the gateway's.
- **The site config can't be emptied by an install any more.** `deploy/install.sh` rendered
  `/etc/spark-swapper/models.json` with `sed`, which fails on the slashes in OpenClaw's path *after* the shell has
  truncated the file; the service then exited on every start. It is rendered with Python now, and a config an older
  install kept next to the app is carried over.

## 2.1.0

- **New recipes.** *Nemotron 3.5 Bolt* (NVIDIA's 74B-A9B in 23 GB on TensorFold's Zig engine,
  16 streams, images and video) and *Laguna S 2.1* (Poolside's 118B coding model on vLLM 0.25.1
  with DFlash drafts) join the DGX Spark models, from MiaAI-Lab's recipes. Two Hugging Face
  models can be installed and switched to with one button as well: *Qwen3.8 Flash Next on
  NVIDIA's FP4 checkpoint with vLLM* (the community b12x Spark image, sharing the checkpoint the
  TensorFold recipe already downloads) and *Ornith 1.5 122B* (EXL3 4-bit, ExLlamaV3 + TabbyAPI,
  built on the box — experimental).
- **Qwen3.8 Flash Next (TensorFold) is brought up to date** with its recipe: NVIDIA's FP4
  checkpoint on the new Zig engine (about 49.8 tok/s alone, 198 across 5, prefill ≈2,400 tok/s;
  it needs ~108 GiB free to start and ~160 GB of disk). The memory and disk figures, speeds and
  install notes in the catalog say so.
- **Add from Hugging Face.** Paste a model link on the Models tab (admin): Spark Swapper checks
  the repo, says whether the box can run it and how, downloads it into the shared Hugging Face
  cache (resumable, SHA-256 checked, the token never sent to the CDN) and creates a card.
  Safetensors repos run on vLLM, EXL3 on ExLlamaV3/TabbyAPI (DGX Spark), GGUF on llama.cpp
  (Strix Halo). A Hugging Face token for gated models goes on the Settings tab.
- **Storage tab.** Disk usage with the models' share, what each model takes (weights, engine
  image, recipe, caches), what deleting it really frees (weights and images that two models share
  are counted once and kept for the one that remains), and a list of leftovers nothing accounts
  for — old checkpoints, unused images, docker's build cache. Cards show their size on disk and
  the footer a disk meter.
- **Delete models.** Delete… on a model card or the Storage tab removes its container, weights,
  images, recipe, caches, measured speed and OpenClaw provider entry, after showing the plan.
  It refuses the model that is serving and removes nothing outside the box user's home, the
  Hugging Face cache and the Swapper's download folder.
- New model kind `docker` (a container made from the catalog entry's `docker_run`), install steps
  `hf_snapshot`, `docker_build` and `mkdirs`, shared `snippets`/`builds`/`profiles` in the
  catalog. The speed check no longer sends `chat_template_kwargs` to servers that reject it.

## 2.0.1

- **Connect Vision.** The Mac and Windows apps that connect with a connection code are
  now called Vision, and the Connect tab, its setup guide and the default name of a new
  app connection say so. Vision was previously called DSH: the section notes this for
  anyone whose app still says *Connect DSH*, app connections made under that name keep
  working, and links to the old `#dsh` section open the new one.
- An update also replaces an HTTPS front written by Vision for Windows's own Spark guide
  (as it already did for fronts that app wrote under its old name), so the front checks
  the API key.

## 2.0.0

- **AMD Strix Halo support.** Spark Swapper now runs on a Ryzen AI Max+ 395 box with
  128 GB as well as on a DGX Spark, and offers the models that fit each one. On a
  Strix Halo it installs Mesa's Vulkan driver, Unsloth's llama.cpp build (checksum-
  verified, with MTP drafts), and can raise the GPU memory limit; models run as
  systemd units with OpenClaw, the HTTPS front and model switching working as on
  the Spark.
- **New models.** Qwen3.8 27B and Qwen3.8 Flash Next on TensorFold, and Nemotron 3.5
  Lightning on a DGX Spark; Qwen3.8 27B (4-bit and 8-bit) and Qwen3.8 Flash Next on a
  Strix Halo. Every model card shows its context window and published speed, plus
  the speed measured on your box after each switch. Models install from their card.
- **Automatic updates.** Every Sunday the Swapper checks GitHub for a new release and
  installs it (checksum-verified, with automatic rollback if the new version doesn't
  start). Turn it off on the new Settings tab or with `SWAPPER_AUTO_UPDATE=0`.
- **Connect tab.** The API address, key and model with a test button; copy-paste setup
  for curl, Python, JavaScript, Continue, Cline / Roo / Kilo, Aider, OpenCode, Qwen
  Code, Claude Code and OpenClaw; certificate trust steps.
- **Connection codes for Vision.** Vision for Mac and Windows connect with one pasted code:
  API address and key, certificate fingerprint, and an app token for switching models.
  App connections can be revoked.
- **The HTTPS front checks the API key.** Provisioning ▸ HTTPS front now installs and
  configures nginx on :11443 itself, refusing requests without the key — needed for
  model servers that have no key of their own.
- The model catalog ships with the app (`catalog.json`), so updates bring new models
  to existing boxes; local overrides in `/etc/spark-swapper/models.json` still win, and
  boxes set up with 1.x pick up the new model titles instead of showing duplicates.
- Security: fresh installs get their own API key; models without a key of their own
  won't start behind a front that doesn't check it; llama-server runs unprivileged;
  release signatures (`swapper/release-signers`, `deploy/sign-release.sh`) can be
  required for updates; app connections end when their user's password changes;
  provisioning is admin-only; adding a user no longer signs the admin in as them.
