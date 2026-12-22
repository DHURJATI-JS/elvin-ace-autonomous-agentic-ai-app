"""Word (.docx) export and import for office documents (.edoc).

* :func:`export_docx` - headings, paragraphs with formatted runs (bold/italic/underline/strike/colour/highlight/
  size/font/links), lists (bullets & numbers, levels, numbering restarts per list), quotes, tables (header row,
  shading, alignment, column widths), pictures (crop + rotation applied with Pillow), drawings (shapes, text boxes,
  tables, pictures and charts rasterised with Pillow), page breaks, dividers, page size / margins, the page colour
  (custom or the theme's paper - dark themes give a dark page) and the background picture (Word page backgrounds
  cannot be transparent, so the picture is pre-blended with the page colour at its strength) and the document theme
  (fonts and colours).
* :func:`import_docx` - walks the body in order (paragraphs, tables, content controls), maps styles to headings /
  lists / quotes, keeps run formatting, alignment, page breaks, tables and inline pictures. Pictures are returned
  separately (``src = "pending:<key>"``) so the caller can store them in the workspace first.

Both functions are synchronous (the caller runs them in a worker thread).
"""

# python-docx exposes the underlying XML only through underscore attributes (_p, _r, _tc, ...).
# ruff: noqa: SLF001

from __future__ import annotations

import contextlib
import io
import logging
import math
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_COLOR_INDEX
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Mm, Pt, RGBColor
from docx.table import Table
from docx.text.hyperlink import Hyperlink
from docx.text.paragraph import Paragraph
from docx.text.run import Run
from lxml import etree
from PIL import Image, ImageDraw, ImageFont, ImageOps

from app.services.office import model

logger = logging.getLogger(__name__)

PX_PER_INCH = 96
EMU_PER_PX = 9525
_ALIGN = {"left": WD_ALIGN_PARAGRAPH.LEFT, "center": WD_ALIGN_PARAGRAPH.CENTER,
          "right": WD_ALIGN_PARAGRAPH.RIGHT, "justify": WD_ALIGN_PARAGRAPH.JUSTIFY}
_ALIGN_BACK = {WD_ALIGN_PARAGRAPH.LEFT: "left", WD_ALIGN_PARAGRAPH.CENTER: "center",
               WD_ALIGN_PARAGRAPH.RIGHT: "right", WD_ALIGN_PARAGRAPH.JUSTIFY: "justify",
               WD_ALIGN_PARAGRAPH.DISTRIBUTE: "justify"}
_RPR_AFTER_SHD = ("w:fitText", "w:vertAlign", "w:rtl", "w:cs", "w:em", "w:lang", "w:eastAsianLayout",
                  "w:specVanish", "w:oMath")
_TCPR_AFTER_SHD = ("w:noWrap", "w:tcMar", "w:textDirection", "w:tcFitText", "w:vAlign", "w:hideMark", "w:headers",
                   "w:cellIns", "w:cellDel", "w:cellMerge", "w:tcPrChange")
_PPR_AFTER_BDR = ("w:shd", "w:tabs", "w:suppressAutoHyphens", "w:kinsoku", "w:wordWrap", "w:overflowPunct",
                  "w:topLinePunct", "w:autoSpaceDE", "w:autoSpaceDN", "w:bidi", "w:adjustRightInd", "w:snapToGrid",
                  "w:spacing", "w:ind", "w:contextualSpacing", "w:mirrorIndents", "w:suppressOverlap", "w:jc",
                  "w:textDirection", "w:textAlignment", "w:textboxTightWrap", "w:outlineLvl", "w:divId",
                  "w:cnfStyle", "w:rPr", "w:sectPr", "w:pPrChange")
_HIGHLIGHT_HEX = {WD_COLOR_INDEX.YELLOW: "#ffff00", WD_COLOR_INDEX.BRIGHT_GREEN: "#00ff00",
                  WD_COLOR_INDEX.TURQUOISE: "#00ffff", WD_COLOR_INDEX.PINK: "#ff00ff", WD_COLOR_INDEX.BLUE: "#0000ff",
                  WD_COLOR_INDEX.RED: "#ff0000", WD_COLOR_INDEX.DARK_BLUE: "#000080", WD_COLOR_INDEX.TEAL: "#008080",
                  WD_COLOR_INDEX.GREEN: "#008000", WD_COLOR_INDEX.VIOLET: "#800080",
                  WD_COLOR_INDEX.DARK_RED: "#800000", WD_COLOR_INDEX.DARK_YELLOW: "#808000",
                  WD_COLOR_INDEX.GRAY_50: "#808080", WD_COLOR_INDEX.GRAY_25: "#c0c0c0",
                  WD_COLOR_INDEX.BLACK: "#000000"}
_HREF_RE = re.compile(model.HREF_PATTERN)
_HEX_RE = re.compile(r"^[0-9A-Fa-f]{6}$")
_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
VML = "urn:schemas-microsoft-com:vml"
VML_OFFICE = "urn:schemas-microsoft-com:office:office"
BG_DPI_SCALE = 150 / 96  # the blended page picture is rendered at 150 dpi
BG_TITLE = "Elvin Ace background"


def xml_safe(text: Any) -> str:
    """Text without the control characters XML cannot hold (they would make the export fail)."""
    return _XML_BAD.sub("", str(text))


# =========================================================================== images (shared with pptx_io)
_PIL_TO_EXT = {"PNG": "png", "JPEG": "jpg", "GIF": "gif", "BMP": "bmp", "WEBP": "webp"}


def normalize_image(blob: bytes, ext_hint: str = "") -> tuple[bytes, str] | None:
    """A picture as (bytes, ext) with ext in png/jpg/gif/bmp/webp; other formats (EMF/WMF/TIFF...) are converted
    to PNG with Pillow. None when the bytes are not a readable picture."""
    try:
        with Image.open(io.BytesIO(blob)) as im:
            fmt = (im.format or "").upper()
            if fmt in _PIL_TO_EXT:
                im.verify()
                return blob, _PIL_TO_EXT[fmt]
            im.load()
            converted = im.convert("RGBA")
    except Exception:  # noqa: BLE001 - Pillow raises many error types for foreign pictures
        logger.debug("unreadable picture (%s) skipped", ext_hint)
        return None
    out = io.BytesIO()
    converted.save(out, "PNG", optimize=True)
    return out.getvalue(), "png"


