"""Elvin Ace voice server: Chatterbox voice cloning (TTS) + Whisper speech-to-text on the local GPU (ROCm/CUDA) or CPU.

Adapted from the NEURONYX voice-clone server (same author, MIT). Elvin Ace starts this script on demand with the Python
of a separate venv that holds torch + chatterbox-tts + transformers (on this PC: M:\\NEURONYX\\voiceclone\\.venv) and
stops it when it is idle, so the GPU memory goes back to other models. See docs/models/RUNTIMES.md.

  GET    /health                      {"status": "healthy", "server": "elvin-voice", "device": ..., "stt": {...}}
  GET    /voices                      the voice library
  POST   /voices                      multipart voice_name + voice_file (+ language): add / replace a voice
  DELETE /voices/{name}
  POST   /v1/audio/speech             JSON {"input", "voice", "exaggeration", "cfg_weight", "temperature"} -> WAV
  POST   /v1/audio/speech/upload      multipart input + voice_file (+ the same numbers) -> WAV
  POST   /transcribe                  multipart file (wav / webm / ogg / mp3 / flac, <= 25 MB) (+ language)
                                      -> {"text": ..., "language": ..., "duration": ...}
  POST   /v1/audio/transcriptions     the same (OpenAI-style alias: extra form fields such as "model" are ignored)

Configuration (a command-line flag wins over its environment variable):

  ELVIN_VOICE_KEY    bearer key: every route but /health needs "Authorization: Bearer <key>" (so no web page can use it)
  ELVIN_VOICE_HOME   the voice library folder (one <name>.wav per voice)          --home
  ELVIN_VOICE_MODEL  turbo (default: Chatterbox-Turbo, English, fast) | standard  --model
  ELVIN_VOICE_PORT   port on 127.0.0.1 (default 14124)                             --port
  HF_HOME            model cache (default: the "hf" folder next to the library)    --hf-home

Chatterbox is loaded (and warmed up) before the server answers /health; Whisper (openai/whisper-large-v3-turbo) is
loaded on the first transcription unless --preload-stt is given. An unknown voice is an error (404), never the model's
own default voice. The server listens on 127.0.0.1 only. With --parent-pid it exits as soon as that process is gone (a
crashed app never leaves it holding the GPU). --fake answers with tones and placeholder transcripts instead of loading
models (tests; no GPU). Generated speech keeps Chatterbox's built-in Perth watermark. Speech text and transcripts are
never logged.
"""

# no "from __future__ import annotations": FastAPI must see the real Request / UploadFile classes, which are imported
# inside create_app (so the module stays importable without the web stack)
import argparse
import asyncio
import hmac
import io
import logging
import math
import os
import struct
import sys
import tempfile
import threading
import time
import wave
import zlib
from pathlib import Path
from typing import Any

log = logging.getLogger("elvin.voice")

DEFAULT_PORT = 14124
MAX_INPUT_CHARS = 4000
MAX_CHUNK_CHARS = 280
MAX_VOICE_BYTES = 25 * 1024 * 1024
MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_BODY_BYTES = MAX_AUDIO_BYTES + 1024 * 1024  # a 25 MB file plus the multipart framing and form fields
MAX_VOICES = 500
NAME_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-_")
SENTENCE_ENDS = set(".!?…")
GAP_SECONDS = 0.12
REPO_ID = "ResembleAI/chatterbox"
MODEL_FILES = ["ve.safetensors", "t3_cfg.safetensors", "s3gen.safetensors", "tokenizer.json", "conds.pt"]
STT_MODEL = "openai/whisper-large-v3-turbo"
STT_FILES = ["*.json", "*.txt", "model.safetensors"]
STT_RATE = 16000
STT_WINDOW_S = 30.0  # Whisper hears 30 s at a time; longer audio is transcribed window after window


class VoiceError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ text
def split_sentences(text: str) -> list[str]:
    out, start = [], 0
    for i, ch in enumerate(text):
        if ch == "\n" or (ch in SENTENCE_ENDS and (i + 1 == len(text) or text[i + 1].isspace())):
            out.append(text[start:i + 1].strip())
            start = i + 1
    out.append(text[start:].strip())
    return [s for s in out if s]


def chunks(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """Sentences packed into pieces of at most ``limit`` characters (the model speaks ~40 s at most per call)."""
    parts: list[str] = []
    current = ""
    for sentence in split_sentences(text):
        while len(sentence) > limit:  # one very long sentence: cut at a space
            cut = sentence.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            if current:
                parts.append(current)
                current = ""
            parts.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if current and len(current) + 1 + len(sentence) > limit:
            parts.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        parts.append(current)
    return parts


RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}


