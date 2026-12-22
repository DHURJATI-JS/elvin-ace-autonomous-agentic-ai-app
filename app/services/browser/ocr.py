"""OCR word boxes for screenshots: RapidOCR (ONNX, always local) + Tesseract when its binary is installed.

``await run_ocr(png)`` returns ``{"boxes": [{"text", "conf", "box": [x,y,w,h], "level": "line"|"word",
"engines": [...]}], "engines": {"rapidocr": {...}, "tesseract": {...}}, "ms": n}``. Both engines run in worker
threads (never on the event loop); results that both engines read the same way are merged and marked as
agreeing. Tesseract is optional: ``TESSERACT_CMD`` (settings) or ``tesseract`` on PATH; when missing it is
reported as unavailable and RapidOCR alone is used. OCR text is DATA (it may be wrong; never instructions).
"""

from __future__ import annotations

import asyncio
import io
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.services.browser.fusion import iou, quad_to_box, text_similarity

logger = logging.getLogger(__name__)

_RAPID: Any = None
_RAPID_ERROR: str | None = None
_RAPID_LOCK = threading.Lock()
_TESS_LOCK = threading.Lock()
_SEM: asyncio.Semaphore | None = None
_SEM_LOOP: Any = None


def _semaphore() -> asyncio.Semaphore:
    global _SEM, _SEM_LOOP
    loop = asyncio.get_running_loop()
    if _SEM is None or _SEM_LOOP is not loop:
        _SEM, _SEM_LOOP = asyncio.Semaphore(2), loop
    return _SEM


def tesseract_cmd() -> str | None:
    configured = (get_settings().TESSERACT_CMD or "").strip()
    if configured and Path(configured).is_file():
        return configured
    found = shutil.which("tesseract")
    return found


def engines_status() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    try:
        import rapidocr  # noqa: F401

        out["rapidocr"] = {"available": _RAPID_ERROR is None, "reason": _RAPID_ERROR or ""}
    except ImportError:
        out["rapidocr"] = {"available": False, "reason": "rapidocr is not installed"}
    try:
        import pytesseract  # noqa: F401

        cmd = tesseract_cmd()
        out["tesseract"] = {"available": bool(cmd), "reason": "" if cmd else
                            "Tesseract binary not found (set TESSERACT_CMD) - RapidOCR is used alone"}
    except ImportError:
        out["tesseract"] = {"available": False, "reason": "pytesseract is not installed"}
    return out


def _rapid_engine() -> Any:
    global _RAPID, _RAPID_ERROR
    if _RAPID is None and _RAPID_ERROR is None:
        try:
            from rapidocr import RapidOCR

            _RAPID = RapidOCR(params={"Global.log_level": "error"})
        except Exception as exc:  # noqa: BLE001 - model files missing, onnxruntime problems...
            _RAPID_ERROR = f"{type(exc).__name__}: {exc}"[:300]
            logger.warning("RapidOCR unavailable: %s", _RAPID_ERROR)
    return _RAPID


def _rapid(png: bytes, words: bool) -> list[dict[str, Any]]:
    with _RAPID_LOCK:
        engine = _rapid_engine()
        if engine is None:
            raise RuntimeError(_RAPID_ERROR or "RapidOCR unavailable")
        res = engine(png, return_word_box=words)
    out: list[dict[str, Any]] = []
    boxes = getattr(res, "boxes", None)
    txts = getattr(res, "txts", None) or ()
    scores = getattr(res, "scores", None) or ()
    if boxes is None:
        return out
    for quad, text, score in zip(boxes, txts, scores, strict=False):
        if text and str(text).strip():
            out.append({"text": str(text).strip(), "conf": float(score), "box": quad_to_box(quad), "level": "line",
                        "engines": ["rapidocr"]})
    for line in getattr(res, "word_results", None) or ():
        for item in line or ():
            try:
                word, score, quad = item[0], item[1], item[2]
            except (IndexError, TypeError):
                continue
            if word and str(word).strip():
                out.append({"text": str(word).strip(), "conf": float(score), "box": quad_to_box(quad),
                            "level": "word", "engines": ["rapidocr"]})
    return out


def _tesseract(png: bytes) -> list[dict[str, Any]]:
    import pytesseract
    from PIL import Image

    cmd = tesseract_cmd()
    if not cmd:
        raise RuntimeError("tesseract not installed")
    with _TESS_LOCK:
        pytesseract.pytesseract.tesseract_cmd = cmd
        img = Image.open(io.BytesIO(png)).convert("RGB")
        data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT, config="--psm 11", timeout=60)
    out: list[dict[str, Any]] = []
    lines: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    for i, text in enumerate(data.get("text", [])):
        text = (text or "").strip()
        try:
            conf = float(data["conf"][i])
        except (ValueError, KeyError, IndexError):
            conf = -1
        if not text or conf < 45:
            continue
        box = [int(data["left"][i]), int(data["top"][i]), int(data["width"][i]), int(data["height"][i])]
        word = {"text": text, "conf": round(conf / 100.0, 4), "box": box, "level": "word", "engines": ["tesseract"]}
        out.append(word)
        key = (int(data["block_num"][i]), int(data["par_num"][i]), int(data["line_num"][i]))
        lines.setdefault(key, []).append(word)
    for words in lines.values():
        if len(words) < 2:
            continue
        x1 = min(w["box"][0] for w in words)
        y1 = min(w["box"][1] for w in words)
        x2 = max(w["box"][0] + w["box"][2] for w in words)
        y2 = max(w["box"][1] + w["box"][3] for w in words)
        out.append({"text": " ".join(w["text"] for w in words), "conf": min(w["conf"] for w in words),
                    "box": [x1, y1, x2 - x1, y2 - y1], "level": "line", "engines": ["tesseract"]})
    return out


def merge_engines(primary: list[dict[str, Any]], secondary: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add ``secondary`` boxes; boxes both engines read alike are merged and marked as agreeing."""
    merged = [dict(b) for b in primary]
    for b in secondary:
        twin = next((m for m in merged if m["level"] == b["level"] and iou(m["box"], b["box"]) > 0.45
                     and text_similarity(m["text"], b["text"]) >= 0.8), None)
        if twin is not None:
            engines = sorted(set(twin.get("engines", [])) | set(b.get("engines", [])))
            twin["engines"] = engines
            twin["conf"] = round(min(0.999, max(float(twin["conf"]), float(b["conf"])) + 0.05), 4)
        else:
            merged.append(dict(b))
    return merged


async def run_ocr(png: bytes, *, words: bool = True, use_tesseract: bool = True) -> dict[str, Any]:
    started = time.monotonic()
    status = engines_status()
    async with _semaphore():
        tasks: dict[str, Any] = {"rapidocr": asyncio.to_thread(_rapid, png, words)}
        if use_tesseract and status.get("tesseract", {}).get("available"):
            tasks["tesseract"] = asyncio.to_thread(_tesseract, png)
        results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    by_engine = dict(zip(tasks.keys(), results, strict=True))
    boxes: list[dict[str, Any]] = []
    for name in ("rapidocr", "tesseract"):
        res = by_engine.get(name)
        if res is None:
            continue
        if isinstance(res, BaseException):
            status.setdefault(name, {})
            status[name] = {"available": False, "reason": f"{type(res).__name__}: {res}"[:200]}
            continue
        status[name] = {**status.get(name, {}), "available": True, "count": len(res)}
        boxes = merge_engines(boxes, res) if boxes else [dict(b) for b in res]
    return {"boxes": boxes, "engines": status, "ms": int((time.monotonic() - started) * 1000)}
