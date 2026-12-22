# Local model runtimes (verified on this PC)

Elvin Ace starts and stops these runtimes on demand as subprocesses. Everything below was measured on
2026-12-16 on the target PC: AMD Radeon RX 9060 XT 16 GB (RDNA4, gfx1200, 16,304 MiB), Intel i7-12700F
(8P + 4E cores), 48 GB RAM, Windows 11, llama.cpp `C:\llama\llama-server.exe` build 12427 (Vulkan), stable-diffusion.cpp
`sd-server` commit 3d0df00 (ROCm). Ports are the ones reserved for Elvin Ace; never use 8000/8001 (gateway),
8080 (gateway llama-server), 8777 (the app) or 18601 (ACE-Step).

| Runtime | Port | Verified | Needs the GPU handed over? | Ready check | Ready after | Speed | VRAM |
|---|---|---|---|---|---|---|---|
| Voice server: Chatterbox-Turbo TTS + Whisper large-v3-turbo STT | 14124 | yes | yes | `GET /health` | 30.5 s (38.7 s with `--preload-stt`) | TTS real-time factor 0.63-0.85; STT 0.6-1.5 s per clip, 109 s of audio in 5.4 s | 3.3 GB, 6.4 GB with Whisper |
| FLUX.2 [klein] **9B** (sd-server) | 18611 | yes | yes | `GET /sdapi/v1/sd-models` | 1.1 s (first render 20 s) | **6.2 s** per 1024x576 (4 steps) | 11.4 GB |
| FLUX.2 [klein] 4B (fallback, Apache-2.0) | 18611 | yes | yes | same | 1.2 s (first render 31 s) | 4.8 s per 1024x576 (6 steps) | 7.3 GB |
| Embeddings: **Qwen3-Embedding-8B** Q4_K_M (4096 dims) | 18091 | yes | no (`-ngl 18`), or CPU | `GET /health` | 3-6 s | GPU: query 309 ms (458 ms with a busy CPU), 500-token doc 692 ms; CPU: 0.47-0.51 s / 8.3-8.8 s | 3.0 GB |
| Embeddings, steady-latency alternative: Qwen3-Embedding-4B Q4_K_M (2560 dims) | 18091 | yes | no (`-ngl 99`), or CPU | `GET /health` | 2-4 s | GPU: query 37 ms, doc 173 ms; CPU: 306 ms / 5.2 s | 3.05 GB |
| Reranker: Qwen3-Reranker-0.6B Q8_0 | 18092 | yes | no, or CPU | `GET /health` | 1-2 s | GPU: 165 ms per 20 pairs; CPU: 4.1 s | 1.2 GB |
| GPU coder: Qwen3-Coder-30B-A3B UD-Q3_K_XL | 18083 | yes | yes | `GET /health` | 10-30 s | 88-97 tokens/s (short context), ~20 t/s at 4.4k tokens | 13.2 GB |
| Embedding fallback: EmbeddingGemma-300M Q8_0 | 18091 | yes | no (CPU) | `GET /health` | 1.6 s | query 15 ms, 500-token doc 310 ms | 0 |
| Docker Model Runner | 12434 | commands verified | - | `GET /engines/ps` | - | - | gemma3:12b took 6.6 GB when loaded |