def _office_picture(blob: bytes) -> bytes | None:
    """Bytes Word/PowerPoint can embed (PNG/JPEG/GIF/BMP kept, WebP and others converted to PNG)."""
    norm = normalize_image(blob)
    if norm is None:
        return None
    data, ext = norm
    if ext == "webp":
        with Image.open(io.BytesIO(data)) as im:
            out = io.BytesIO()
            im.convert("RGBA").save(out, "PNG", optimize=True)
            return out.getvalue()
    return data


def _rgba(color: str | None, alpha: float = 1.0) -> tuple[int, int, int, int] | None:
    h = model.hex6(color)
    if not h:
        return None
    a = 255
    if color and color.startswith("#") and len(color) == 9:
        a = int(color[7:9], 16)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), int(a * max(0.0, min(1.0, alpha)))


_FONT_DIRS = (Path("C:/Windows/Fonts"), Path("/usr/share/fonts/truetype/dejavu"), Path("/usr/share/fonts/TTF"),
              Path("/Library/Fonts"), Path("/System/Library/Fonts/Supplemental"))
_FONT_FILES = {
    (False, False): ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf", "Arial.ttf"),
    (True, False): ("segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf", "Arial Bold.ttf"),
    (False, True): ("segoeuii.ttf", "ariali.ttf", "DejaVuSans-Oblique.ttf", "Arial Italic.ttf"),
    (True, True): ("segoeuiz.ttf", "arialbi.ttf", "DejaVuSans-BoldOblique.ttf", "Arial Bold Italic.ttf"),
}


@lru_cache(maxsize=96)
def pil_font(size: int, bold: bool = False, italic: bool = False) -> Any:
    size = max(4, min(600, int(size)))
    for name in _FONT_FILES[(bold, italic)]:
        for folder in _FONT_DIRS:
            path = folder / name
            if path.is_file():
                try:
                    return ImageFont.truetype(str(path), size)
                except OSError:
                    continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # very old Pillow
        return ImageFont.load_default()


def _wrap(text: str, font: Any, max_w: float, draw: ImageDraw.ImageDraw) -> list[str]:
    if not text:
        return [""]
    lines: list[str] = []
    current = ""
    for word in text.split(" "):
        candidate = f"{current} {word}" if current else word
        if draw.textlength(candidate, font=font) <= max_w or not current:
            current = candidate
            while draw.textlength(current, font=font) > max_w and len(current) > 1:
                cut = len(current) - 1
                while cut > 1 and draw.textlength(current[:cut], font=font) > max_w:
                    cut -= 1
                lines.append(current[:cut])
                current = current[cut:]
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def draw_paragraphs(layer: Image.Image, paras: list[dict[str, Any]] | None, style: dict[str, Any],
                    theme: dict[str, Any], scale: float, *, align: str = "left", valign: str = "top") -> None:
    """Text of a text box / shape (first run of each paragraph sets its formatting)."""
    if not paras:
        return
    draw = ImageDraw.Draw(layer)
    w, h = layer.size
    pad = float(style.get("pad", 8) or 0) * scale
    fs = float(style.get("fs") or 24)
    lh = float(style.get("lh") or 1.25)
    font_key = style.get("font") or "body"
    base = (model.resolve_color(style.get("color"), theme)
            or (theme.get("title") if font_key == "heading" else theme.get("text")) or "#111827")
    lines: list[tuple[str, Any, tuple[int, int, int, int], str, float, float]] = []
    number = 0
    for p in paras:
        runs = p.get("runs") or []
        text = "".join(str(r.get("t", "")) for r in runs)
        first = runs[0] if runs else {}
        size = float(first.get("sz") or fs) * scale
        font = pil_font(round(size), bool(first.get("b") or style.get("bold")),
                        bool(first.get("i") or style.get("italic")))
        color = _rgba(model.resolve_color(first.get("c"), theme) or base) or (17, 24, 39, 255)
        bullet = p.get("bullet")
        if bullet == "num":
            number += 1
            prefix = f"{number}. "
        else:
            prefix = "\u2022 " if bullet else ""
        indent = int(p.get("level") or 0) * size
        palign = p.get("align") or style.get("align") or align
        for chunk in (prefix + text).split("\n"):
            for line in _wrap(chunk, font, max(8.0, w - 2 * pad - indent), draw):
                lines.append((line, font, color, palign, size * lh, indent))
    total = sum(item[4] for item in lines)
    v = style.get("valign") or valign
    y = pad if v == "top" else (h - total) / 2 if v == "middle" else h - pad - total
    for text, font, color, palign, line_h, indent in lines:
        tw = draw.textlength(text, font=font)
        if palign == "center":
            x = (w - tw) / 2
        elif palign == "right":
            x = w - pad - tw
        else:
            x = pad + indent
        fsize = getattr(font, "size", line_h / 1.25)
        draw.text((x, y + (line_h - fsize) / 2), text, font=font, fill=color)
        y += line_h


def _polygon(shape: str, w: float, h: float) -> list[tuple[float, float]] | None:
    if shape == "triangle":
        return [(w / 2, 0), (w, h), (0, h)]
    if shape == "diamond":
        return [(w / 2, 0), (w, h / 2), (w / 2, h), (0, h / 2)]
    if shape == "pentagon":
        return [(w / 2, 0), (w, h * 0.38), (w * 0.81, h), (w * 0.19, h), (0, h * 0.38)]
    if shape == "hexagon":
        return [(w * 0.25, 0), (w * 0.75, 0), (w, h / 2), (w * 0.75, h), (w * 0.25, h), (0, h / 2)]
    if shape == "star":
        pts = []
        for k in range(10):
            ang = -math.pi / 2 + k * math.pi / 5
            r = 1.0 if k % 2 == 0 else 0.382
            pts.append((w / 2 + math.cos(ang) * r * w / 2, h / 2 + math.sin(ang) * r * h / 2))
        return pts
    if shape == "blockArrow":
        return [(0, h * 0.3), (w * 0.6, h * 0.3), (w * 0.6, 0), (w, h / 2), (w * 0.6, h), (w * 0.6, h * 0.7),
                (0, h * 0.7)]
    if shape == "chevron":
        return [(0, 0), (w * 0.75, 0), (w, h / 2), (w * 0.75, h), (0, h), (w * 0.25, h / 2)]
    return None