def valid_name(name: str) -> bool:
    """a-z 0-9 - _ (file names: no path can be smuggled in, and no Windows device name like con / nul)."""
    return 0 < len(name) <= 64 and all(ch in NAME_CHARS for ch in name) and name[0] not in "-_" and name not in RESERVED


def wav_bytes(samples: Any, rate: int) -> bytes:
    """float samples in [-1, 1] -> 16-bit mono WAV."""
    import numpy as np

    pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm.tobytes())
    return buf.getvalue()


def check_wav(data: bytes) -> float:
    """A readable WAV of 2-60 s; returns its length in seconds."""
    if len(data) > MAX_VOICE_BYTES:
        raise VoiceError("the voice sample is larger than 25 MB", 413)
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            rate, width, channels = w.getframerate(), w.getsampwidth(), w.getnchannels()
            # measured from the data itself: streaming encoders (Kokoro, browsers) write a placeholder length
            audio = w.readframes(min(w.getnframes(), len(data)))
    except (wave.Error, EOFError) as exc:
        raise VoiceError(f"the voice sample is not a WAV file ({exc})", 422) from exc
    seconds = len(audio) / float((rate * width * channels) or 1)
    if not 2.0 <= seconds <= 60.0:
        raise VoiceError(f"the voice sample must be 2-60 s long (this one is {seconds:.1f} s)", 422)
    return seconds


# ------------------------------------------------------------------ audio decoding (speech to text)
def sniff_audio(data: bytes) -> str:
    """The container, from the first bytes (never from the file name or the content type the client claims)."""
    head = data[:12]
    if (head[:4] == b"RIFF" and head[8:12] == b"WAVE") or head[:4] == b"RF64":
        return "wav"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"  # EBML: WebM / Matroska
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "mp3"
    return "unknown"


def _vint(data: bytes, pos: int, marker: bool) -> tuple[int, int]:
    """An EBML variable-length number at ``pos``: (value, length). IDs keep their marker bit, sizes do not."""
    first = data[pos]
    if not first:
        raise ValueError("invalid EBML number")
    length = 9 - first.bit_length()
    if pos + length > len(data):
        raise ValueError("truncated EBML number")
    value = first if marker else first & ((1 << (8 - length)) - 1)
    for byte in data[pos + 1:pos + length]:
        value = (value << 8) | byte
    return value, length


# Matroska elements whose children are read in place (sizes may be "unknown" in live browser recordings):
# Segment, Cluster, Tracks, TrackEntry, BlockGroup. Everything else is skipped by its size.
_EBML_DESCEND = {0x18538067, 0x1F43B675, 0x1654AE6B, 0xAE, 0xA0}


def _block_frames(body: bytes) -> tuple[int, list[bytes]]:
    """A (Simple)Block: its track number and frames (no lacing, Xiph, fixed-size or EBML lacing)."""
    track, n = _vint(body, 0, False)
    pos = n + 3  # track number, 16-bit relative timecode, flags
    lacing = (body[n + 2] >> 1) & 3
    if lacing == 0:
        return track, [body[pos:]]
    count = body[pos] + 1
    pos += 1
    sizes: list[int] = []
    if lacing == 1:  # Xiph
        for _ in range(count - 1):
            size = 255
            total = 0
            while size == 255:
                size = body[pos]
                pos += 1
                total += size
            sizes.append(total)
    elif lacing == 3:  # EBML: the first size, then signed differences
        first, n = _vint(body, pos, False)
        pos += n
        sizes.append(first)
        for _ in range(count - 2):
            raw, n = _vint(body, pos, False)
            pos += n
            sizes.append(sizes[-1] + raw - ((1 << (7 * n - 1)) - 1))
    else:  # fixed-size
        sizes = [(len(body) - pos) // count] * (count - 1)
    frames = []
    for size in sizes:
        frames.append(body[pos:pos + size])
        pos += size
    frames.append(body[pos:])
    return track, frames


def _opus_samples(packet: bytes) -> int:
    """Samples (at 48 kHz) in one Opus packet, from its TOC byte (RFC 6716, section 3.1)."""
    if not packet:
        return 0
    config = packet[0] >> 3
    if config < 12:
        per_frame = (480, 960, 1920, 2880)[config & 3]  # SILK: 10 / 20 / 40 / 60 ms
    elif config < 16:
        per_frame = (480, 960)[config & 1]  # hybrid: 10 / 20 ms
    else:
        per_frame = (120, 240, 480, 960)[config & 3]  # CELT: 2.5 / 5 / 10 / 20 ms
    code = packet[0] & 3
    frames = 1 if code == 0 else 2 if code in (1, 2) else (packet[1] & 0x3F if len(packet) > 1 else 0)
    return per_frame * frames


_BITREV = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))