All model files are on `M:` (`M:\ElvinAce\models\`, `M:\AgenticWebsiteCreator\models\`, `M:\ElvinAce\hf\`). Nothing
listens on anything but 127.0.0.1. Every runtime can be stopped by terminating its process (no state to save).

## GPU sharing: what the app has to know

* The card has 16,304 MiB. The LAN gateway (`%USERPROFILE%\Desktop\AI Server\gateway.py`, port 8000) keeps
  Gemma 3 12B loaded in its own llama-server on port 8080: **~10.1 GB** of VRAM (`--fit on`, 16k context), plus
  ~2.4 GB used by Windows (dwm) and ~0.4 GB by apps. In this normal "shared" state **~11.65 GB are used and
  ~4.65 GB free**. Only the embedding server and the 0.6B reranker are sized to live in that space.
* The voice server, FLUX and the GPU coder need the GPU handed over:
  `POST http://127.0.0.1:8000/control/gpu/release` `{"lease_s": 900, "by": "<who>"}` with
  `Authorization: Bearer <control_key>` (from `gateway-keys.json`; never log it), renewed every few minutes while
  working (900 s is the maximum lease), then `POST /control/gpu/restore` `{"by": "<who>"}` and poll `GET /status` until
  `gpu_handover.state == "running"` and the `this-pc` backend is `online` (30-60 s here; Gemma restarts).
  With the gateway released only ~1.6-2 GB are in use (Windows), so ~14 GB are available.
* **Windows does not refuse VRAM, it pages.** A process that allocates more than is free does not fail: WDDM moves
  other processes' memory (here: the gateway's Gemma) to system RAM, which makes them slow until they are used
  again. Example: the 8B embedder with `--fit on` took 4.8 GB next to Gemma and 2.2 GB of Gemma ended up in shared
  system memory. So for anything that runs next to Gemma, pass an explicit `-ngl` that was measured to fit (as below)
  and do not rely on llama.cpp's `--fit` (it overestimated the free VRAM here). Check
  `\GPU Adapter Memory(*)\Shared Usage` / `\GPU Process Memory(pid_*)\Shared Usage` (Windows performance counters)
  if in doubt; normal is ~0.3-0.4 GB on the adapter.
* **Docker Model Runner can grab the freed VRAM.** During a hand-over the running app sent a request to DMR's
  `gemma3:12b`; DMR loaded it with `-ngl 999` and took **6.6 GB of VRAM** (although its backend is labelled
  `v1.0.0-cpu`). When the gateway was restored, its `--fit on` Gemma found only ~5 GB free and came back mostly on
  the CPU (5.3 GB on the GPU instead of 10.1 GB). Fix used here: `docker model unload <model>` and release + restore
  the gateway once more. **Recommendation:** `POST http://127.0.0.1:12434/engines/unload {"all": true}` before
  restoring the gateway, and keep DMR requests away from the hand-over window.
* The PyTorch-ROCm voice server does not show up in the per-process GPU counters (it reads 0); use the adapter
  totals (`\GPU Adapter Memory(*)\Dedicated Usage`) or its `/health`. llama-server and sd-server are counted
  normally (sd-server only after its first render, because it loads lazily).
* The ROCm PyTorch build in the voice venv has a slow CPU BLAS (`BLAS_INFO=open`, ~34 GFLOPS fp32 measured), so the
  voice server is a GPU-only runtime in practice.

## 1. Voice server: Chatterbox-Turbo TTS + Whisper large-v3-turbo STT

Verified: **yes** (GPU, end to end: register voice -> speak -> transcribe back, plus WebM/MP3/Ogg/long audio).

Script: `scripts/voice_server.py` (adapted from NEURONYX `voiceclone_server.py`; same API, bearer-key security,
sentence chunking and MIOpen workaround, plus speech-to-text). Python: the NEURONYX voice venv
(`M:\NEURONYX\voiceclone\.venv`: Python 3.13, torch 2.11 ROCm 7.13, chatterbox-tts 0.1.7, transformers 5.2,
librosa 0.11, soundfile 0.14 / libsndfile 1.2.2). Nothing else needs to be installed; **no ffmpeg** is needed
(WebM/Opus from browsers is re-wrapped to Ogg in pure Python and decoded by libsndfile).

Launch (argv; cwd does not matter):

```json
["M:\\NEURONYX\\voiceclone\\.venv\\Scripts\\python.exe", "-I",
 "<Elvin Ace folder>\\scripts\\voice_server.py",
 "--parent-pid", "<pid of the Elvin Ace process>"]
```