def _draw_chart(layer: Image.Image, chart: dict[str, Any], theme: dict[str, Any], scale: float) -> None:
    """A simple bar rendering of a chart element (drawings in Word export)."""
    draw = ImageDraw.Draw(layer)
    w, h = layer.size
    text = _rgba(theme.get("text") or "#374151") or (55, 65, 81, 255)
    colors = model.PALETTES.get(chart.get("palette") or "", None) or theme.get("accent") or model.PALETTES["brand"]
    title = str(chart.get("title") or "")
    top = 8 * scale
    if title:
        f = pil_font(round(14 * scale), True)
        draw.text((8 * scale, top), title[:80], font=f, fill=text)
        top += 22 * scale
    series = [s for s in chart.get("series") or [] if s.get("data")]
    values = [v for s in series for v in s.get("data") or [] if isinstance(v, (int, float))]
    if not values:
        return
    hi = max(max(values), 0.0)
    lo = min(min(values), 0.0)
    span = (hi - lo) or 1.0
    left, bottom, right = 10 * scale, h - 10 * scale, w - 10 * scale
    n = max(len(s.get("data") or []) for s in series)
    group = (right - left) / max(1, n)
    bar = group * 0.8 / max(1, len(series))
    zero = bottom - (0 - lo) / span * (bottom - top)
    for si, s in enumerate(series):
        fill = _rgba(colors[si % len(colors)]) or (124, 92, 255, 255)
        for i, v in enumerate(s.get("data") or []):
            if not isinstance(v, (int, float)):
                continue
            x0 = left + i * group + group * 0.1 + si * bar
            y = bottom - (v - lo) / span * (bottom - top)
            draw.rectangle([x0, min(y, zero), x0 + bar * 0.92, max(y, zero)], fill=fill)
    draw.line([(left, zero), (right, zero)], fill=text, width=max(1, round(scale)))


def _draw_table(layer: Image.Image, el: dict[str, Any], theme: dict[str, Any], scale: float) -> None:
    """A table element: header row in the accent colour, optional banded rows, grid lines, cell text."""
    rows = [r for r in el.get("rows") or [] if r]
    if not rows:
        return
    draw = ImageDraw.Draw(layer)
    w, h = layer.size
    ncols = max(len(r) for r in rows)
    widths = [float(x) for x in el.get("widths") or [] if isinstance(x, (int, float))]
    if len(widths) != ncols or sum(widths) <= 0:
        widths = [1.0] * ncols
    xs = [0.0]
    for frac in widths:
        xs.append(xs[-1] + w * frac / sum(widths))
    row_h = h / len(rows)
    style = el.get("style") or {}
    header_fill = _rgba(model.resolve_color(el.get("fill") or "@accent1", theme)) or (124, 92, 255, 255)
    grid = _rgba(model.resolve_color(el.get("stroke"), theme)) or (127, 127, 127, 140)
    band = (header_fill[0], header_fill[1], header_fill[2], 34)
    text = _rgba(model.resolve_color(style.get("color"), theme) or theme.get("text")) or (17, 24, 39, 255)
    fs = float(style.get("fs") or 20) * scale
    for ri, row in enumerate(rows):
        top = ri * row_h
        is_head = bool(el.get("header")) and ri == 0
        for ci in range(ncols):
            cell = row[ci] if ci < len(row) else {"runs": []}
            box = [xs[ci], top, xs[ci + 1], top + row_h]
            fill = _rgba(model.resolve_color(cell.get("bg"), theme)) or (
                header_fill if is_head else band if el.get("banded") and ri % 2 == (1 if el.get("header") else 0)
                else None)
            if fill:
                draw.rectangle(box, fill=fill)
            draw.rectangle(box, outline=grid, width=max(1, round(scale)))
            runs = cell.get("runs") or []
            content = "".join(str(r.get("t", "")) for r in runs).replace("\n", " ")
            if not content:
                continue
            first = runs[0] if runs else {}
            font = pil_font(round(float(first.get("sz") or 0) * scale or fs), bool(first.get("b") or is_head),
                            bool(first.get("i")))
            color = (255, 255, 255, 255) if is_head and fill == header_fill else text
            pad = 6 * scale
            line = _wrap(content, font, max(8.0, box[2] - box[0] - 2 * pad), draw)[0]
            tw = draw.textlength(line, font=font)
            align = cell.get("align") or ("center" if is_head else "left")
            x = box[0] + pad if align not in ("center", "right") else (
                (box[0] + box[2] - tw) / 2 if align == "center" else box[2] - pad - tw)
            fsize = getattr(font, "size", fs)
            draw.text((x, top + (row_h - fsize) / 2), line, font=font, fill=color)


def render_element(el: dict[str, Any], theme: dict[str, Any], media: dict[str, bytes],
                   scale: float = 2.0) -> Image.Image | None:
    """One canvas element as an RGBA layer (rotation applied, size = rotated bounding box)."""
    w = max(1, round(float(el.get("w") or 0) * scale))
    h = max(1, round(float(el.get("h") or 0) * scale))
    if w * h > 40_000_000:
        return None
    kind = el.get("type")
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    style = el.get("style") or {}
    if kind == "shape":
        shape = el.get("shape") or "rect"
        fill = _rgba(model.resolve_color(el.get("fill"), theme))
        stroke = _rgba(model.resolve_color(el.get("stroke"), theme))
        sw = max(0, round(float(el.get("sw") or 0) * scale))
        if shape in ("line", "arrow"):
            col = stroke or fill or _rgba(theme.get("text")) or (17, 24, 39, 255)
            lw = max(1, sw or round(2 * scale))
            y = h / 2
            head = min(w * 0.4, lw * 3 + 8 * scale) if shape == "arrow" else 0
            draw.line([(0, y), (w - head * 0.7 if head else w, y)], fill=col, width=lw)
            if head:
                draw.polygon([(w, y), (w - head, y - head * 0.55), (w - head, y + head * 0.55)], fill=col)
        else:
            outline = stroke if sw else None
            if shape == "ellipse":
                draw.ellipse([0, 0, w - 1, h - 1], fill=fill, outline=outline, width=sw or 1)
            elif shape == "roundRect":
                radius = min(min(w, h) / 2, float(el.get("radius") or 16) * scale)
                draw.rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=fill, outline=outline,
                                       width=sw or 1)
            else:
                pts = _polygon(shape, w - 1, h - 1)
                if pts is None:
                    draw.rectangle([0, 0, w - 1, h - 1], fill=fill, outline=outline, width=sw or 1)
                else:
                    draw.polygon(pts, fill=fill, outline=outline, width=sw or 1)
        if el.get("flipH"):
            layer = layer.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        if el.get("flipV"):
            layer = layer.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        if el.get("paras"):
            draw_paragraphs(layer, el.get("paras"), style, theme, scale, align="center", valign="middle")
    elif kind == "text":
        bg = _rgba(model.resolve_color(style.get("fill"), theme))
        if bg:
            draw.rectangle([0, 0, w, h], fill=bg)
        draw_paragraphs(layer, el.get("paras"), style, theme, scale)
    elif kind == "image":
        data = media.get(el.get("src") or "")
        if not data:
            return None
        try:
            with Image.open(io.BytesIO(data)) as src:
                img = _crop(src.convert("RGBA"), el.get("crop"))
                img = img.resize((w, h), Image.Resampling.LANCZOS)
        except Exception:  # noqa: BLE001 - Pillow raises many error types for foreign pictures
            return None
        if el.get("flipH"):
            img = img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        if el.get("flipV"):
            img = img.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        layer = img
    elif kind == "chart":
        _draw_chart(layer, el.get("chart") or {}, theme, scale)
    elif kind == "table":
        _draw_table(layer, el, theme, scale)
    else:
        return None
    op = float(el["op"]) if el.get("op") is not None else 1.0
    if op < 1:
        alpha = layer.getchannel("A").point(lambda a: int(a * max(0.0, op)))
        layer.putalpha(alpha)
    rot = float(el.get("rot") or 0) % 360
    if rot:
        layer = layer.rotate(-rot, expand=True, resample=Image.Resampling.BICUBIC)
    return layer