def _ogg_crc(page: bytes) -> int:
    """Ogg's CRC-32 (polynomial 0x04C11DB7, not reflected, no init / final xor), via zlib on bit-mirrored bytes."""
    crc = zlib.crc32(page.translate(_BITREV), 0xFFFFFFFF) ^ 0xFFFFFFFF
    return int(f"{crc:032b}"[::-1], 2)


def _ogg_page(packets: list[bytes], granule: int, serial: int, sequence: int, flags: int) -> bytes:
    lacing = bytearray()
    for packet in packets:
        lacing += b"\xff" * (len(packet) // 255) + bytes([len(packet) % 255])
    page = struct.pack("<4sBBqIIIB", b"OggS", 0, flags, granule, serial, sequence, 0, len(lacing)) + bytes(lacing)
    page += b"".join(packets)
    return page[:22] + struct.pack("<I", _ogg_crc(page)) + page[26:]


def webm_to_ogg_opus(data: bytes) -> bytes:
    """Re-wrap the Opus audio of a WebM / Matroska file (what browsers record) as Ogg Opus, which libsndfile decodes.
    No transcoding and no external tool (ffmpeg) is needed."""
    tracks: list[dict[str, Any]] = []
    blocks: list[bytes] = []
    pos, end = 0, len(data)
    while pos < end:
        try:
            element, n1 = _vint(data, pos, True)
            size, n2 = _vint(data, pos + n1, False)
        except (IndexError, ValueError):
            break  # a recording cut off in the middle of an element header: keep what came before
        pos += n1 + n2
        if element in _EBML_DESCEND:
            if element == 0xAE:  # TrackEntry
                tracks.append({})
            continue
        stop = pos + size
        if stop > end:
            break  # a recording cut off in the middle of a block: a partial Opus packet would not decode
        body = data[pos:stop]
        if element in (0xA3, 0xA1):  # SimpleBlock, Block
            blocks.append(body)
        elif tracks and element == 0xD7:  # TrackNumber
            tracks[-1]["number"] = int.from_bytes(body, "big")
        elif tracks and element == 0x86:  # CodecID
            tracks[-1]["codec"] = body.decode("ascii", "replace").rstrip("\0")
        elif tracks and element == 0x63A2:  # CodecPrivate (for Opus: the OpusHead packet)
            tracks[-1]["private"] = body
        pos = stop
    opus = next((t for t in tracks if t.get("codec") == "A_OPUS" and "number" in t), None)
    if opus is None:
        codecs = ", ".join(sorted({str(t.get("codec")) for t in tracks})) or "none"
        raise VoiceError(f"this WebM file has no Opus audio (codecs: {codecs}) - send WAV, Ogg, MP3 or WebM/Opus", 415)
    packets: list[bytes] = []
    for body in blocks:
        try:
            track, frames = _block_frames(body)
        except (IndexError, ValueError):
            continue
        if track == opus["number"]:
            packets.extend(f for f in frames if f)
    if not packets:
        raise VoiceError("the WebM file holds no audio", 422)
    head = opus.get("private") or b""
    if not head.startswith(b"OpusHead"):  # no CodecPrivate: describe the stream from the first packet
        channels = 2 if packets[0][0] & 0x04 else 1
        head = b"OpusHead" + struct.pack("<BBHIhB", 1, channels, 0, 48000, 0, 0)
    vendor = b"elvin-voice"
    tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
    serial = zlib.crc32(data[:4096]) & 0x7FFFFFFF
    out = [_ogg_page([head], 0, serial, 0, 0x02), _ogg_page([tags], 0, serial, 1, 0)]
    granule, sequence, page, lacing = 0, 2, [], 0
    for index, packet in enumerate(packets):
        page.append(packet)
        lacing += len(packet) // 255 + 1
        granule += _opus_samples(packet)
        last = index == len(packets) - 1
        if last or lacing + len(packets[index + 1]) // 255 + 1 > 255 or len(page) >= 50:
            out.append(_ogg_page(page, granule, serial, sequence, 0x04 if last else 0))
            sequence += 1
            page, lacing = [], 0
    return b"".join(out)


def decode_audio(data: bytes, max_seconds: float) -> tuple[Any, float]:
    """Any supported upload -> (float32 mono samples at 16 kHz, duration in seconds)."""
    import numpy as np
    import soundfile as sf

    kind = sniff_audio(data)
    if kind == "unknown":
        raise VoiceError("unsupported audio: send WAV, WebM (Opus), Ogg (Opus / Vorbis), MP3 or FLAC", 415)
    if kind == "webm":
        data = webm_to_ogg_opus(data)
    try:
        with sf.SoundFile(io.BytesIO(data)) as source:
            rate = source.samplerate
            limit = int(max_seconds * rate)
            blocks, total = [], 0
            while True:
                block = source.read(frames=262144, dtype="float32", always_2d=True)
                if not len(block):
                    break
                blocks.append(block.mean(axis=1))  # mono
                total += len(block)
                if total > limit:
                    most = f"{max_seconds / 60:g} minutes" if max_seconds >= 120 else f"{max_seconds:g} s"
                    raise VoiceError(f"the audio is longer than {most}", 413)
    except (sf.LibsndfileError, RuntimeError, EOFError) as exc:
        raise VoiceError(f"could not decode the {kind} audio ({exc})", 422) from exc
    samples = np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.float32)
    seconds = len(samples) / float(rate or 1)
    if rate != STT_RATE and len(samples):
        import soxr

        samples = soxr.resample(samples, rate, STT_RATE, "HQ")
    return np.ascontiguousarray(samples, dtype=np.float32), seconds