Optional flags: `--preload-stt` (load Whisper at start-up instead of on the first transcription; +8 s start, no
+4-6 s on the first `/transcribe`), `--stt-device auto|cuda|cpu`, `--device auto|cuda|cpu` (Chatterbox),
`--model turbo|standard`, `--max-audio-seconds 1800`, `--hf-home <dir>`, `--miopen`, `--fake` (tones and
placeholder transcripts, no models: for the app's tests). `--parent-pid` makes the server exit when the app dies.

Environment (a flag wins over its variable):

| Variable | Value used here | Meaning |
|---|---|---|
| `ELVIN_VOICE_KEY` | random per start (e.g. `secrets.token_urlsafe(24)`) | bearer key: every route but `/health` needs `Authorization: Bearer <key>` (401 otherwise); unset = no auth (a warning is logged) |
| `ELVIN_VOICE_HOME` | `M:\ElvinAce\voices` | the voice library: one `<name>.wav` per voice (a `.tmp\` sub-folder briefly holds one-off uploads) |
| `ELVIN_VOICE_MODEL` | `turbo` (default) | `turbo` = Chatterbox-Turbo (English, fast); `standard` = Chatterbox (exaggeration/CFG) |
| `ELVIN_VOICE_PORT` | `14124` (default) | listens on 127.0.0.1 only |
| `HF_HOME` | unset -> `M:\ElvinAce\hf` (the `hf` folder next to the library) | model cache |

Model files (in `M:\ElvinAce\hf\hub`, nothing is downloaded at start):
`models--ResembleAI--chatterbox-turbo` (copied from the NEURONYX cache: `t3_turbo_v1.safetensors`,
`s3gen_meanflow.safetensors`, `ve.safetensors`, `conds.pt`, tokenizer files; 3.8 GB) and
`models--openai--whisper-large-v3-turbo` (`model.safetensors` 1.6 GB + tokenizer/config files). The `standard`
model is not in this cache (it would be downloaded on first start, ~3 GB); the NEURONYX cache has it: start with
`--hf-home M:\NEURONYX\voiceclone\hf` to use that one (not re-tested here). Voice library: `M:\ElvinAce\voices`
(holds `nyx-char-2.wav`, registered from `M:\NEURONYX\voiceclone\voices` during the test).

Ready check: `GET http://127.0.0.1:14124/health` -> 200 `{"status": "healthy", "server": "elvin-voice",
"device": "cuda", "model": "turbo", "gpu": "AMD Radeon RX 9060 XT", "vram_allocated_gb": ..., "stt": {"model":
"openai/whisper-large-v3-turbo", "loaded": false|true, "device": "cuda"|null, "load_seconds": ...}}`. The port only
opens after Chatterbox is loaded and warmed up, so poll for up to ~2 minutes.

API:

* `GET /voices` -> `{"voices": [{"name": ...}], "count": n}`
* `POST /voices` multipart `voice_name` (a-z 0-9 - _, max 64) + `voice_file` (WAV 2-60 s; **Turbo needs > 5 s**)
  -> 201. Re-posting a name replaces it.
* `DELETE /voices/{name}`
* `POST /v1/audio/speech` JSON `{"input": "...", "voice": "<name>", "temperature": 0.8}` (max 4000 chars;
  `exaggeration` / `cfg_weight` only affect `standard`) -> `audio/wav` (24 kHz mono 16-bit). Unknown voice -> 404.
* `POST /v1/audio/speech/upload` multipart `input` + `voice_file` (one-off voice, not stored) -> WAV
* `POST /transcribe` multipart `file` (WAV, WebM/Opus as recorded by browsers, Ogg Opus/Vorbis, MP3, FLAC;
  <= 25 MB; at most 30 min) + optional `language` (`en`, `English`, `en-US`, ...; empty = auto-detect) ->
  `{"text": "...", "language": "en", "duration": 6.47}`. The container is detected from the bytes, not the file
  name. Errors: 413 too big / too long, 415 unknown container (e.g. MP4/AAC from Safari: record WAV or WebM there),
  422 undecodable / unknown language. Digital silence returns `"text": ""`. Audio longer than 30 s is transcribed
  window after window (Whisper long-form). A WebM cut off mid-recording is decoded up to the last complete block.
* `POST /v1/audio/transcriptions` - the same handler under the OpenAI path (`model` etc. are ignored).

Measured (GPU, gateway released, `turbo`):

| Step | Result |
|---|---|
| start -> `/health` 200 | **30.5 s** (Chatterbox load 14.7 s + warm-up 14.1 s); 38.7 s with `--preload-stt` (Whisper 6.0 s) |
| VRAM after start | +3.3 GB on the adapter (torch allocated 2.72 GB) |
| register a 6.5 s voice | 3.4 s |
| speak 106 chars (5.5 s of audio) | 4.7 s first, 3.7 s warm (real-time factor 0.70-0.85) |
| speak 270 chars, 3 sentences (16.6 s of audio) | 10.5 s (RTF 0.63) |
| first transcription (lazy Whisper load 4.3 s) | 5.6 s |
| transcribe 5.5 s / 6.5 s / 16.6 s of audio (warm) | 0.56 s / 1.1-1.3 s / 1.5 s |
| transcribe 36 s / 109 s of audio (long-form) | 2.3-3.0 s / 5.4-6.3 s (language auto-detected: `en`) |
| VRAM with Chatterbox + Whisper after use | +6.4 GB on the adapter (torch allocated 4.47 GB, reserved 5.53 GB) |
| round trip quality | TTS -> Whisper: WER 0.0 (270 chars) and 0.105 ("ten thirty" came back as "10.30") |
| containers | Chrome MediaRecorder WebM/Opus, MP3, Ogg Opus and WAV of the same sample gave identical text |

Limitations:

* Chatterbox-Turbo speaks **English only**; `standard` is needed for exaggeration/CFG control.
* Voice samples for Turbo must be longer than 5 s (422 otherwise).
* MIOpen is switched off on ROCm (its LSTM fails on Windows, its kernels compile for minutes); PyTorch's own kernels
  are used. PyTorch's SDPA warns that the AOTriton flash/mem-efficient kernels are "experimental" on this GPU and
  falls back to the math kernels (correct, a bit slower).
* CPU fallback: Whisper on the CPU in this venv is impractical (OpenBLAS ~34 GFLOPS fp32; a 1 s warm-up did not
  finish in minutes). Treat the voice server as GPU-only: stop it while FLUX / ACE-Step have the GPU. If the GPU
  self-test at Whisper load fails, the server falls back to the CPU (slow) instead of failing.
* One model call at a time (TTS and STT share one lock), so a long TTS request delays a transcription.
* Generated speech carries Chatterbox's Perth watermark. Speech text and transcripts are never logged.

## 2. FLUX image generation (stable-diffusion.cpp sd-server, ROCm)

Verified: **FLUX.2 [klein] 9B yes** (the largest klein; recommended), **klein 4B yes** (fallback).

Working directory `M:\AgenticWebsiteCreator\runtime\sd-rocm`, and prepend
`M:\AgenticWebsiteCreator\runtime\sd-rocm;M:\AgenticWebsiteCreator\runtime\rocm-libs\_rocm_sdk_libraries\bin`
to `PATH` (exit code 0xC0000135 = a ROCm DLL was not found).

FLUX.2 [klein] 9B (needs the GPU handed over):

```json
["M:\\AgenticWebsiteCreator\\runtime\\sd-rocm\\sd-server.exe",
 "--diffusion-model", "M:\\ElvinAce\\models\\flux-2-klein-9b-Q4_K_M.gguf",
 "--llm", "M:\\ElvinAce\\models\\Qwen3-8B-Q4_K_M.gguf",
 "--vae", "M:\\AgenticWebsiteCreator\\models\\flux2-vae.safetensors",
 "--listen-ip", "127.0.0.1", "--listen-port", "18611", "--api-key", "<random key>",
 "--max-pending-jobs", "8", "--steps", "4", "--cfg-scale", "1.0", "--sampling-method", "euler",
 "--log-level", "warn"]
```

FLUX.2 [klein] 4B: the same with `--diffusion-model M:\AgenticWebsiteCreator\models\flux-2-klein-4b-Q4_K_M.gguf`,
`--llm M:\AgenticWebsiteCreator\models\Qwen3-4B-Q4_K_M.gguf` and `--steps 6` (NEURONYX's setting).

Files: `flux-2-klein-9b-Q4_K_M.gguf` (5.67 GB, `unsloth/FLUX.2-klein-9B-GGUF`) and its text encoder
`Qwen3-8B-Q4_K_M.gguf` (5.03 GB, `unsloth/Qwen3-8B-GGUF`; the 9B needs Qwen3-8B, the 4B needs Qwen3-4B), both
sha256-checked against Hugging Face, plus the shared `flux2-vae.safetensors`.

**License:** FLUX.2 [klein] 9B is under the **FLUX Non-Commercial License** (the 4B is Apache-2.0). Fine for this
personal, local setup; if Elvin Ace is ever used commercially, switch to the 4B.

Ready check: `GET http://127.0.0.1:18611/sdapi/v1/sd-models` with `Authorization: Bearer <key>` -> 200 (401
without the key). The port opens in ~1 s; **the weights are loaded lazily by the first render** (use a long
timeout for it).