def _composite(canvas: Image.Image, layer: Image.Image, cx: float, cy: float) -> None:
    lw, lh = layer.size
    ox, oy = round(cx - lw / 2), round(cy - lh / 2)
    x0, y0 = max(0, ox), max(0, oy)
    x1, y1 = min(canvas.width, ox + lw), min(canvas.height, oy + lh)
    if x1 <= x0 or y1 <= y0:
        return
    canvas.alpha_composite(layer.crop((x0 - ox, y0 - oy, x1 - ox, y1 - oy)), dest=(x0, y0))


def render_drawing(block: dict[str, Any], theme: dict[str, Any], media: dict[str, bytes], width_px: float,
                   scale: float = 2.0) -> bytes:
    """PNG of a drawing block (elements in z-order, transparent background)."""
    width = max(1, round(width_px * scale))
    height = max(1, round(float(block.get("h") or 200) * scale))
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    for el in block.get("elements") or []:
        try:
            layer = render_element(el, theme, media, scale)
        except Exception:
            logger.debug("drawing element %s not rendered", el.get("id"), exc_info=True)
            continue
        if layer is None:
            continue
        cx = (float(el.get("x") or 0) + float(el.get("w") or 0) / 2) * scale
        cy = (float(el.get("y") or 0) + float(el.get("h") or 0) / 2) * scale
        _composite(canvas, layer, cx, cy)
    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()


def _crop(img: Image.Image, crop: dict[str, Any] | None) -> Image.Image:
    if not crop:
        return img
    w, h = img.size
    left = w * min(0.95, max(0.0, float(crop.get("l") or 0)))
    top = h * min(0.95, max(0.0, float(crop.get("t") or 0)))
    right = w * (1 - min(0.95, max(0.0, float(crop.get("r") or 0))))
    bottom = h * (1 - min(0.95, max(0.0, float(crop.get("b") or 0))))
    if right - left < 1 or bottom - top < 1:
        return img
    return img.crop((round(left), round(top), round(right), round(bottom)))


# =========================================================================== export
class _Out:
    def __init__(self, d: Any, theme: dict[str, Any], media: dict[str, bytes], content_px: float) -> None:
        self.d = d
        self.theme = theme
        self.media = media
        self.content_px = content_px


def _strip_theme_fonts(rfonts: Any) -> None:
    for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
        rfonts.attrib.pop(qn(attr), None)


def _set_font_name(element: Any, name: str) -> None:
    """Font name on a run (CT_R) or a style (CT_Style), overriding theme fonts."""
    rpr = element.get_or_add_rPr()
    rfonts = rpr.get_or_add_rFonts()
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        rfonts.set(qn(attr), name)
    _strip_theme_fonts(rfonts)


def _style_fonts(d: Any, theme: dict[str, Any]) -> None:
    body = model.font_office("body", theme)
    heading = model.font_office("heading", theme)
    text = model.hex6(theme.get("text"))
    title = model.hex6(theme.get("title"))
    normal = d.styles["Normal"]
    _set_font_name(normal.element, body)
    normal.font.size = Pt(11)
    if text:
        normal.font.color.rgb = RGBColor.from_string(text)
    for name in ("Title", "Heading 1", "Heading 2", "Heading 3", "Subtitle"):
        try:
            st = d.styles[name]
        except KeyError:
            continue
        _set_font_name(st.element, heading)
        if title:
            st.font.color.rgb = RGBColor.from_string(title)


def is_dark(hex_: str | None) -> bool:
    """A dark colour (light text reads better on it)."""
    h = model.hex6(f"#{hex_}" if hex_ and not hex_.startswith("#") else hex_)
    if not h:
        return False
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return lum < 0.4


def blend_background(data: bytes, paper_hex: str, strength: float, size: tuple[int, int]) -> bytes | None:
    """The page picture fitted to the page and pre-blended with the page colour (``strength`` 0..1 = how much of
    the picture shows; Word page backgrounds cannot be transparent). JPEG bytes, None for an unreadable picture."""
    try:
        with Image.open(io.BytesIO(data)) as src:
            src.load()
            picture = ImageOps.fit(src.convert("RGB"), size, method=Image.Resampling.LANCZOS)
    except Exception:  # noqa: BLE001 - Pillow raises many error types for foreign pictures
        return None
    blended = Image.blend(Image.new("RGB", size, f"#{paper_hex}"), picture, max(0.0, min(1.0, strength)))
    buf = io.BytesIO()
    blended.save(buf, "JPEG", quality=86, optimize=True, progressive=True)
    return buf.getvalue()


def _page_background(d: Any, hex_: str, picture: bytes | None = None) -> None:
    """Page colour (+ a page-filling background picture) and Word's "show background" setting."""
    bg = OxmlElement("w:background")
    bg.set(qn("w:color"), hex_)
    d.element.insert(0, bg)  # inserted first, so the v:/o: prefixes of the document root resolve below
    if picture is not None:
        rid, _image = d.part.get_or_add_image(io.BytesIO(picture))
        shape = etree.SubElement(bg, f"{{{VML}}}background")
        shape.set("id", "_x0000_s1025")
        shape.set(f"{{{VML_OFFICE}}}bwmode", "white")
        shape.set(f"{{{VML_OFFICE}}}targetscreensize", "1024,768")
        fill = etree.SubElement(shape, f"{{{VML}}}fill")
        fill.set(qn("r:id"), rid)
        fill.set(f"{{{VML_OFFICE}}}title", BG_TITLE)
        fill.set("recolor", "t")
        fill.set("type", "frame")
    settings = d.settings.element
    if settings.find(qn("w:displayBackgroundShape")) is not None:
        return
    show = OxmlElement("w:displayBackgroundShape")
    zoom = settings.find(qn("w:zoom"))
    if zoom is not None:
        zoom.addnext(show)
    else:
        settings.insert(0, show)