def normalize_language(value: str | None) -> str | None:
    """'' / 'auto' -> None (Whisper detects it); 'en', 'English', 'en-US' -> 'en'."""
    value = " ".join((value or "").split()).lower()
    if not value or value == "auto":
        return None
    try:
        from transformers.models.whisper.tokenization_whisper import LANGUAGES, TO_LANGUAGE_CODE
    except ImportError:  # --fake without transformers
        LANGUAGES, TO_LANGUAGE_CODE = {}, {}
    for candidate in (value, value.replace("_", "-").split("-")[0]):
        if candidate in LANGUAGES:
            return candidate
        if candidate in TO_LANGUAGE_CODE:
            return TO_LANGUAGE_CODE[candidate]
        if not LANGUAGES and 2 <= len(candidate) <= 3 and candidate.isalpha():
            return candidate
    raise VoiceError(f"unknown language {value[:32]!r} - use a code such as en, de, fr or leave it empty", 422)


# ------------------------------------------------------------------ engines
def setup_rocm(torch: Any, miopen: bool) -> None:
    if torch.version.hip and not miopen:
        # AMD ROCm: MIOpen's LSTM fails on Windows (miopenStatusUnknownError) and its convolution kernels are
        # compiled at runtime for many minutes - PyTorch's own GPU kernels run these models well without it
        torch.backends.cudnn.enabled = False


def local_snapshot(repo: str, patterns: list[str]) -> str:
    """The cached copy of a Hugging Face repo; downloaded only when it is not there yet."""
    from huggingface_hub import snapshot_download

    try:  # offline first: no network round trip when the weights are already here
        return snapshot_download(repo, allow_patterns=patterns, local_files_only=True)
    except Exception:  # noqa: BLE001 - first start: download the weights
        log.info("downloading %s into %s (first start only)", repo, os.environ.get("HF_HOME", "the HF cache"))
        return snapshot_download(repo, allow_patterns=patterns)


class FakeEngine:
    """Tones instead of speech: the pitch tells which voice spoke (tests, no torch)."""

    sr = 24000
    device = "fake"

    def __init__(self) -> None:
        self.conds: dict[str, float] = {}

    def prepare(self, key: str, wav_path: Path) -> None:
        with wave.open(str(wav_path), "rb") as w:
            self.conds[key] = 200.0 + (w.getnframes() % 400)

    def generate(self, key: str, text: str, exaggeration: float, cfg_weight: float, temperature: float) -> Any:
        import numpy as np

        freq = self.conds[key]
        n = int(self.sr * min(4.0, 0.05 * len(text) + 0.2))
        return np.sin(2 * math.pi * freq * np.arange(n) / self.sr) * 0.3

    def info(self) -> dict[str, Any]:
        return {"device": self.device, "model": "fake", "gpu": None}