Render: `POST /sdapi/v1/txt2img` JSON `{"prompt", "negative_prompt", "width": 1024, "height": 576, "steps": 4,
"cfg_scale": 1.0, "seed", "batch_size": 1, "sampler_name": "euler"}` -> `{"images": ["<base64 PNG>"]}`.

| Model | First 1024x576 render | Next renders | VRAM (adapter, process) |
|---|---|---|---|
| klein 9B, 4 steps | 20.0 s (weights read 6.2 s, first text encoding 2.0 s, sampling 10.9 s, VAE 5.7 s) | **6.2 s** (text 0.3 s, sampling 5.0 s, VAE 0.8 s) | ~11.4 GB |
| klein 4B, 6 steps | 30.7 s (weights read 11.7 s from a cold disk cache, first text encoding 12.2 s) | **4.8 s** | ~7.3 GB |

Both produced clean, detailed images (checked visually). Neither fits next to the gateway's Gemma.

## 3. Embeddings and reranking (llama.cpp, port 18091 / 18092)

### Embeddings: Qwen3-Embedding (official `Qwen/Qwen3-Embedding-*-GGUF`)

Verified: **yes** (4B and 8B, GPU next to the gateway's Gemma and CPU-only; the retrieval sanity check passed for
every configuration).

**Recommended: Qwen3-Embedding-8B Q4_K_M** - the largest model that meets "query < 400 ms and 500-token document
< 2 s on the GPU while Gemma stays loaded". GPU (shared with Gemma):