def _dark_table_borders(d: Any, color: str) -> None:
    """Visible grid lines of "Table Grid" on a dark page."""
    with contextlib.suppress(KeyError):
        borders = d.styles["Table Grid"].element.find(".//" + qn("w:tblBorders"))
        if borders is not None:
            for edge in borders:
                edge.set(qn("w:color"), color)


def _shade(parent: Any, hex_: str, successors: tuple[str, ...]) -> None:
    for old in parent.findall(qn("w:shd")):
        parent.remove(old)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_)
    parent.insert_element_before(shd, *successors)


def _hyperlink_run(p: Paragraph, text: str, url: str) -> Run:
    r_id = p.part.relate_to(url, RT.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), r_id)
    r = OxmlElement("w:r")
    link.append(r)
    p._p.append(link)
    run = Run(r, p)
    run.text = text
    run.font.underline = True
    run.font.color.rgb = RGBColor(0x25, 0x63, 0xEB)
    return run


def _add_runs(out: _Out, p: Paragraph, runs: list[dict[str, Any]] | None, *, bold: bool = False) -> None:
    for r in runs or []:
        text = xml_safe(r.get("t", ""))
        if not text:
            continue
        href = str(r.get("href") or "")
        run = _hyperlink_run(p, text, href) if re.match(r"^(https?://|mailto:)", href) else p.add_run(text)
        if r.get("b") or bold:
            run.bold = True
        if r.get("i"):
            run.italic = True
        if r.get("u"):
            run.underline = True
        if r.get("s"):
            run.font.strike = True
        color = model.hex6(model.resolve_color(r.get("c"), out.theme))
        if color:
            run.font.color.rgb = RGBColor.from_string(color)
        if r.get("sz"):
            run.font.size = Pt(max(1.0, min(1600.0, float(r["sz"]) * 0.75)))
        if r.get("f"):
            _set_font_name(run._r, model.font_office(r["f"], out.theme))
        bg = model.hex6(model.resolve_color(r.get("bg"), out.theme))
        if bg:
            _shade(run._r.get_or_add_rPr(), bg, _RPR_AFTER_SHD)


def _align(p: Paragraph, align: str | None) -> None:
    if align in _ALIGN:
        p.alignment = _ALIGN[align]


def _restart_numbering(d: Any, style_name: str) -> int | None:
    """A new numbering instance (starting at 1) for an ordered list, so each list restarts its count."""
    try:
        numbering = d.part.numbering_part.element
        num_id = d.styles[style_name].element.pPr.numPr.numId.val
        abstract_id = numbering.num_having_numId(num_id).abstractNumId.val
        new = numbering.add_num(abstract_id)
        new.add_lvlOverride(ilvl=0).add_startOverride(1)
        return int(new.numId)
    except (AttributeError, KeyError, ValueError, TypeError):
        return None


def _list_style(d: Any, ordered: bool, level: int) -> str:
    base = "List Number" if ordered else "List Bullet"
    name = base if level <= 0 else f"{base} {min(3, level + 1)}"
    try:
        d.styles[name]
        return name
    except KeyError:
        return base


def _write_list(out: _Out, b: dict[str, Any]) -> None:
    ordered = bool(b.get("ordered"))
    num_id = _restart_numbering(out.d, "List Number") if ordered else None
    for item in b.get("items") or []:
        level = int(item.get("level") or 0)
        p = out.d.add_paragraph(style=_list_style(out.d, ordered, level))
        if num_id is not None and level == 0:
            num_pr = p._p.get_or_add_pPr().get_or_add_numPr()
            num_pr.get_or_add_ilvl().val = 0
            num_pr.get_or_add_numId().val = num_id
        _add_runs(out, p, item.get("runs"))


def _write_table(out: _Out, b: dict[str, Any]) -> None:
    rows = [r for r in b.get("rows") or [] if r]
    if not rows:
        return
    ncols = max(len(r) for r in rows)
    table = out.d.add_table(rows=len(rows), cols=ncols)
    with contextlib.suppress(KeyError):
        table.style = out.d.styles["Table Grid"]
    header = bool(b.get("header"))
    for ri, row in enumerate(rows):
        for ci in range(ncols):
            data = row[ci] if ci < len(row) else {"runs": []}
            cell = table.cell(ri, ci)
            p = cell.paragraphs[0]
            _add_runs(out, p, data.get("runs"), bold=header and ri == 0)
            _align(p, data.get("align"))
            bg = model.hex6(model.resolve_color(data.get("bg"), out.theme))
            if bg:
                _shade(cell._tc.get_or_add_tcPr(), bg, _TCPR_AFTER_SHD)
    if header:
        tr_pr = table.rows[0]._tr.get_or_add_trPr()
        tr_pr.append(OxmlElement("w:tblHeader"))
    widths = [float(w) for w in b.get("widths") or [] if isinstance(w, (int, float))]
    if len(widths) == ncols and sum(widths) > 0:
        total_in = out.content_px / PX_PER_INCH
        for ci, frac in enumerate(widths):
            for cell in table.columns[ci].cells:
                cell.width = Inches(max(0.2, total_in * frac / sum(widths)))
    out.d.add_paragraph()  # keeps consecutive tables apart (Word would merge them)


def _picture_png(data: bytes, b: dict[str, Any]) -> tuple[bytes, float, float] | None:
    """Embeddable picture with crop/flip/rotation applied, and its display size in px."""
    w_px = float(b.get("w") or 320)
    h_px = float(b.get("h") or 240)
    crop = b.get("crop") or {}
    rot = float(b.get("rot") or 0) % 360
    plain = not any(float(crop.get(k) or 0) for k in "ltrb") and not rot and not b.get("flipH") and not b.get("flipV")
    if plain:
        pic = _office_picture(data)
        return (pic, w_px, h_px) if pic else None
    try:
        with Image.open(io.BytesIO(data)) as src:
            img = _crop(src.convert("RGBA"), crop)
    except Exception:  # noqa: BLE001 - Pillow raises many error types for foreign pictures
        return None
    longest = max(w_px, h_px)
    scale = min(2.0, 2400 / longest) if longest else 1.0
    img = img.resize((max(1, round(w_px * scale)), max(1, round(h_px * scale))), Image.Resampling.LANCZOS)
    if b.get("flipH"):
        img = img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    if b.get("flipV"):
        img = img.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    if rot:
        img = img.rotate(-rot, expand=True, resample=Image.Resampling.BICUBIC)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue(), img.width / scale, img.height / scale