class ChatterboxEngine:
    """``turbo`` = Chatterbox-Turbo (English, much faster: no CFG pass, one-step decoder), ``standard`` = Chatterbox
    (any exaggeration / CFG). Both keep the Perth watermark."""

    def __init__(self, device: str, variant: str = "turbo", miopen: bool = False) -> None:
        import torch

        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "cpu"
        setup_rocm(torch, miopen)
        self.torch = torch
        self.device = device
        self.variant = variant
        started = time.monotonic()
        if variant == "turbo":
            from chatterbox.tts_turbo import REPO_ID as TURBO_REPO
            from chatterbox.tts_turbo import ChatterboxTurboTTS

            ckpt = local_snapshot(TURBO_REPO, ["*.safetensors", "*.json", "*.txt", "*.pt", "*.model"])
            self.model = ChatterboxTurboTTS.from_local(ckpt, device)
            loudness = self.model.norm_loudness  # pyloudnorm hands back float64, which the speech tokenizer rejects

            def norm_loudness_f32(wav: Any, sr: int, target_lufs: float = -27) -> Any:
                return loudness(wav, sr, target_lufs).astype("float32")

            self.model.norm_loudness = norm_loudness_f32
        else:
            from chatterbox.tts import ChatterboxTTS

            ckpt = local_snapshot(REPO_ID, MODEL_FILES)
            self.model = ChatterboxTTS.from_local(ckpt, device)
        self.sr = self.model.sr
        self.conds: dict[str, Any] = {}
        log.info("Chatterbox %s loaded on %s in %.1fs", variant, device, time.monotonic() - started)
        self.warm_up()

    def warm_up(self) -> None:
        """One throw-away sentence with the model's built-in conditioning: the GPU kernels get loaded now, not
        during the first real reply."""
        if self.model.conds is None:
            return
        started = time.monotonic()
        with self.torch.inference_mode():
            self.model.generate("Ready.")
        log.info("warmed up in %.1fs", time.monotonic() - started)

    def prepare(self, key: str, wav_path: Path) -> None:
        try:
            self.model.prepare_conditionals(str(wav_path), exaggeration=0.5)
        except AssertionError as exc:  # Turbo: "Audio prompt must be longer than 5 seconds!"
            raise VoiceError(f"the voice sample does not suit this model: {exc}", 422) from exc
        self.conds[key] = self.model.conds

    def generate(self, key: str, text: str, exaggeration: float, cfg_weight: float, temperature: float) -> Any:
        self.model.conds = self.conds[key]
        with self.torch.inference_mode():
            if self.variant == "turbo":
                wav = self.model.generate(text, temperature=temperature)
            else:
                wav = self.model.generate(text, exaggeration=exaggeration, cfg_weight=cfg_weight,
                                          temperature=temperature)
        return wav.squeeze(0).detach().cpu().numpy()

    def info(self) -> dict[str, Any]:
        torch = self.torch
        if self.device.startswith("cuda") and torch.cuda.is_available():
            return {"device": self.device, "model": self.variant, "gpu": torch.cuda.get_device_name(0),
                    "vram_allocated_gb": round(torch.cuda.memory_allocated() / 1024 ** 3, 2),
                    "vram_reserved_gb": round(torch.cuda.memory_reserved() / 1024 ** 3, 2)}
        return {"device": self.device, "model": self.variant, "gpu": None}


class FakeTranscriber:
    """A placeholder transcript that tells how much audio arrived (tests, no torch)."""

    model_id = "fake"
    device = "fake"
    loaded = True

    def load(self) -> None:
        return

    def transcribe(self, samples: Any, language: str | None) -> tuple[str, str]:
        return f"fake transcript of {len(samples) / STT_RATE:.1f} seconds", language or "en"


class WhisperEngine:
    """Speech to text with Whisper (transformers). Loaded on first use; on the GPU in float16 when that works, else
    on the CPU in float32 (a failed GPU self-test falls back to the CPU instead of failing every request)."""

    def __init__(self, model_id: str = STT_MODEL, device: str = "auto", miopen: bool = False) -> None:
        self.model_id = model_id
        self.want = device
        self.miopen = miopen
        self.model: Any = None
        self.processor: Any = None
        self.device = ""
        self.dtype: Any = None
        self.id_to_lang: dict[int, str] = {}
        self.load_lock = threading.Lock()
        self.load_seconds = 0.0

    @property
    def loaded(self) -> bool:
        return self.model is not None

    def load(self) -> None:
        with self.load_lock:
            if self.model is not None:
                return
            import torch
            from transformers import AutoProcessor
            from transformers.utils import logging as hf_logging

            hf_logging.set_verbosity_error()  # no per-request generation warnings in the log
            hf_logging.disable_progress_bar()
            setup_rocm(torch, self.miopen)
            self.torch = torch
            started = time.monotonic()
            path = local_snapshot(self.model_id, STT_FILES)
            self.processor = AutoProcessor.from_pretrained(path)
            device = self.want
            if device == "auto":
                device = "cuda" if torch.cuda.is_available() else "cpu"
            failed = ""
            try:
                self._load_on(path, device)
            except Exception as exc:  # missing GPU kernels / out of memory: the CPU always works
                if device == "cpu":
                    raise
                failed = f"{type(exc).__name__}: {exc}"
            if failed:  # outside the except block, so the traceback no longer holds the GPU copy
                log.warning("Whisper does not run on %s (%s) - using the CPU (slow)", device, failed)
                self.model = None
                import gc

                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                self._load_on(path, "cpu")
            lang_to_id = getattr(self.model.generation_config, "lang_to_id", None) or {}
            self.id_to_lang = {int(i): tok.strip("<|>") for tok, i in lang_to_id.items()}
            self.load_seconds = time.monotonic() - started
            log.info("Whisper %s loaded on %s in %.1fs", self.model_id, self.device, self.load_seconds)

    def _load_on(self, path: str, device: str) -> None:
        from transformers import WhisperForConditionalGeneration

        torch = self.torch
        dtype = torch.float16 if device.startswith("cuda") else torch.float32
        model = WhisperForConditionalGeneration.from_pretrained(path, dtype=dtype)
        model.to(device).eval()
        self.model, self.device, self.dtype = model, device, dtype
        self._run(_silence(1.0), "en", max_new_tokens=4)  # self-test + warm-up: the GPU kernels get loaded now

    def _run(self, samples: Any, language: str | None, max_new_tokens: int = 0) -> tuple[str, str | None]:
        torch = self.torch
        long_form = len(samples) > STT_WINDOW_S * STT_RATE
        options: dict[str, Any] = {"sampling_rate": STT_RATE, "return_tensors": "pt", "return_attention_mask": True}
        if long_form:  # all of it (not just the first 30 s), window after window
            options.update(truncation=False, padding="longest")
        inputs = self.processor(samples, **options)
        features = inputs.input_features.to(self.device, self.dtype)
        kwargs: dict[str, Any] = {"task": "transcribe", "attention_mask": inputs.attention_mask.to(self.device)}
        if language:
            kwargs["language"] = language
        if max_new_tokens:
            kwargs["max_new_tokens"] = max_new_tokens
        if long_form:
            kwargs.update(return_timestamps=True, condition_on_prev_tokens=False)
        with torch.inference_mode():
            ids = self.model.generate(features, **kwargs)
            ids = ids["sequences"] if isinstance(ids, dict) else getattr(ids, "sequences", ids)
            found = language or next((self.id_to_lang[t] for t in ids[0].tolist() if t in self.id_to_lang), None)
            if found is None and self.id_to_lang:
                detected = self.model.detect_language(features[..., :3000])
                found = self.id_to_lang.get(int(detected.reshape(-1)[0]))
        text = self.processor.batch_decode(ids, skip_special_tokens=True)[0]
        return " ".join(text.split()), found

    def transcribe(self, samples: Any, language: str | None) -> tuple[str, str | None]:
        self.load()
        return self._run(samples, language)

    def info(self) -> dict[str, Any]:
        return {"model": self.model_id, "loaded": self.loaded, "device": self.device or None,
                "load_seconds": round(self.load_seconds, 1) if self.loaded else None}