```json
["C:\\llama\\llama-server.exe", "-m", "M:\\ElvinAce\\models\\Qwen3-Embedding-8B-Q4_K_M.gguf",
 "--embeddings", "--pooling", "last", "--host", "127.0.0.1", "--port", "18091",
 "-ngl", "18", "-c", "2048", "-ub", "2048", "-b", "2048", "--no-webui", "--api-key", "<key>"]
```

CPU-only (while the GPU is handed to FLUX / ACE-Step / the voice server), the **same model file** so stored
vectors stay valid:

```json
["C:\\llama\\llama-server.exe", "-m", "M:\\ElvinAce\\models\\Qwen3-Embedding-8B-Q4_K_M.gguf",
 "--embeddings", "--pooling", "last", "--host", "127.0.0.1", "--port", "18091",
 "--device", "none", "-c", "2048", "-ub", "2048", "-b", "2048", "--no-webui", "--api-key", "<key>"]
```

GPU and CPU mode of the same file give interchangeable vectors (cosine 0.998 between a GPU `-ngl 18` and a CPU
vector of the same document and of the same query); a different file is not interchangeable (8B Q8_0 vs 8B
Q4_K_M: cosine 0.983-0.987), so pick one GGUF and keep it.

**Caveat - CPU load:** with `-ngl 18` half of the layers run on the CPU for short inputs, so query latency depends
on what else the CPU is doing: 309 ms on a quiet PC, **458 ms** while other jobs kept the CPU ~55 % busy (one run
with `-ngl 22` under that load even reached 828 ms and 7.6 s per document because Windows also put part of its
buffers in shared memory). If steady low latency matters more than ~1.3 MTEB retrieval points (Qwen's numbers:
retrieval 70.88 for 8B vs 69.60 for 4B), use **Qwen3-Embedding-4B Q4_K_M fully on the GPU** instead
(`-m M:\ElvinAce\models\Qwen3-Embedding-4B-Q4_K_M.gguf ... -ngl 99 -c 2048 -ub 2048 -b 2048`: 37 ms per query,
173 ms per 500-token document, 3.05 GB, independent of CPU load; 2560 dims).

`-ngl 22` is a little faster for short queries on a quiet PC (272 ms) but needs 3.5 GB, which only fits if the
reranker is not on the GPU. `-c 2048` = longest single input 2048 tokens (chunk documents below that); `-ub` must be >= the longest
input. Ready check: `GET /health` -> 200 (503 while loading). Model file: `Qwen3-Embedding-8B-Q4_K_M.gguf`
(4.68 GB, sha256 checked). Also on disk: `Qwen3-Embedding-4B-Q4_K_M.gguf` (2.50 GB) and
`Qwen3-Embedding-8B-Q8_0.gguf` (8.05 GB; measured but not usable here - can be deleted).