def _add_picture(out: _Out, png: bytes, w_px: float, h_px: float, align: str | None, alt: str = "") -> None:
    if w_px > out.content_px:
        h_px = h_px * out.content_px / w_px
        w_px = out.content_px
    shape = out.d.add_picture(io.BytesIO(png), width=Inches(w_px / PX_PER_INCH), height=Inches(h_px / PX_PER_INCH))
    if alt:
        doc_pr = shape._inline.docPr
        doc_pr.set("descr", xml_safe(alt)[:1000])
    _align(out.d.paragraphs[-1], align or "center")


def _divider(d: Any) -> None:
    p = d.add_paragraph()
    p_pr = p._p.get_or_add_pPr()
    bdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    for k, v in (("w:val", "single"), ("w:sz", "8"), ("w:space", "1"), ("w:color", "BFBFBF")):
        bottom.set(qn(k), v)
    bdr.append(bottom)
    p_pr.insert_element_before(bdr, *_PPR_AFTER_BDR)


def _write_block(out: _Out, b: dict[str, Any]) -> None:
    kind = b.get("type")
    d = out.d
    if kind == "heading":
        level = min(3, max(1, int(b.get("level") or 1)))
        p = d.add_paragraph(style=f"Heading {level}")
        _add_runs(out, p, b.get("runs"))
        _align(p, b.get("align"))
    elif kind == "paragraph":
        p = d.add_paragraph()
        _add_runs(out, p, b.get("runs"))
        _align(p, b.get("align"))
        if b.get("indent"):
            p.paragraph_format.left_indent = Inches(0.5 * int(b["indent"]))
    elif kind == "quote":
        p = d.add_paragraph(style="Quote")
        _add_runs(out, p, b.get("runs"))
        _align(p, b.get("align"))
    elif kind == "list":
        _write_list(out, b)
    elif kind == "table":
        _write_table(out, b)
    elif kind == "image":
        data = out.media.get(b.get("src") or "")
        pic = _picture_png(data, b) if data else None
        if pic is None:
            if b.get("caption") or b.get("alt"):
                d.add_paragraph(xml_safe(f"[picture: {b.get('caption') or b.get('alt')}]"))
            return
        _add_picture(out, pic[0], pic[1], pic[2], b.get("align"), b.get("alt") or b.get("caption") or "")
        if b.get("caption"):
            try:
                cap = d.add_paragraph(style="Caption")
            except KeyError:
                cap = d.add_paragraph()
            cap.add_run(xml_safe(b["caption"])).italic = True
            _align(cap, b.get("align") or "center")
    elif kind == "drawing":
        png = render_drawing(b, out.theme, out.media, out.content_px)
        _add_picture(out, png, out.content_px, float(b.get("h") or 200), "center", "drawing")
    elif kind == "pagebreak":
        d.add_page_break()
    elif kind == "divider":
        _divider(d)


def export_docx(doc: dict[str, Any], media: dict[str, bytes]) -> bytes:
    """Native document -> .docx bytes. ``media`` maps image sources to their bytes (missing ones are skipped)."""
    media = media or {}
    theme_name = doc.get("theme") if doc.get("theme") in model.DOC_THEMES else model.DEFAULT_DOC_THEME
    theme = model.doc_theme(theme_name)
    d = Document()
    d.core_properties.title = xml_safe(doc.get("title") or "Untitled")[:255]
    d.core_properties.keywords = f"elvin-ace; theme:{theme_name}"
    d.core_properties.author = "Elvin Ace"
    page = doc.get("page") or {}
    size = page.get("size") if page.get("size") in model.PAGE_SIZES else "A4"
    margin = max(16.0, min(160.0, float(page.get("margin") or 72)))
    section = d.sections[0]
    if size == "A4":
        section.page_width, section.page_height = Mm(210), Mm(297)
    else:
        section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.left_margin = section.right_margin = Inches(margin / PX_PER_INCH)
    section.top_margin = section.bottom_margin = Inches(margin / PX_PER_INCH)
    _style_fonts(d, theme)
    bg = doc.get("bg") or {}
    page_color = (model.hex6(model.resolve_color(bg.get("color"), theme)) or model.hex6(theme.get("paper"))
                  or "FFFFFF").upper()
    picture = None
    if bg.get("image") and media.get(bg["image"]):
        pw, ph = model.PAGE_SIZES[size]
        strength = float(bg.get("opacity") if bg.get("opacity") is not None else 0.18)
        picture = blend_background(media[bg["image"]], page_color, strength,
                                   (round(pw * BG_DPI_SCALE), round(ph * BG_DPI_SCALE)))
    if picture is not None or page_color != "FFFFFF":
        _page_background(d, page_color, picture)
    if is_dark(page_color):
        _dark_table_borders(d, "566373")
    out = _Out(d, theme, media, model.PAGE_SIZES[size][0] - 2 * margin)
    for block in doc.get("blocks") or []:
        try:
            _write_block(out, block)
        except Exception:  # one odd block must not lose the whole export
            logger.warning("docx export: block %s (%s) skipped", block.get("id"), block.get("type"), exc_info=True)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


# =========================================================================== import
_FONT_KEYS = (("consolas", "mono"), ("courier", "mono"), ("mono", "mono"), ("cascadia", "mono"),
              ("georgia", "serif"), ("times", "serif"), ("cambria", "serif"), ("garamond", "serif"),
              ("black", "display"), ("impact", "display"), ("print", "hand"), ("comic", "hand"))


def font_key(name: str | None) -> str | None:
    low = (name or "").lower()
    for needle, key in _FONT_KEYS:
        if needle in low:
            return key
    return None


def merge_runs(runs: list[dict[str, Any]], limit: int = 2000) -> list[dict[str, Any]]:
    """Join neighbouring runs with identical formatting; split very long texts; cap the run count."""
    merged: list[dict[str, Any]] = []
    for r in runs:
        if not r.get("t"):
            continue
        if merged and {k: v for k, v in merged[-1].items() if k != "t"} == {k: v for k, v in r.items() if k != "t"}:
            merged[-1]["t"] += r["t"]
        else:
            merged.append(dict(r))
    out: list[dict[str, Any]] = []
    for r in merged:
        text = r["t"]
        while len(text) > 20000:
            out.append({**r, "t": text[:20000]})
            text = text[20000:]
        out.append({**r, "t": text})
    return out[:limit]