def _silence(seconds: float) -> Any:
    import numpy as np

    return np.zeros(int(STT_RATE * seconds), dtype=np.float32)


# ------------------------------------------------------------------ voices + speech + transcription
class Voices:
    """The library: reference WAVs on disk; conditionals computed on first use and kept in memory."""

    def __init__(self, engine: Any, folder: Path, lock: threading.Lock | None = None) -> None:
        self.engine = engine
        self.folder = folder
        self.folder.mkdir(parents=True, exist_ok=True)
        self.lock = lock or threading.Lock()  # one model call at a time (GPU memory, and the model keeps state)
        self.ready: set[str] = set()

    def path(self, name: str) -> Path:
        if not valid_name(name):
            raise VoiceError("voice names use a-z, 0-9, - and _ (at most 64)", 422)
        return self.folder / f"{name}.wav"

    def names(self) -> list[str]:
        return sorted(p.stem for p in self.folder.glob("*.wav") if valid_name(p.stem))

    def add(self, name: str, data: bytes) -> float:
        seconds = check_wav(data)
        target = self.path(name)
        if not target.exists() and len(self.names()) >= MAX_VOICES:
            raise VoiceError(f"the library is full ({MAX_VOICES} voices)", 409)
        tmp = target.with_suffix(".part")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        with self.lock:
            self.ready.discard(name)
            self.engine.prepare(name, target)  # fails early on audio the model cannot use
            self.ready.add(name)
        return seconds

    def remove(self, name: str) -> bool:
        target = self.path(name)
        with self.lock:
            self.ready.discard(name)
            if isinstance(self.engine.conds, dict):
                self.engine.conds.pop(name, None)
        if target.exists():
            target.unlink()
            return True
        return False

    def speak(self, name: str | None, text: str, numbers: dict[str, float], upload: bytes | None = None) -> bytes:
        text = " ".join(text.split())
        if not text:
            raise VoiceError("nothing to say", 422)
        if len(text) > MAX_INPUT_CHARS:
            raise VoiceError(f"at most {MAX_INPUT_CHARS} characters per request", 413)
        exaggeration = min(2.0, max(0.25, float(numbers.get("exaggeration", 0.5))))
        cfg_weight = min(1.0, max(0.0, float(numbers.get("cfg_weight", 0.5))))
        temperature = min(5.0, max(0.05, float(numbers.get("temperature", 0.8))))
        import numpy as np

        with self.lock:
            if upload is not None:
                check_wav(upload)
                key = "__upload__"
                scratch = self.folder / ".tmp"  # a sub-folder: never listed as a voice
                scratch.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(suffix=".wav", dir=scratch, delete=False) as handle:
                    handle.write(upload)
                    temp = Path(handle.name)
                try:
                    self.engine.prepare(key, temp)
                finally:
                    temp.unlink(missing_ok=True)
            else:
                key = str(name or "")
                target = self.path(key)
                if not target.exists():
                    raise VoiceError(f"unknown voice {key!r} - register it with POST /voices first", 404)
                if key not in self.ready:
                    self.engine.prepare(key, target)
                    self.ready.add(key)
            pieces = []
            gap = np.zeros(int(self.engine.sr * GAP_SECONDS), dtype=np.float32)
            try:
                for piece in chunks(text):
                    if pieces:
                        pieces.append(gap)
                    pieces.append(np.asarray(self.engine.generate(key, piece, exaggeration, cfg_weight, temperature),
                                             dtype=np.float32))
            finally:
                if upload is not None and isinstance(self.engine.conds, dict):
                    self.engine.conds.pop("__upload__", None)
        return wav_bytes(np.concatenate(pieces), self.engine.sr)


