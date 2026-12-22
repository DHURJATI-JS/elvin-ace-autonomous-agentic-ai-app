"""RapidOCR (ONNX, CPU, offline models) wrapper: text + normalised boxes for charts, drawings and receipts.

The engine is created lazily once per process and runs in a worker thread (one image at a time) so the event loop
never blocks. ``available()`` tells callers when OCR cannot run (they then rely on AI vision alone, and say so).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

_ENGINE: Any = None
_ENGINE_ERROR: str | None = None
_LOCK = threading.Lock()
_SEMS: dict[int, asyncio.Semaphore] = {}  # one per event loop (tests run several loops)
MAX_LINES = 400


def _engine() -> Any:
    global _ENGINE, _ENGINE_ERROR
    if _ENGINE is not None or _ENGINE_ERROR is not None:
        return _ENGINE
    with _LOCK:
        if _ENGINE is None and _ENGINE_ERROR is None:
            try:
                for name in ("RapidOCR", "rapidocr"):
                    logging.getLogger(name).setLevel(logging.WARNING)
                from rapidocr import RapidOCR

                _ENGINE = RapidOCR()
            except Exception as exc:  # noqa: BLE001 - missing package / models / onnxruntime
                _ENGINE_ERROR = f"{type(exc).__name__}: {exc}"[:300]
                logger.warning("RapidOCR unavailable: %s", _ENGINE_ERROR)
    return _ENGINE


def available() -> tuple[bool, str]:
    eng = _engine()
    return (eng is not None, _ENGINE_ERROR or "")


def read_image(image: Any) -> list[dict[str, Any]]:
    """OCR a PIL image -> ``[{"text", "conf", "box": [x0, y0, x1, y1]}]`` (box normalised 0..1), reading order."""
    import numpy as np

    eng = _engine()
    if eng is None:
        return []
    img = image.convert("RGB")
    w, h = img.size
    result = eng(np.asarray(img))
    boxes = getattr(result, "boxes", None)
    txts = getattr(result, "txts", None)
    scores = getattr(result, "scores", None)
    if boxes is None or txts is None:
        return []
    lines: list[dict[str, Any]] = []
    for box, text, score in zip(boxes, txts, scores if scores is not None else [1.0] * len(txts), strict=False):
        text = str(text or "").strip()
        if not text:
            continue
        pts = np.asarray(box, dtype=float).reshape(-1, 2)
        x0, y0 = pts.min(axis=0)
        x1, y1 = pts.max(axis=0)
        lines.append({"text": text[:200], "conf": round(float(score), 3),
                      "box": [round(max(0.0, x0 / w), 4), round(max(0.0, y0 / h), 4),
                              round(min(1.0, x1 / w), 4), round(min(1.0, y1 / h), 4)]})
    lines.sort(key=lambda r: (round(r["box"][1] * 40), r["box"][0]))
    return lines[:MAX_LINES]


async def read(image: Any) -> list[dict[str, Any]]:
    loop_id = id(asyncio.get_running_loop())
    sem = _SEMS.get(loop_id)
    if sem is None:
        sem = _SEMS[loop_id] = asyncio.Semaphore(1)
    async with sem:
        try:
            return await asyncio.to_thread(read_image, image)
        except Exception as exc:  # noqa: BLE001 - OCR is a helper: never break the caller
            logger.warning("OCR failed: %s", exc)
            return []


def as_text(lines: list[dict[str, Any]], limit: int = 4000) -> str:
    """Join OCR boxes into reading-order text lines (boxes on the same row share a line)."""
    rows: list[list[dict[str, Any]]] = []
    for item in lines:
        cy = (item["box"][1] + item["box"][3]) / 2
        if rows:
            last = rows[-1]
            ly = sum((r["box"][1] + r["box"][3]) / 2 for r in last) / len(last)
            height = max(0.01, max(r["box"][3] - r["box"][1] for r in last))
            if abs(cy - ly) < height * 0.6:
                last.append(item)
                continue
        rows.append([item])
    text = "\n".join("  ".join(r["text"] for r in sorted(row, key=lambda r: r["box"][0])) for row in rows)
    return text[:limit]


def compact_boxes(lines: list[dict[str, Any]], limit: int = 120) -> str:
    """'text @ (x, y)' list (centre, 0..100) - lets a model map axis labels and numbers to positions."""
    out = []
    for item in lines[:limit]:
        x0, y0, x1, y1 = item["box"]
        out.append(f"{item['text']} @({(x0 + x1) * 50:.0f},{(y0 + y1) * 50:.0f})")
    return "; ".join(out)