class _In:
    def __init__(self, d: Any) -> None:
        self.d = d
        self.images: list[dict[str, Any]] = []
        self.by_rel: dict[str, str] = {}

    def image_key(self, rel_id: str) -> str | None:
        if rel_id in self.by_rel:
            return self.by_rel[rel_id]
        part = self.d.part.related_parts.get(rel_id)
        blob = getattr(part, "blob", None)
        if not blob:
            return None
        hint = str(getattr(part, "partname", "") or "").rsplit(".", 1)[-1]
        norm = normalize_image(blob, hint)
        if norm is None:
            return None
        key = f"img{len(self.images) + 1}"
        self.images.append({"key": key, "data": norm[0], "ext": norm[1], "name": f"picture-{len(self.images) + 1}"})
        self.by_rel[rel_id] = key
        return key


def _run_dict(run: Run, href: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"t": run.text}
    if run.bold:
        out["b"] = True
    if run.italic:
        out["i"] = True
    if run.underline:
        out["u"] = True
    if run.font.strike:
        out["s"] = True
    try:
        rgb = run.font.color.rgb if run.font.color.type is not None else None
    except (AttributeError, ValueError):
        rgb = None
    if rgb is not None and _HEX_RE.match(str(rgb)):
        out["c"] = f"#{str(rgb).lower()}"
    if run.font.size is not None:
        px = round(run.font.size.pt / 0.75, 1)
        if 4 <= px <= 400:
            out["sz"] = px
    key = font_key(run.font.name)
    if key:
        out["f"] = key
    shd = run._r.rPr.find(qn("w:shd")) if run._r.rPr is not None else None
    fill = shd.get(qn("w:fill")) if shd is not None else None
    if fill and _HEX_RE.match(fill) and fill.upper() != "FFFFFF":
        out["bg"] = f"#{fill.lower()}"
    elif run.font.highlight_color in _HIGHLIGHT_HEX:
        out["bg"] = _HIGHLIGHT_HEX[run.font.highlight_color]
    if href and _HREF_RE.match(href):
        out["href"] = href[:2000]
    return out


def _read_runs(p: Paragraph) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for item in p.iter_inner_content():
        if isinstance(item, Hyperlink):
            url = ""
            try:
                url = item.url or ""
            except (AttributeError, KeyError, ValueError):
                url = ""
            runs.extend(_run_dict(r, url) for r in item.runs)
        else:
            runs.append(_run_dict(item))
    return merge_runs(runs)


def _picture_blocks(inp: _In, p: Paragraph, align: str | None) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for blip in p._p.iter(qn("a:blip")):
        rel_id = blip.get(qn("r:embed"))
        if not rel_id:
            continue
        key = inp.image_key(rel_id)
        if key is None:
            continue
        holder = blip
        while holder is not None and holder.tag not in (qn("wp:inline"), qn("wp:anchor")):
            holder = holder.getparent()
        w_px, h_px, alt = 320.0, 240.0, ""
        if holder is not None:
            extent = holder.find(qn("wp:extent"))
            if extent is not None:
                w_px = int(extent.get("cx") or 0) / EMU_PER_PX or w_px
                h_px = int(extent.get("cy") or 0) / EMU_PER_PX or h_px
            doc_pr = holder.find(qn("wp:docPr"))
            if doc_pr is not None:
                alt = (doc_pr.get("descr") or "").strip()
        crop: dict[str, float] = {}
        blip_fill = blip.getparent()
        src_rect = blip_fill.find(qn("a:srcRect")) if blip_fill is not None else None
        if src_rect is not None:
            for k, attr in (("l", "l"), ("t", "t"), ("r", "r"), ("b", "b")):
                val = int(src_rect.get(attr) or 0) / 100000
                if val > 0:
                    crop[k] = round(min(0.95, val), 4)
        block = {"id": model.new_id("b"), "type": "image", "src": f"pending:{key}",
                 "w": round(max(8.0, min(4000.0, w_px)), 1), "h": round(max(8.0, min(6000.0, h_px)), 1), "rot": 0,
                 "crop": crop, "align": align or "center", "caption": "", "alt": alt[:1000]}
        blocks.append(block)
    return blocks


def _num_is_ordered(inp: _In, num_id: int, ilvl: int) -> bool | None:
    try:
        numbering = inp.d.part.numbering_part.element
    except (AttributeError, KeyError, NotImplementedError, ValueError):
        return None
    abstract = numbering.xpath(f'./w:num[@w:numId="{num_id}"]/w:abstractNumId/@w:val')
    if not abstract:
        return None
    fmt = numbering.xpath(f'./w:abstractNum[@w:abstractNumId="{abstract[0]}"]/w:lvl[@w:ilvl="{ilvl}"]/w:numFmt/@w:val')
    if not fmt:
        return None
    return fmt[0] != "bullet"


def _append_list_item(blocks: list[dict[str, Any]], ordered: bool, level: int, runs: list[dict[str, Any]]) -> None:
    last = blocks[-1] if blocks else None
    item = {"runs": runs, "level": max(0, min(4, level))}
    if last is not None and last["type"] == "list" and last["ordered"] == ordered and len(last["items"]) < 2000:
        last["items"].append(item)
    else:
        blocks.append({"id": model.new_id("b"), "type": "list", "ordered": ordered, "items": [item]})


