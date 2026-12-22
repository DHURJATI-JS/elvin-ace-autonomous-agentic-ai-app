# ACE-Step 1.5 - local music generation

Elvin Ace generates music with [ACE-Step 1.5](https://github.com/ACE-Step/ACE-Step-1.5) (MIT), run locally as a REST
API on this PC's AMD Radeon RX 9060 XT (16 GB, RDNA4 / gfx1200) through AMD's ROCm build of PyTorch for Windows.

| | |
|---|---|
| URL | `http://127.0.0.1:18601` (port 8001, ACE-Step's default, belongs to the LLM gateway) |
| Auth | `Authorization: Bearer <key>`; key in `M:\ElvinAce\acestep\api_key.txt`, passed to the server as `ACESTEP_API_KEY` |
| Models | DiT `acestep-v15-xl-turbo` (XL, the largest ACE-Step DiT; kept on the GPU) + 5 Hz LM `acestep-5Hz-lm-0.6B` |
| Install | `scripts\setup_acestep.ps1` (idempotent) |
| Start | `scripts\start_acestep.ps1`, or Elvin Ace on demand (`ACESTEP_LAUNCH`) |

**Status (tested 2026-12-16): working.** 30 s clips through `/release_task` -> `/query_result` -> `/v1/audio`:
24 s with lyrics and LM "thinking" (warm server), 10 s DiT-only, 71 s for the first request after a start
(warm-up). A full 3-minute song took 8.8 min, measured while Gemma's llama-server and Docker's model runner also
held GPU memory (ACE-Step spilled into shared memory); with the GPU really free it should be much faster (not
measured). The server is ready about 55-90 s after launch. The 4B LM was tried first and
works on the GPU, but not within this PC's system RAM - see "Why these models".

## What is installed

| Item | Value |
|---|---|
| Install dir | `M:\ElvinAce\acestep` (C: has too little space: nothing of this lives there) |
| Checkout | `M:\ElvinAce\acestep\ACE-Step-1.5`, commit `2e59c9d00d62` (2026-12-14), package `ace-step 1.5.0`, installed editable |
| Python | `M:\ElvinAce\acestep\.venv\Scripts\python.exe` - CPython 3.12.15 (ACE-Step needs 3.11-3.12), made by uv 0.13.5. Outside the checkout on purpose: `uv run` / `uv sync` inside the checkout would install the CUDA torch pinned in ACE-Step's `pyproject.toml` |
| torch | `torch 2.11.0+rocm7.13.0a20260416` (HIP 7.2.0), `torchaudio 2.11.0+rocm7.13.0a20260416`, `torchvision 0.26.0+rocm7.13.0a20260416` from `https://rocm.nightlies.amd.com/v2/gfx120X-all/` - the same build as the working voice-clone venv (`M:\NEURONYX\voiceclone`), pinned in `M:\ElvinAce\acestep\constraints.txt` |
| Other packages | ACE-Step's `uv.lock` versions (exported to `requirements-locked.txt`, filtered to `requirements-rocm-win.txt`): transformers 4.57.6, diffusers 0.37.1, accelerate 1.12.0, huggingface-hub 0.36.0, numpy 2.3.5, fastapi 0.128.0, uvicorn 0.40.0, soundfile 0.13.1, vector-quantize-pytorch 1.27.20, peft 0.18.1, gradio 6.2.0 (unused by the API) |
| Left out | torchcodec, torchao, triton, flash-attn, nano-vllm: CUDA-only. Consequences: soundfile audio I/O, no INT8 quantization, no `torch.compile`, LM on the PyTorch (`pt`) backend, SDPA attention |
| ffmpeg | `M:\ElvinAce\acestep\bin\ffmpeg.exe` (from imageio-ffmpeg 0.8.2) - ACE-Step shells out to `ffmpeg` for mp3; the launcher puts it on PATH |
| Weights | `M:\ElvinAce\hf\acestep-checkpoints` (~40 GB, SHA-256 checked against Hugging Face), linked as `ACE-Step-1.5\checkpoints` (junction) so every ACE-Step code path finds them |
| HF cache | `HF_HOME=M:\ElvinAce\hf` |
| Launcher | `M:\ElvinAce\acestep\launch_acestep_api.py` - written by the setup script; sets the tested defaults, applies the workarounds below and starts ACE-Step's own API CLI (`acestep.api.server_cli`) in one process |
| Generated audio | `M:\ElvinAce\acestep\tmp\api_audio\` (`ACESTEP_TMPDIR`); ACE-Step does not delete these files: clean up after downloading |
| Other folders | `miopen\` (MIOpen kernel cache), `logs\` (start script `-Background`), `samples\` (test clips + JSON reports), `uv-cache\`, `tmp\` |

### Models

| Model | Role | Size on disk | Memory while used | Status |
|---|---|---|---|---|
| `acestep-v15-xl-turbo` | DiT decoder - XL (4B-class decoder, ~5B params incl. condition encoder), turbo = 8 steps, no CFG | 19.95 GB (fp32 shards) | ~10 GB VRAM (bf16), stays on the GPU | **default** |
| `acestep-5Hz-lm-0.6B` | 5 Hz LM (Qwen3-0.6B based): CoT metadata/caption, audio codes ("thinking"), sample/format modes | 1.33 GB | ~1.3 GB, on the GPU only while it runs | **default** |
| `vae` | audio VAE (decoder to 48 kHz stereo) | 0.34 GB | small | main bundle |
| `Qwen3-Embedding-0.6B` | text encoder | 1.19 GB | ~1.2 GB | main bundle |
| `acestep-v15-turbo` | 2B turbo DiT | 4.79 GB | ~4.7 GB | main bundle; fallback |
| `acestep-5Hz-lm-1.7B` | 1.7B LM | 3.71 GB | ~3.4 GB | main bundle; fallback (with the 2B DiT) |
| `acestep-5Hz-lm-4B` | 4B LM (Qwen3-4B based, "strong" composition) | 8.43 GB | ~8.4 GB | downloaded, not usable here (RAM) |

(Main bundle = `ACE-Step/Ace-Step1.5`. The Hugging Face organisation is now `ACE-Music`; `ACE-Step/...` redirects.)

### Why these models

The goal was the largest models that run on this 16 GB card with the GPU handed over. What was tried:

1. **XL turbo DiT + 4B LM (the largest of both) - fits the GPU, not the system RAM.** The two cannot share 16 GB
   (~10 + ~8.4 GB weights, plus ~2.3 GB for the Windows desktop), so they must take turns on the GPU and wait in
   system RAM (`ACESTEP_OFFLOAD_DIT_TO_CPU=true`). GPU side fine: peak 11.7 GB for the process. RAM side: 26 GB of
   private memory at rest, and every first move of a model to the GPU and back left its old CPU copy charged, so
   one 30 s generation climbed to 45-47 GB on this 48 GB PC (which also runs WSL, Docker's model runner and
   llama-server). Run 1 crashed (access violation while offloading the DiT, free RAM 0, C: pagefile grown from 37 to
   44 GB); run 2, after the RAM fixes below, was stopped by a watchdog at 0.7 GB free RAM. Not usable here; it
   would need ~64 GB of RAM (and nothing else running).
2. **XL turbo kept on the GPU + 0.6B LM - chosen.** Only the small models move between RAM and GPU, so RAM stays at
   7-12 GB, and the GPU peak is 12.8 GB. The 1.7B LM does not fit next to the resident XL DiT (~14.5 GB for the
   process plus ~2.3 GB desktop > 16 GB); the 0.6B does. This keeps the largest DiT (audio quality) and a working LM
   ("thinking", CoT metadata, sample/format modes).
3. Fallback, tested: 2B turbo DiT + 1.7B LM (ACE-Step's own 16 GB recommendation):
   `scripts\start_acestep.ps1 -DitModel acestep-v15-turbo -LmModel acestep-5Hz-lm-1.7B`.

`acestep-v15-xl-sft` / `-xl-base` are XL-sized too but need 50 steps with CFG (~12x the DiT work of turbo) and are
rated no better than XL turbo by ACE-Step ("very high" quality for both); not downloaded
(`setup_acestep.ps1 -ExtraModels acestep-v15-xl-sft` + `-DitModel` / `ACESTEP_CONFIG_PATH` to try one).

## Launch

Elvin Ace settings (`.env`):

```
ACESTEP_URL=http://127.0.0.1:18601
ACESTEP_LAUNCH=["M:\\ElvinAce\\acestep\\.venv\\Scripts\\python.exe","M:\\ElvinAce\\acestep\\launch_acestep_api.py","--host","127.0.0.1","--port","18601"]
ACESTEP_CWD=M:\ElvinAce\acestep\ACE-Step-1.5
ACESTEP_API_KEY=<contents of M:\ElvinAce\acestep\api_key.txt>
```

The only environment variable the server needs is `ACESTEP_API_KEY` (if it is missing the launcher reads
`api_key.txt` next to itself, or the file named by `ACESTEP_API_KEY_FILE`; with no key at all it exits with code 2).
Everything else is a default inside the launcher; an environment variable of the same name wins:

| Variable | Launcher default | Why |
|---|---|---|
| `ACESTEP_CONFIG_PATH` | `acestep-v15-xl-turbo` | DiT model |
| `ACESTEP_LM_MODEL_PATH` | `acestep-5Hz-lm-0.6B` | LM model |
| `ACESTEP_INIT_LLM` | `true` | load the LM |
| `ACESTEP_NO_INIT` | `false` | load the models at startup: the port opens only when they are ready, and the LM is never lazy-loaded with a request's `lm_backend` (its default `vllm` does not exist here) and without offload |
| `ACESTEP_LM_BACKEND` | `pt` | nano-vllm needs CUDA + Triton |
| `ACESTEP_ROCM_DTYPE` | `bfloat16` | ACE-Step runs ROCm in float32 by default: the XL DiT alone would need ~20 GB |
| `ACESTEP_OFFLOAD_TO_CPU` / `ACESTEP_OFFLOAD_DIT_TO_CPU` / `ACESTEP_LM_OFFLOAD_TO_CPU` | `true` / `false` / `true` | the DiT stays on the GPU; LM, text encoder and VAE wait in RAM between uses |
| `ACESTEP_FORCE_LM_MODEL` | `true` | ACE-Step's 16 GB tier would silently replace a 4B LM with the 1.7B; the launcher keeps the configured LM (only matters if you set the 4B) |
| `ACESTEP_LM_LOAD_DTYPE` | `auto` | ACE-Step's PyTorch LM loader passes no dtype, so transformers builds the LM in float32 (4B: ~17 GB) before ACE-Step casts it to bfloat16; `auto` loads it as stored (bfloat16). `false` = ACE-Step's behaviour |
| `MIMALLOC_PURGE_DELAY` / `MIMALLOC_PURGE_DECOMMITS` | `0` / `1` | torch's CPU allocator on Windows (mimalloc) otherwise keeps freed memory committed (measured: 8.4 GB kept after loading and freeing the 1.7B LM; 1.6 GB with these) |
| `ACESTEP_MIOPEN` | `true` | `false` = `torch.backends.cudnn.enabled=False` (PyTorch's own conv kernels instead of MIOpen); not needed so far |
| `ACESTEP_COMPILE_MODEL` / `TORCH_COMPILE_BACKEND` | `false` / `eager` | no Triton on ROCm Windows |
| `MIOPEN_FIND_MODE` | `FAST` | otherwise the first VAE decode benchmarks every convolution for minutes |
| `MIOPEN_USER_DB_PATH`, `MIOPEN_CUSTOM_CACHE_DIR` | `<install>\miopen` | kernel cache off C: |
| `HF_HOME` | `M:\ElvinAce\hf` | downloads and caches off C: |
| `ACESTEP_TMPDIR` | `<install>\tmp` | generated audio + temp files (ACE-Step also points TEMP/TMP there) |
| `ACESTEP_DOWNLOAD_SOURCE` | `huggingface` | skips ACE-Step's Google reachability probe |
| `ACESTEP_PROJECT_ROOT`, cwd | the checkout | ACE-Step resolves `checkpoints` from it |
| `TOKENIZERS_PARALLELISM` | `false` | |
| `ACESTEP_LOG_FILE` | (unset) | when set, the launcher appends all stdout/stderr to this file |
| `HSA_OVERRIDE_GFX_VERSION` | **not set** | ACE-Step's ROCm docs/launchers set `11.0.0` (RDNA3); on RDNA4 with the gfx120X build that breaks the GPU |

By hand: `scripts\start_acestep.ps1` (foreground, Ctrl+C stops it), `-Background` (hidden, log in
`M:\ElvinAce\acestep\logs\acestep-<time>.log`, waits until `/health` reports the models loaded), `-Stop`. Options:
`-DitModel`, `-LmModel`, `-NoLm`, `-Port`.

Stopping: kill the PID that was started. The venv `python.exe` is a small launcher that runs the real interpreter
as a child; killing the launcher also ends the child (checked), and the GPU memory is freed with the process.

Output: the server logs a lot (every `/query_result` poll). Send it to a file (`ACESTEP_LOG_FILE`, or redirect to a
file / DEVNULL) - never to a pipe nobody reads, which blocks the server once full. Do not let it inherit a pipe the
caller waits on either: `start_acestep.ps1 -Background` starts it without handle redirection for that reason (a
first version with `Start-Process -RedirectStandardOutput` kept its caller waiting until the server exited).

GPU: the server needs ~12-13 GB of VRAM (XL DiT resident). Release the gateway GPU first. Other GPU users count
too: the Windows desktop (dwm) holds ~2.3 GB; Docker's model runner (`com.docker.llama-server`, not managed by the
gateway) held 4.5 GB during the tests; and in the last test Gemma's llama-server (restarted by the gateway with
`--fit on`) stayed resident despite the gateway reporting `released` (2.1 GB VRAM + 7.8 GB shared). ACE-Step still
worked (adapter at 15.5 of 15.9 GB, 1.8 GB of its memory spilled to shared memory) but long songs became slow. RAM:
~19-21 GB briefly while loading (the XL DiT is built in RAM, then moved to the GPU), 7-12 GB afterwards.

## Calling the API (what Elvin Ace needs)

Full reference: `M:\ElvinAce\acestep\ACE-Step-1.5\docs\en\API.md`. Responses are wrapped as
`{"data": ..., "code": 200, "error": null, "timestamp": ..., "extra": null}`.

1. `GET /health` (no key) - `data.models_initialized` / `data.llm_initialized` / `data.loaded_model` /
   `data.loaded_lm_model`. The port only opens after the models are loaded.
2. `POST /release_task` (JSON, Bearer key) - returns `data.task_id`. Useful fields: `prompt` (caption), `lyrics`
   (`"[Instrumental]"` or empty = instrumental; section tags like `[Verse]`, `[Chorus]`), `audio_duration` (10-600 s),
   **`batch_size: 1`** (the default is 2 songs), `audio_format` (`mp3` default, `wav`, `flac`; avoid `opus`/`aac`:
   they need torchcodec), `thinking: true` (the LM writes audio codes - best quality), `vocal_language` (`en`, ...),
   `bpm`, `key_scale`, `time_signature`, `seed` + `use_random_seed: false`, `use_cot_caption` (default true: the LM
   rewrites the caption - set false to keep yours and save LM time), `inference_steps` (turbo: 8). Sending
   `lm_backend: "pt"` is harmless (the LM is already loaded at startup).
3. `POST /query_result` with `{"task_id_list": ["<id>"]}` - `data[0].status`: 0 queued/running, 1 done, 2 failed.
   `data[0].result` is a JSON *string*; parse it: `[0].file` is `/v1/audio?path=...`, plus `metas`,
   `generation_info`, `lm_model`, `dit_model`, `seed_value`.
4. `GET /v1/audio?path=...` (Bearer key) - the audio file (only files under the temp audio folder are served).

Jobs run one at a time (single GPU worker); more tasks queue (`/v1/stats`). The job list lives in memory: after
the server stops, old task ids are unknown - download each result before stopping it. The audio files themselves
stay in `M:\ElvinAce\acestep\tmp\api_audio\` until deleted.

## Measured on this PC (2026-12-16)

XL turbo (on the GPU) + 0.6B LM, `batch_size` 1, seed fixed, time from `POST /release_task` to `status 1`
(polling every 2 s); LM / DiT phases from ACE-Step's `generation_info`:

| Request | Time to result | LM phase | DiT phase | Output (in `M:\ElvinAce\acestep\samples\`) |
|---|---|---|---|---|
| 30 s instrumental, `thinking`, mp3 - first request after start | 70.7 s | 44.3 s (CoT 33.7 s incl. first LM transfer, 150 codes 10.6 s) | 18.7 s (first-run warm-up) | `xl-turbo_lm-0.6B_instrumental_30s.mp3` (481 KB, 30.0 s) |
| 30 s with lyrics, `thinking`, wav | **24.4 s** | 16.3 s (CoT 8.2 s, codes 8.0 s) | 4.0 s | `xl-turbo_lm-0.6B_lyrics_30s.wav` (5.8 MB, 30.0 s, 48 kHz stereo) |
| 30 s instrumental, LM skipped (metas given, `use_cot_*` false), mp3 | **10.2 s** | - | 3.9 s | `xl-turbo_lm-0.6B_dit-only_instrumental_30s.mp3` |
| 180 s instrumental, `thinking`, mp3 - GPU shared with Gemma + Docker runner | 529.7 s | 96.2 s (CoT 27.8 s, 900 codes 68.5 s) | 377.3 s (diffusion 244 s = 30.5 s/step, VAE ~131 s) | `xl-turbo_lm-0.6B_song_180s.mp3` (2.8 MB, 180.0 s) |

Each clip was checked: valid header, full duration, peak -1 dB, RMS -15 to -18 dBFS, tonal spectrum (not noise or
silence). Next to each clip a `.report.json` holds the request, the result metadata and the timings.

- Start to ready (`/health`): 91 s under heavy RAM pressure (Docker runner + WSL + other agents), 55 s in a calmer
  run (XL + 4B); the 2B + 1.7B fallback: 33 s.
- VRAM (Windows GPU counters, sampled ~1/s): ACE-Step process peak 12.8 GB dedicated + 0.3 GB shared; whole adapter
  peak 15.5 GB of 15.9 GB (with 4.5 GB of Docker's model runner and 2.3 GB of the desktop).
- RAM: server private memory 19.4-20.9 GB peak while loading, 6.7 GB after start, 11.4-12.1 GB after requests.
- Fallback 2B turbo + 1.7B LM (full offload): 30 s instrumental with `thinking` 81 s (first request: LM 44.5 s, DiT
  16.9 s), without `thinking` 27 s (LM metadata 7.9 s, DiT 4.0 s); VRAM peak 7.1 GB process / 8.6 GB adapter.
- XL turbo + 4B LM (full offload; not usable here): start 55 s, LM phase ~52 s (CoT 36.9 s, codes 15.0 s), then RAM
  exhaustion during the DiT/VAE steps (see "Why these models"); VRAM peak 11.6 GB process / 14.8 GB adapter.

## Known issues and workarounds

- **System RAM is the limit for the big LM**, not VRAM - see "Why these models". Two ACE-Step/torch behaviours made it
  worse and are fixed in the launcher: transformers builds the LM in float32 first (`ACESTEP_LM_LOAD_DTYPE=auto`),
  and torch's mimalloc kept freed memory committed (`MIMALLOC_PURGE_DELAY=0`, `MIMALLOC_PURGE_DECOMMITS=1`). Even
  then, moving the 10 GB DiT and the 8 GB LM between RAM and GPU left each one's first CPU copy charged
  (+18 GB in one generation), so the chosen setup keeps the DiT on the GPU.
- **No `torch.distributed` in the ROCm Windows torch.** `vector_quantize_pytorch` (the DiT's audio-code quantizer)
  imports `torch.distributed.nn` at import time and the model fails to load ("cannot import name 'group' from
  'torch.distributed'"). The launcher installs single-process stand-ins (`is_initialized() -> False`, world size 1,
  collectives raise); inference never calls them. This is also why torchao (INT8) cannot be used.
- **float32 on ROCm by default.** ACE-Step uses float32 on AMD unless `ACESTEP_ROCM_DTYPE` says otherwise (a guard
  for some iGPUs). The launcher sets `bfloat16`, which RDNA4 handles; float32 would not fit the XL DiT.
- **4B LM hidden on 16 GB.** ACE-Step's GPU tier table (`acestep/gpu_config.py`, tier6a) offers only the 0.6B/1.7B
  LM below 20 GB and silently falls back to 1.7B. The launcher keeps the configured LM (`ACESTEP_FORCE_LM_MODEL`).
- **Lazy LM load ignores the server settings.** With ACE-Step's default `ACESTEP_NO_INIT=true`, the first request
  loads the LM with the request's `lm_backend` (default `vllm`) and without CPU offload; the launcher therefore
  loads everything at startup.
- **ACE-Step's own Windows ROCm launchers do not fit this PC**: `start_api_server_rocm.bat` expects a `venv_rocm`,
  uses port 8001 (the gateway's) and sets `HSA_OVERRIDE_GFX_VERSION=11.0.0` (RDNA3), which is wrong for RDNA4;
  `requirements-rocm.txt` targets AMD's ROCm 7.2 / torch 2.9.1 wheels. Use the scripts here instead.
- **Never run `uv sync` / `uv run` in the checkout**: they would build `.venv` there with CUDA torch. The real venv is
  `M:\ElvinAce\acestep\.venv`; re-run `setup_acestep.ps1` instead.
- **mp3 needs `ffmpeg`** on PATH (ACE-Step calls it for mp3 export; there is no fallback). The launcher adds
  `M:\ElvinAce\acestep\bin`. wav/flac are written with soundfile.
- **SDPA attention runs on the math kernel.** PyTorch marks flash / memory-efficient attention on gfx1200 as
  experimental (`TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL=1`, not tested here); the math kernel needs more memory for
  long songs.
- **Little VRAM headroom.** With the XL DiT resident, ~2-3 GB remain for activations and the VAE; ACE-Step shrinks
  its VAE decode tiles automatically (chunk 128 instead of 256 in these tests). Other GPU users (Docker's model
  runner, games, a llama-server the gateway left resident) push it into shared memory: the 3-minute song ran its
  diffusion at 30.5 s/step instead of ~0.5 s/step for 30 s clips (attention grows with length, the rest is the
  spill). For long songs make sure nothing else is on the GPU, or use the 2B DiT (`-DitModel acestep-v15-turbo` /
  `ACESTEP_CONFIG_PATH`), which leaves ~5 GB more room.
- **First generation after a start is slower** (GPU kernel warm-up, first transfer of the LM from disk; the MIOpen
  cache in `M:\ElvinAce\acestep\miopen` persists across restarts).
- **`thinking: false` still uses the LM** for its chain-of-thought step: `use_cot_caption` / `use_cot_language`
  default to true, and missing `bpm` / `key_scale` / `time_signature` / duration are filled in by the LM. To skip
  the LM completely, pass those fields and set both flags to false (measured above: 10 s instead of 24 s).
- **Downloads**: the venv's huggingface_hub has no `hf_xet` (ACE-Step's lock only lists it for `x86_64`, Windows
  reports `AMD64`), so ACE-Step's downloader uses plain HTTP - fine, resumable. A Xet download of the XL weights
  stalled once at 10 of 20 GB here; resuming over HTTP and checking SHA-256 fixed it.
- Updating = `setup_acestep.ps1 -Ref main` (untested combination - the pinned commit is the tested one).

## Reinstall, update, remove

- Re-run `powershell -ExecutionPolicy Bypass -File scripts\setup_acestep.ps1` at any time: existing pieces are
  checked, not redone (~8 s when everything is there; downloads resume).
- Different folders: `-InstallDir D:\acestep -HfHome D:\hf` (then use those paths in `ACESTEP_LAUNCH`/`ACESTEP_CWD`).
- New API key: `-NewApiKey` (then update `ACESTEP_API_KEY` in Elvin Ace's `.env`).
- Free disk space: the 4B LM (`M:\ElvinAce\hf\acestep-checkpoints\acestep-5Hz-lm-4B`, 8.4 GB) is not used by the
  default setup.
- Remove: delete `M:\ElvinAce\acestep` and `M:\ElvinAce\hf\acestep-checkpoints`.