class Transcriber:
    """Uploaded audio -> text. Shares the model lock with the voices: one GPU job at a time."""

    def __init__(self, engine: Any, lock: threading.Lock, max_seconds: float) -> None:
        self.engine = engine
        self.lock = lock
        self.max_seconds = max_seconds

    def transcribe(self, data: bytes, language: str | None) -> dict[str, Any]:
        if not data:
            raise VoiceError("the audio file is empty", 422)
        if len(data) > MAX_AUDIO_BYTES:
            raise VoiceError("the audio file is larger than 25 MB", 413)
        language = normalize_language(language)
        samples, seconds = decode_audio(data, self.max_seconds)
        if len(samples) < STT_RATE // 10 or float(abs(samples).max()) < 1e-4:  # < 0.1 s, or digital silence
            return {"text": "", "language": language, "duration": round(seconds, 2)}
        with self.lock:
            text, found = self.engine.transcribe(samples, language)
        return {"text": text, "language": found, "duration": round(seconds, 2)}


# ------------------------------------------------------------------ web app
def create_app(voices: Voices, transcriber: Transcriber, key: str) -> Any:
    from fastapi import FastAPI, File, Form, Request, UploadFile
    from fastapi.responses import JSONResponse, Response

    app = FastAPI(title="Elvin Ace voice server", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if key and request.url.path != "/health":
            sent = request.headers.get("authorization", "")
            if not hmac.compare_digest(sent.encode(), f"Bearer {key}".encode()):
                return JSONResponse({"detail": "a valid key is required"}, status_code=401)
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > MAX_BODY_BYTES:  # refused before the body is read
            return JSONResponse({"detail": "the request is larger than 25 MB"}, status_code=413)
        try:
            return await call_next(request)
        except VoiceError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    def failed(exc: VoiceError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.get("/health")
    async def health():
        stt = transcriber.engine
        return {"status": "healthy", "server": "elvin-voice", "model_loaded": True, **voices.engine.info(),
                "stt": stt.info() if hasattr(stt, "info") else {"model": stt.model_id, "loaded": True}}

    @app.get("/voices")
    async def list_voices():
        names = voices.names()
        return {"voices": [{"name": n} for n in names], "count": len(names)}

    @app.post("/voices", status_code=201)
    async def add_voice(voice_name: str = Form(...), voice_file: UploadFile = File(...), language: str = Form("en")):
        data = await voice_file.read(MAX_VOICE_BYTES + 1)
        try:
            seconds = await asyncio.to_thread(voices.add, voice_name, data)
        except VoiceError as exc:
            return failed(exc)
        return {"message": "voice added",
                "voice": {"name": voice_name, "seconds": round(seconds, 1), "language": language[:8]}}

    @app.delete("/voices/{name}")
    async def delete_voice(name: str):
        try:
            removed = await asyncio.to_thread(voices.remove, name)
        except VoiceError as exc:
            return failed(exc)
        return JSONResponse({"message": "deleted" if removed else "not found"}, status_code=200 if removed else 404)

    @app.post("/v1/audio/speech")
    async def speech(request: Request):
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"detail": "send JSON"}, status_code=422)
        if not isinstance(body, dict):
            return JSONResponse({"detail": "send a JSON object"}, status_code=422)
        try:
            audio = await asyncio.to_thread(voices.speak, body.get("voice"), str(body.get("input") or ""),
                                            _numbers(body))
        except VoiceError as exc:
            return failed(exc)
        return Response(audio, media_type="audio/wav")

    @app.post("/v1/audio/speech/upload")
    async def speech_upload(input: str = Form(...), voice_file: UploadFile = File(...),  # "input": the API field
                            exaggeration: float = Form(0.5), cfg_weight: float = Form(0.5),
                            temperature: float = Form(0.8)):
        data = await voice_file.read(MAX_VOICE_BYTES + 1)
        numbers = {"exaggeration": exaggeration, "cfg_weight": cfg_weight, "temperature": temperature}
        try:
            audio = await asyncio.to_thread(voices.speak, None, input, numbers, data)
        except VoiceError as exc:
            return failed(exc)
        return Response(audio, media_type="audio/wav")

    async def transcribe(file: UploadFile = File(...), language: str = Form("")):
        data = await file.read(MAX_AUDIO_BYTES + 1)
        try:
            return await asyncio.to_thread(transcriber.transcribe, data, language)
        except VoiceError as exc:
            return failed(exc)

    app.post("/transcribe")(transcribe)
    app.post("/v1/audio/transcriptions")(transcribe)
    return app