def _read_paragraph(inp: _In, p: Paragraph, blocks: list[dict[str, Any]], state: dict[str, Any]) -> None:
    try:
        style = (p.style.name if p.style is not None else "") or ""
    except (AttributeError, KeyError, ValueError):
        style = ""
    align = _ALIGN_BACK.get(p.alignment) if p.alignment is not None else None
    if p.paragraph_format.page_break_before:
        blocks.append({"id": model.new_id("b"), "type": "pagebreak"})
    runs = _read_runs(p)
    text = model.runs_text(runs)
    pictures = _picture_blocks(inp, p, align)
    page_break = any(br.get(qn("w:type")) == "page" for br in p._p.iter(qn("w:br")))
    if style == "Caption" and blocks and blocks[-1]["type"] == "image" and not blocks[-1].get("caption") and text:
        blocks[-1]["caption"] = text.strip()[:1000]
        return
    if text.strip():
        heading = re.match(r"^Heading (\d)", style)
        num_pr = p._p.pPr.numPr if p._p.pPr is not None else None
        if style == "Title" or heading:
            level = 1 if style == "Title" else min(3, max(1, int(heading.group(1))))
            block: dict[str, Any] = {"id": model.new_id("b"), "type": "heading", "level": level, "runs": runs}
            if align and align != "left":
                block["align"] = align
            blocks.append(block)
            if level == 1 and not state.get("title"):
                state["title"] = text.strip()
        elif style in ("Quote", "Intense Quote"):
            blocks.append({"id": model.new_id("b"), "type": "quote", "runs": runs})
        elif style.startswith(("List Bullet", "List Number")) or (num_pr is not None and num_pr.numId is not None):
            ordered = style.startswith("List Number")
            level = 0
            suffix = re.search(r"(\d)$", style)
            if suffix and style.startswith(("List Bullet", "List Number")):
                level = int(suffix.group(1)) - 1
            if num_pr is not None and num_pr.numId is not None:
                ilvl = int(num_pr.ilvl.val) if num_pr.ilvl is not None else 0
                level = ilvl
                found = _num_is_ordered(inp, int(num_pr.numId.val), ilvl)
                if found is not None:
                    ordered = found
            _append_list_item(blocks, ordered, level, runs)
        else:
            block = {"id": model.new_id("b"), "type": "paragraph", "runs": runs}
            if align and align != "left":
                block["align"] = align
            indent = p.paragraph_format.left_indent
            if indent is not None and indent.inches >= 0.25:
                block["indent"] = max(0, min(8, round(indent.inches / 0.5)))
            blocks.append(block)
    elif not pictures and not page_break and p._p.pPr is not None:
        border = p._p.pPr.find(qn("w:pBdr"))
        if border is not None and border.find(qn("w:bottom")) is not None:
            blocks.append({"id": model.new_id("b"), "type": "divider"})
    blocks.extend(pictures)
    if page_break:
        blocks.append({"id": model.new_id("b"), "type": "pagebreak"})


def _cell_shading(cell: Any) -> str | None:
    tc_pr = cell._tc.tcPr
    shd = tc_pr.find(qn("w:shd")) if tc_pr is not None else None
    fill = shd.get(qn("w:fill")) if shd is not None else None
    if fill and _HEX_RE.match(fill) and fill.upper() != "FFFFFF":
        return f"#{fill.lower()}"
    return None


def _read_table(table: Table, blocks: list[dict[str, Any]]) -> None:
    rows: list[list[dict[str, Any]]] = []
    for row in table.rows[: model.MAX_TABLE_ROWS]:
        cells: list[dict[str, Any]] = []
        previous = None
        for cell in row.cells[: model.MAX_TABLE_COLS]:
            if previous is not None and cell._tc is previous:
                cells.append({"runs": []})  # merged cell: the text stays in its first grid cell
                continue
            previous = cell._tc
            runs: list[dict[str, Any]] = []
            for i, cp in enumerate(cell.paragraphs):
                if i:
                    runs.append({"t": "\n"})
                runs.extend(_read_runs(cp))
            entry: dict[str, Any] = {"runs": merge_runs(runs)}
            bg = _cell_shading(cell)
            if bg:
                entry["bg"] = bg
            first = cell.paragraphs[0] if cell.paragraphs else None
            if first is not None and first.alignment in _ALIGN_BACK and _ALIGN_BACK[first.alignment] != "left":
                entry["align"] = _ALIGN_BACK[first.alignment]
            cells.append(entry)
        if cells:
            rows.append(cells)
    if not rows:
        return
    width = max(len(r) for r in rows)
    for r in rows:
        while len(r) < width:
            r.append({"runs": []})
    first_tr = table.rows[0]._tr if len(table.rows) else None
    tr_pr = first_tr.trPr if first_tr is not None else None
    header = bool(tr_pr is not None and tr_pr.find(qn("w:tblHeader")) is not None)
    if not header:
        first_runs = [r for c in rows[0] for r in c["runs"] if r.get("t", "").strip()]
        header = bool(first_runs) and all(r.get("b") for r in first_runs) and len(rows) > 1
    blocks.append({"id": model.new_id("b"), "type": "table", "header": header, "rows": rows})


def _body_items(parent: Any) -> Any:
    for child in parent.iterchildren():
        if child.tag in (qn("w:p"), qn("w:tbl")):
            yield child
        elif child.tag == qn("w:sdt"):
            content = child.find(qn("w:sdtContent"))
            if content is not None:
                yield from _body_items(content)


def import_docx(data: bytes, *, title: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """.docx bytes -> (native document, pictures). Picture sources are ``pending:<key>`` placeholders."""
    d = Document(io.BytesIO(data))
    inp = _In(d)
    blocks: list[dict[str, Any]] = []
    state: dict[str, Any] = {}
    for child in _body_items(d.element.body):
        if len(blocks) >= model.MAX_BLOCKS - 2:
            break
        try:
            if child.tag == qn("w:p"):
                _read_paragraph(inp, Paragraph(child, d), blocks, state)
            else:
                _read_table(Table(child, d), blocks)
        except Exception:  # an odd paragraph/table must not stop the import
            logger.debug("docx import: element skipped", exc_info=True)
    blocks = blocks[: model.MAX_BLOCKS]
    keywords = d.core_properties.keywords or ""
    theme_match = re.search(r"theme:([a-z]+)", keywords)
    theme = model.DEFAULT_DOC_THEME
    if theme_match and theme_match.group(1) in model.DOC_THEMES:
        theme = theme_match.group(1)
    doc = model.new_content("doc", title, theme)
    core_title = (d.core_properties.title or "").strip()
    doc["title"] = (core_title or state.get("title") or title or "Imported document")[:200]
    section = d.sections[0] if d.sections else None
    if section is not None and section.page_width:
        doc["page"]["size"] = "A4" if abs(int(section.page_width) - int(Mm(210))) < int(Mm(4)) else "Letter"
        if section.left_margin is not None:
            doc["page"]["margin"] = round(max(16.0, min(160.0, int(section.left_margin) / EMU_PER_PX)), 1)
    background = d.element.find(qn("w:background"))
    if background is not None and _HEX_RE.match(background.get(qn("w:color")) or ""):
        doc["bg"]["color"] = f"#{background.get(qn('w:color')).lower()}"
    doc["blocks"] = blocks or [{"id": model.new_id("b"), "type": "paragraph", "runs": []}]
    used = {b["src"] for b in doc["blocks"] if b.get("type") == "image"}
    images = [img for img in inp.images if f"pending:{img['key']}" in used]
    return doc, images