How to call it (both sizes): `POST /v1/embeddings` `{"input": ["...", ...], "model": "qwen3-embedding"}` ->
`data[i].embedding`, already L2-normalised. Pooling is last-token (`--pooling last`, as in the official README);
the GGUF tokenizer appends `<|endoftext|>` automatically (checked with `/tokenize`), so do not add it yourself.
Queries get the instruction prefix, documents get **no** prefix:

```text
Instruct: Given a web search query, retrieve relevant passages that answer the query
Query: <the user's question>
```

Dimensions: **8B = 4096**, **4B = 2560** (EmbeddingGemma: 768). **pgvector cannot index that many**: HNSW and
IVFFlat indexes take at most 2,000 dimensions for `vector` and 4,000 for `halfvec`. Qwen3-Embedding is trained for
Matryoshka truncation, so keep the first N values and re-normalise (e.g. N = 1024, 1536 or 2000 with `vector`).
Checked here on CPU with 8 questions against 20 documents: the right document ranked first 8/8 at every size
(8B: 4096, 2000, 1536, 1024, 512 and 256 dims); the mean margin to the runner-up shrank only from 0.410 (4096) to
0.396 (1024) and 0.380 (256). Same picture for the 4B (0.428 at 2560, 0.423 at 1024). Changing the model or the
dimension means re-embedding all stored documents.

Measured with Gemma 3 12B loaded by the gateway - the normal shared state with ~4.65 GiB free.
"query" = one 32-token input (instruction + ~20-token question), "batch 16" = 16 such queries in one request,
"doc" = one 501-token document. Medians of 3-7 warm calls. Sanity check: 3 documents (Eiffel Tower,
photosynthesis, Python) and 3 questions; the right document ranked first each time (cosine e.g. 0.71 / 0.58 /
0.66 vs <= 0.23 for the others, 4B).

| Model, flags | VRAM (process) | query | batch 16 | 500-token doc | Verdict |
|---|---|---|---|---|---|
| 4B Q4_K_M, `-ngl 99 -c 2048 -ub 2048 -b 2048` | 3.05 GB | **37 ms** | 441 ms | **173 ms** | fits completely |
| 4B Q4_K_M, `-ngl 99 -c 4096 -ub 4096 -b 4096` | 3.0 GB + 0.85 GB spilled to shared RAM | 52 ms | 793 ms | 668 ms | compute buffer does not fit |
| 8B Q4_K_M, `--fit on` (auto layers) `-c 2048` | 4.8 GB | 82-218 ms | 1.16-1.24 s | 1.05-1.12 s | **no**: Windows paged 2.2 GB of the gateway's Gemma out to system RAM |
| 8B Q4_K_M, `-ngl 22 -c 2048 -ub 2048 -b 2048` | 3.5 GB | 272 ms | 1.57 s | 682 ms | fits alone (not together with the reranker) |
| 8B Q4_K_M, `-ngl 18 -c 2048 -ub 2048 -b 2048` | 3.0 GB | **309 ms** | 1.73 s | **692 ms** | **recommended**; fits next to the 0.6B reranker (3.0 + 1.2 GB of 4.65 GB) |
| same, repeated with the CPU ~55 % busy (other jobs) | 3.0 GB | 458 ms | 2.37 s | 876 ms | query over budget while the CPU is busy |
| 8B Q8_0, `-ngl 12 -c 2048 -ub 2048 -b 2048` (CPU ~55 % busy) | 2.9 GB + 0.7 GB spilled | 1.58 s | 7.5 s | 4.05 s | **no** |
| 8B Q8_0, `-ngl 14 -c 2048 -ub 2048 -b 2048` (CPU ~55 % busy) | 3.3 GB + 0.7 GB spilled | 1.39 s | 7.8 s | 4.07 s | **no** |

Q8_0 (the preferred quantization) does not work next to Gemma: at 8.05 GB only 12-14 of 36 layers fit into the
~3 GB budget, and the rest makes every call slow. The 4B Q8_0 (4.3 GB) was not downloaded: its weights alone fill
the whole free budget, and the 4B Q4_K_M already runs fully on the GPU.

Notes: with partial offload llama.cpp pushes large batches (the 500-token document) through the GPU even for the
CPU-resident layers, so documents stay fast while short queries pay for the CPU layers. Keep the default slot count:
`-np 16` split the 2048-token context into 256-token slots (the 500-token document was rejected) and was slower.