def _numbers(body: dict) -> dict[str, float]:
    out = {}
    for name in ("exaggeration", "cfg_weight", "temperature"):
        value = body.get(name)
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            out[name] = float(value)
    return out


# ------------------------------------------------------------------ lifecycle
def watch_parent(pid: int) -> None:
    """Exit with the process that started us (Elvin Ace), so a crash never leaves the models on the GPU."""
    def run() -> None:
        if os.name == "nt":
            import ctypes

            synchronize, infinite = 0x00100000, 0xFFFFFFFF
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(synchronize, False, pid)
            if not handle:
                os._exit(0)  # already gone
            kernel32.WaitForSingleObject(handle, infinite)
            os._exit(0)
        while True:
            time.sleep(2)
            if os.getppid() != pid:
                os._exit(0)

    threading.Thread(target=run, name="parent-watch", daemon=True).start()


def _env(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=int(_env("ELVIN_VOICE_PORT", str(DEFAULT_PORT))),
                        help=f"port on 127.0.0.1 (ELVIN_VOICE_PORT, default {DEFAULT_PORT})")
    default_home = Path(__file__).resolve().parent.parent / "storage" / "voices"  # storage/ is git-ignored
    parser.add_argument("--home", default=_env("ELVIN_VOICE_HOME", str(default_home)),
                        help="the voice library folder (ELVIN_VOICE_HOME)")
    parser.add_argument("--model", default=_env("ELVIN_VOICE_MODEL", "turbo").lower(),
                        help="turbo = Chatterbox-Turbo (English only, faster; default); standard = Chatterbox "
                             "(ELVIN_VOICE_MODEL)")
    parser.add_argument("--hf-home", default=_env("HF_HOME", ""),
                        help="Hugging Face cache for the model weights (HF_HOME; default: <library>/../hf)")
    parser.add_argument("--device", default="auto", help="Chatterbox: auto | cuda | cpu")
    parser.add_argument("--stt-model", default=STT_MODEL, help=f"Whisper model (default {STT_MODEL})")
    parser.add_argument("--stt-device", default="auto", help="Whisper: auto (GPU if it works, else CPU) | cuda | cpu")
    parser.add_argument("--preload-stt", action="store_true", help="load Whisper at start-up instead of on first use")
    parser.add_argument("--max-audio-seconds", type=float, default=1800.0, help="longest audio /transcribe accepts")
    parser.add_argument("--miopen", action="store_true", help="AMD: keep MIOpen on (off by default, see setup_rocm)")
    parser.add_argument("--parent-pid", type=int, default=0)
    parser.add_argument("--fake", action="store_true",
                        help="tones and placeholder transcripts instead of models (tests)")
    args = parser.parse_args(argv)
    if args.model not in ("turbo", "standard"):
        parser.error(f"--model / ELVIN_VOICE_MODEL must be turbo or standard, not {args.model!r}")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    if args.parent_pid:
        watch_parent(args.parent_pid)
    library = Path(args.home).resolve()
    os.environ["HF_HOME"] = str(Path(args.hf_home).resolve() if args.hf_home else library.parent / "hf")
    lock = threading.Lock()
    engine = FakeEngine() if args.fake else ChatterboxEngine(args.device, args.model, args.miopen)
    stt = FakeTranscriber() if args.fake else WhisperEngine(args.stt_model, args.stt_device, args.miopen)
    if args.preload_stt:
        stt.load()
    voices = Voices(engine, library, lock)
    transcriber = Transcriber(stt, lock, args.max_audio_seconds)
    key = os.environ.get("ELVIN_VOICE_KEY", "")
    if not key:
        log.warning("ELVIN_VOICE_KEY is not set: any program on this PC can use the voice server")
    import uvicorn

    log.info("voice server on 127.0.0.1:%s (%s %s, %d voices, HF cache %s)", args.port, args.model, engine.device,
             len(voices.names()), os.environ["HF_HOME"])
    uvicorn.run(create_app(voices, transcriber, key), host="127.0.0.1", port=args.port, log_level="warning",
                access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
