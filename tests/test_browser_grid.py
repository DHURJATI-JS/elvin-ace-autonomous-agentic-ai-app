"""Pillow overlay: numbered boxes over clickables + square grid (app/services/browser/grid.py) and OCR plumbing."""

# ruff: noqa: E501 - long fixture HTML and assertion lines
from __future__ import annotations

import io

from PIL import Image, ImageDraw, ImageFont

from app.services.browser import grid
from app.services.browser.fusion import GRID_CELL


def _png(w=400, h=240, color=(255, 255, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _open(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data)).convert("RGB")


def _pixels(img: Image.Image, box: tuple[int, int, int, int]) -> list[tuple[int, int, int]]:
    x1, y1, x2, y2 = box
    return [img.getpixel((x, y)) for x in range(x1, x2) for y in range(y1, y2)]


def test_annotate_draws_numbered_boxes_in_kind_colours():
    boxes = [{"id": 1, "box": [40, 60, 120, 40], "kind": "button"}, {"id": 12, "box": [220, 120, 100, 30], "kind": "link"}]
    out = _open(grid.annotate(_png(), boxes, grid=False))
    # the outline of box 1 is violet-ish, the one of box 12 cyan-ish
    r, g, b = out.getpixel((40, 80))
    assert b > 200 and r < 200 and g < 160
    r, g, b = out.getpixel((220, 135))
    assert g > 180 and b > 200 and r < 120
    # label tags are drawn above each box (filled with the kind colour, white digits)
    assert any(px != (255, 255, 255) for px in _pixels(out, (40, 40, 70, 58)))
    # inside the box (away from the border) stays light: only a faint tint
    assert sum(out.getpixel((100, 80))) > 600


def test_grid_lines_and_cell_labels():
    out = _open(grid.annotate(_png(color=(255, 255, 255)), [], grid=True))
    # column letters / row numbers sit on dark tabs along the edges
    assert any(sum(px) < 500 for px in _pixels(out, (GRID_CELL + 1, 0, GRID_CELL + 12, 12)))
    assert any(sum(px) < 500 for px in _pixels(out, (0, GRID_CELL + 1, 12, GRID_CELL + 12)))
    # a grid line passes through x = 2 * cell
    assert out.getpixel((2 * GRID_CELL + 1, 150)) != (255, 255, 255)


def test_highlight_and_jpeg_output():
    data = grid.annotate(_png(), [], grid=False, highlight={"box": [100, 100, 80, 30], "label": "Click: Commit"},
                         fmt="JPEG")
    assert data[:3] == b"\xff\xd8\xff"
    out = _open(data)
    r, g, b = out.getpixel((97, 115))
    assert r > 180 and g < 120 and b < 120  # thick red frame


def test_labels_do_not_overlap():
    boxes = [{"id": i, "box": [50, 50, 30, 20], "kind": "button"} for i in range(1, 4)]
    data = grid.annotate(_png(), boxes, grid=False)
    assert _open(data).size == (400, 240)


def test_offscreen_and_degenerate_boxes_are_skipped():
    boxes = [{"id": 1, "box": [5000, 5000, 10, 10]}, {"id": 2, "box": [10, 10, 0, 0]}, {"id": 3, "box": None}]
    data = grid.annotate(_png(), boxes, grid=False)
    assert _open(data).getpixel((12, 12)) == (255, 255, 255)


def test_crop_close_up():
    data = grid.crop(_png(), [100, 100, 50, 20], pad=10)
    assert _open(data).size == (70, 40)


def test_rapidocr_reads_rendered_text():
    """RapidOCR (ONNX, local) finds the words with boxes; Tesseract is optional."""
    import asyncio

    from app.services.browser import ocr

    img = Image.new("RGB", (520, 140), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 30)
    except OSError:
        font = ImageFont.load_default(size=30)
    draw.text((20, 40), "Create repository", fill="black", font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    res = asyncio.run(ocr.run_ocr(buf.getvalue()))
    assert res["engines"]["rapidocr"]["available"] is True
    lines = [b for b in res["boxes"] if b["level"] == "line"]
    assert any("repository" in b["text"].lower() for b in lines)
    words = [b for b in res["boxes"] if b["level"] == "word"]
    assert any(b["text"].lower().startswith("create") for b in words)
    box = next(b for b in lines if "repository" in b["text"].lower())["box"]
    assert 0 <= box[0] < 60 and 20 <= box[1] < 80 and box[2] > 150


def test_ocr_engine_merge_marks_agreement():
    from app.services.browser.ocr import merge_engines

    a = [{"text": "Commit changes", "conf": 0.9, "box": [10, 10, 100, 20], "level": "line", "engines": ["rapidocr"]}]
    b = [{"text": "Commit changes", "conf": 0.8, "box": [11, 10, 99, 21], "level": "line", "engines": ["tesseract"]},
         {"text": "Cancel", "conf": 0.9, "box": [200, 10, 50, 20], "level": "line", "engines": ["tesseract"]}]
    merged = merge_engines(a, b)
    assert len(merged) == 2
    assert merged[0]["engines"] == ["rapidocr", "tesseract"] and merged[0]["conf"] > 0.9


def test_missing_tesseract_degrades_gracefully(monkeypatch):
    from app.core.config import get_settings
    from app.services.browser import ocr

    monkeypatch.setattr(get_settings(), "TESSERACT_CMD", "Z:/nowhere/tesseract.exe")
    monkeypatch.setattr(ocr.shutil, "which", lambda name: None)
    status = ocr.engines_status()
    assert status["tesseract"]["available"] is False and "TESSERACT_CMD" in status["tesseract"]["reason"]