CPU only (`--device none`; another job kept the CPU 50-67 % busy during these runs, so an idle PC is somewhat
faster; `-t 8` was not faster than the default 12 threads):

| Model, flags | query | batch 16 | 500-token doc | load |
|---|---|---|---|---|
| 4B Q4_K_M, `-c 4096 -ub 4096` | 306 ms | 5.6 s | 5.2 s | 3.5 s |
| 8B Q4_K_M, `-c 4096 -ub 4096` | 468 ms | 8.7 s | 8.3 s | 3.6 s |
| 8B Q4_K_M, `-c 2048 -ub 2048` | 509 ms | 10.5 s | 8.8 s | 6.1 s |
| 8B Q8_0, `-c 2048 -ub 2048` (CPU ~90 % busy incl. this test) | 1.02 s | 18.4 s | 19.6 s | 2.1 s |

On the CPU the 8B Q4_K_M is usable for queries (~0.5 s) but slow for indexing (~9 s per 500-token chunk); if the
app must index large amounts while the GPU is handed over, queue the documents until the GPU is back. Q4_K_M is
also about twice as fast as Q8_0 on this CPU.

### Reranker: Qwen3-Reranker-0.6B (GGUF by ggml-org)

Verified: **yes** (GPU next to the gateway's Gemma, and CPU-only). Recommended size: **0.6B** (the 4B also works
but needs 3.2 GB, which does not fit next to the embedder, and takes 18 s per 20 pairs on the CPU).

```json
["C:\\llama\\llama-server.exe", "-m", "M:\\ElvinAce\\models\\qwen3-reranker-0.6b-q8_0.gguf", "--reranking",
 "--host", "127.0.0.1", "--port", "18092", "-ngl", "99", "-c", "4096", "-ub", "1024", "-b", "1024",
 "--no-webui", "--api-key", "<key>"]
```

CPU-only: replace `"-ngl", "99"` by `"--device", "none"`. Ready check: `GET /health` -> 200.
Request: `POST /v1/rerank` (also `/rerank`) `{"query": "...", "documents": ["...", ...], "top_n": 20}` ->
`{"results": [{"index": i, "relevance_score": s}, ...]}`. The GGUF carries the yes/no classifier head, the
`rank` pooling and the rerank prompt template, so the server formats query/document pairs itself (many community
Qwen3-Reranker GGUFs lack these and return garbage scores; the two used here work).

| Model, mode | 20 query-document pairs | VRAM |
|---|---|---|
| 0.6B Q8_0, GPU next to Gemma, `-c 4096 -ub 1024` | **165 ms** (first call 176 ms) | 1.18 GB |
| 0.6B Q8_0, GPU next to Gemma, `-c 8192 -ub 2048` | 171 ms | 1.70 GB |
| 0.6B Q8_0, CPU only, `-c 8192 -ub 2048` | 4.1 s (first 3.2 s) | 0 |
| 4B Q4_K_M (`Voodisss/Qwen3-Reranker-4B-GGUF-llama_cpp`), GPU next to Gemma, `-c 4096 -ub 1024` | 680 ms (first 931 ms) | 3.21 GB |
| 4B Q4_K_M, CPU only | 17.7 s (first 13.9 s) | 0 |

Sanity check: 3 questions x 20 documents; the right document ranked first every time (0.6B: score 0.97-0.999,
runner-up <= 0.001; 4B: 0.80-0.998). On the CPU rerank fewer candidates (or skip reranking).

### Fallback: EmbeddingGemma-300M (CPU)

Verified: **yes** (kept only as the fallback / low-resource option; the running app currently uses it).

```json
["C:\\llama\\llama-server.exe", "-m", "M:\\AgenticWebsiteCreator\\models\\embeddinggemma-300M-Q8_0.gguf",
 "--embeddings", "--device", "none", "--host", "127.0.0.1", "--port", "18091", "-c", "2048", "-ub", "2048",
 "--no-webui", "--api-key", "<key>"]
```

768 dims, mean pooling from the GGUF (do not pass `--pooling`), vectors L2-normalised. Prompts:
`task: search result | query: <q>` / `title: <title or none> | text: <doc>` (as in `app/services/embeddings.py`).
CPU-only: query (20 tokens) **15 ms**, batch of 16 queries **245 ms**, 500-token document **310 ms**, 6 MB VRAM
(Vulkan instance only), load 1.6 s; retrieval sanity check passed.

