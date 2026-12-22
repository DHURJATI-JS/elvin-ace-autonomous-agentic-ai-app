"""Annotated screenshots (Pillow): numbered boxes over buttons / links / fields + a square grid with cell names.

The numbers are the element ids from ``browser.scan`` (or 1..k candidate numbers for a vision question), so a
person or Gemma vision can say "click 12" or "cell F7". Colours by kind: links cyan, buttons violet, fields green,
everything else amber; the highlighted target gets a thick red frame and a cross-hair.
"""

from __future__ import annotations

import io
from functools import lru_cache
from typing import Any

from app.services.browser.fusion import GRID_CELL, col_name

KIND_COLORS = {
    "link": (34, 211, 238), "button": (124, 92, 255), "submit": (124, 92, 255), "field": (34, 197, 94),
    "select": (34, 197, 94), "file": (34, 197, 94), "checkbox": (34, 197, 94), "radio": (34, 197, 94),
}
DEFAULT_COLOR = (245, 158, 11)
HIGHLIGHT = (239, 68, 68)
MAX_BOXES = 160


@lru_cache(maxsize=4)
def _font(size: int) -> Any:
    from PIL import ImageFont

    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf", "segoeui.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # very old Pillow
        return ImageFont.load_default()


def _text_size(draw: Any, text: str, font: Any) -> tuple[int, int]:
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    return int(right - left), int(bottom - top)


def annotate(png: bytes, boxes: list[dict[str, Any]], *, grid: bool = True, cell: int = GRID_CELL,
             highlight: dict[str, Any] | None = None, label_key: str = "id", fmt: str = "PNG") -> bytes:
    """Draw ``boxes`` ({id, box:[x,y,w,h], kind}) and optionally the grid over the screenshot ``png``."""
    from PIL import Image, ImageDraw

    base = Image.open(io.BytesIO(png)).convert("RGBA")
    width, height = base.size
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    small = _font(10)
    label_font = _font(11)
    if grid and cell >= 12:
        for x in range(0, width, cell):
            draw.line([(x, 0), (x, height)], fill=(255, 255, 255, 38), width=1)
            draw.line([(x + 1, 0), (x + 1, height)], fill=(0, 0, 0, 30), width=1)
        for y in range(0, height, cell):
            draw.line([(0, y), (width, y)], fill=(255, 255, 255, 38), width=1)
            draw.line([(0, y + 1), (width, y + 1)], fill=(0, 0, 0, 30), width=1)
        for i, x in enumerate(range(0, width, cell)):  # column letters along the top edge
            name = col_name(i)
            tw, th = _text_size(draw, name, small)
            draw.rectangle([x + 1, 0, x + tw + 4, th + 3], fill=(0, 0, 0, 120))
            draw.text((x + 2, 0), name, fill=(255, 255, 255, 220), font=small)
        for j, y in enumerate(range(0, height, cell)):  # row numbers along the left edge
            name = str(j + 1)
            tw, th = _text_size(draw, name, small)
            draw.rectangle([0, y + 1, tw + 4, y + th + 4], fill=(0, 0, 0, 120))
            draw.text((1, y + 1), name, fill=(255, 255, 255, 220), font=small)
    taken: list[tuple[int, int, int, int]] = []
    for item in boxes[:MAX_BOXES]:
        box = item.get("box")
        if not box or box[2] <= 1 or box[3] <= 1:
            continue
        x, y, w, h = (int(v) for v in box)
        if x > width or y > height or x + w < 0 or y + h < 0:
            continue
        color = KIND_COLORS.get(str(item.get("kind")), DEFAULT_COLOR)
        draw.rectangle([x, y, x + w, y + h], outline=(*color, 235), width=2)
        draw.rectangle([x + 2, y + 2, x + w - 2, y + h - 2], fill=(*color, 22))
        label = str(item.get(label_key, ""))
        if not label:
            continue
        tw, th = _text_size(draw, label, label_font)
        lx, ly = max(0, x - 1), y - th - 5
        if ly < 0:
            ly = y + 1
        rect = (lx, ly, lx + tw + 6, ly + th + 4)
        for _ in range(6):  # nudge labels that would overlap an earlier label
            if not any(not (rect[2] < t[0] or rect[0] > t[2] or rect[3] < t[1] or rect[1] > t[3]) for t in taken):
                break
            lx += tw + 8
            rect = (lx, ly, lx + tw + 6, ly + th + 4)
        taken.append(rect)
        draw.rounded_rectangle(rect, radius=3, fill=(*color, 240))
        draw.text((rect[0] + 3, rect[1] + 1), label, fill=(255, 255, 255, 255), font=label_font)
    if highlight and highlight.get("box"):
        x, y, w, h = (int(v) for v in highlight["box"])
        draw.rectangle([x - 3, y - 3, x + w + 3, y + h + 3], outline=(*HIGHLIGHT, 255), width=4)
        cx, cy = x + w // 2, y + h // 2
        draw.line([(cx - 14, cy), (cx + 14, cy)], fill=(*HIGHLIGHT, 255), width=2)
        draw.line([(cx, cy - 14), (cx, cy + 14)], fill=(*HIGHLIGHT, 255), width=2)
        if highlight.get("label"):
            text = str(highlight["label"])[:60]
            tw, th = _text_size(draw, text, label_font)
            ty = y + h + 6 if y + h + th + 12 < height else max(0, y - th - 12)
            draw.rounded_rectangle([x - 3, ty, x + tw + 5, ty + th + 6], radius=4, fill=(*HIGHLIGHT, 240))
            draw.text((x + 1, ty + 2), text, fill=(255, 255, 255, 255), font=label_font)
    out = Image.alpha_composite(base, overlay)
    buf = io.BytesIO()
    if fmt.upper() == "JPEG":
        out.convert("RGB").save(buf, format="JPEG", quality=82)
    else:
        out.convert("RGB").save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def crop(png: bytes, box: list[int], pad: int = 40) -> bytes:
    """A close-up of ``box`` (used as an approval preview)."""
    from PIL import Image

    img = Image.open(io.BytesIO(png))
    x, y, w, h = box
    left, top = max(0, x - pad), max(0, y - pad)
    right, bottom = min(img.width, x + w + pad), min(img.height, y + h + pad)
    buf = io.BytesIO()
    img.crop((left, top, right, bottom)).convert("RGB").save(buf, format="PNG")
    return buf.getvalue()