## 4. Docker Model Runner (DMR)

DMR serves `docker.io/ai/gemma3:12b-q4_K_M` and `docker.io/ai/qwen3-coder:30B-A3B-UD-Q4_K_XL` at
`http://127.0.0.1:12434/engines/v1` (OpenAI API; also `/engines/llama.cpp/v1`). Models load on the first request
and unload after ~5 minutes idle. Verified commands (no new models were pulled):

| Purpose | CLI | REST (no auth, 127.0.0.1:12434) |
|---|---|---|
| list loaded models | `docker model ps` | `GET /engines/ps` -> `[{"backend_name": "llama.cpp", "model_name": "docker.io/ai/gemma3:12b-q4_K_M", "mode": "completion", "last_used": "..."}]` (`[]` when none) |
| unload one model | `docker model unload docker.io/ai/gemma3:12b-q4_K_M` -> `Unloaded 1 model(s).` | `POST /engines/unload` `{"models": ["docker.io/ai/gemma3:12b-q4_K_M"]}` -> `{"unloaded_runners": 1}` |
| unload all | `docker model unload --all` | `POST /engines/unload` `{"all": true}` -> `{"unloaded_runners": n}` |
| models on disk | `docker model ls` | `GET /models`, `GET /engines/v1/models` |
| backend status / disk use | `docker model status` | `GET /engines/status`, `GET /engines/df` |

`/ps` and `/engines` are 404. Unloading a model that is not loaded returns 200 `{"unloaded_runners": 0}`.
DMR's llama.cpp put gemma3:12b on the GPU (6.6 GB VRAM, `-ngl 999`), so DMR requests compete with the gateway and
the runtimes above for VRAM (see "GPU sharing").

## 5. GPU Qwen3-Coder-30B-A3B (coding, port 18083)

Verified: **yes** (only with the gateway GPU released: the weights alone need ~13 GB of VRAM).

```json
["C:\\llama\\llama-server.exe", "-m",
 "M:\\AgenticWebsiteCreator\\models\\Qwen3-Coder-30B-A3B-Instruct-UD-Q3_K_XL.gguf",
 "--host", "127.0.0.1", "--port", "18083", "-ngl", "99", "-c", "16384", "--jinja", "--no-webui",
 "--api-key", "<key>"]
```

Ready check: `GET /health` -> 200 (503 while loading). OpenAI API at `http://127.0.0.1:18083/v1`.

| Measure | `-ngl 99` (recommended) | `--fit on` (no `-ngl`) |
|---|---|---|
| load | 29.8 s cold, ~10 s when the file is in the OS cache | 11.7 s |
| short coding prompt (52 tokens in, ~390 out) | **88-97 tokens/s** generation, 4.0-4.6 s total | 81-87 tokens/s |
| 4.4k-token prompt | prompt 1600 tokens/s; generation then **~20 tokens/s** | prompt 1574 tokens/s; generation 19 tokens/s |
| VRAM | 13.2 GB (process), 15.15 GB on the adapter, +1.5 GB in shared system memory | 12.9 GB |

Notes: with `-ngl 99` the `--fit on` flag has no effect (log: "n_gpu_layers already set by user to 99, abort"),
so it is left out. Both variants log "Flash Attention over K/V rows ... assigned to device CPU ... set to
disabled": the K/V cache does not fit next to the 13.2 GB of weights (it lands in shared system memory), so
generation slows down as the context grows (~20 t/s at 4.4k tokens). `-fa on` changed nothing; `--n-cpu-moe 6` made
it slower overall (58 t/s) and Windows started paging the process. Fast for short and medium prompts; expect
~20 tokens/s once several thousand tokens of context are in use.

## How these numbers were taken

Every GPU step followed the shared protocol: create `M:\ElvinAce\gpu.lock` exclusively (it was held by the
ACE-Step setup for a while and waited for), release the gateway GPU for the hand-over tests (lease renewed every
3 min), stop the test process, restore the gateway, confirm `GET /status` shows `running` + `online`, delete the
lock. Tests "next to Gemma" held the lock but did **not** release the gateway. Test servers used spare ports
(18191 / 18192) because the running app already held 18091 with EmbeddingGemma; the argv above use the reserved
ports. VRAM figures come from the Windows GPU performance counters (adapter totals; per-process where available)
and the voice server's own `/health`. No runtime was left running.
