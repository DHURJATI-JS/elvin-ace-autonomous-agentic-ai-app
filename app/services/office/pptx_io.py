"""PowerPoint (.pptx) export and import for presentations (.eslides).

* :func:`export_pptx` - slide size from the deck (1280x720 px = 13.333x7.5 in), backgrounds (theme or slide colour,
  gradient, full-bleed picture with an optional dim layer), text boxes (paragraphs, runs, bullets / numbering,
  levels, alignment, vertical anchor, line spacing, highlight, links), shapes (rectangle, rounded rectangle, oval,
  triangle, diamond, pentagon, hexagon, star, block arrow, chevron) with fill / line / dash / opacity / rotation /
  flips / text, lines and arrows as connectors, pictures (crop, rotation, flips, rounded corners, opacity), native
  charts, native tables (header row, banding, cell colours, column widths), speaker notes, transitions and hidden
  slides. Theme colour tokens (``@accent1``...) are resolved.
* :func:`import_pptx` - the reverse: positions are scaled to a 1280 px wide deck; the picture that covers the
  whole slide at the back becomes the slide background; placeholders keep their roles (title, subtitle, body);
  groups are flattened; charts, connectors, tables (native table elements), notes and transitions are read. Pictures are
  returned separately with ``src = "pending:<key>"`` placeholders.
"""

# python-pptx exposes the underlying XML only through underscore attributes (_element, _p, _r, ...).
# ruff: noqa: SLF001

from __future__ import annotations

import contextlib
import hashlib
import io
import logging
import math
import re
from typing import Any

from pptx import Presentation
from pptx.chart.data import CategoryChartData, XyChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
from pptx.enum.dml import MSO_COLOR_TYPE, MSO_FILL, MSO_LINE_DASH_STYLE
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE, MSO_SHAPE_TYPE, PP_PLACEHOLDER
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
from pptx.oxml import parse_xml
from pptx.oxml.ns import nsdecls, qn
from pptx.text.text import _Run
from pptx.util import Emu, Pt

from app.services.office import model
from app.services.office.docx_io import _office_picture, font_key, merge_runs, normalize_image, xml_safe

logger = logging.getLogger(__name__)

EMU_PER_PX = 9525
SHAPES = {"rect": MSO_SHAPE.RECTANGLE, "roundRect": MSO_SHAPE.ROUNDED_RECTANGLE, "ellipse": MSO_SHAPE.OVAL,
          "triangle": MSO_SHAPE.ISOSCELES_TRIANGLE, "diamond": MSO_SHAPE.DIAMOND,
          "pentagon": MSO_SHAPE.REGULAR_PENTAGON, "hexagon": MSO_SHAPE.HEXAGON, "star": MSO_SHAPE.STAR_5_POINT,
          "blockArrow": MSO_SHAPE.RIGHT_ARROW, "chevron": MSO_SHAPE.CHEVRON}
SHAPES_BACK = {v: k for k, v in SHAPES.items()}
SHAPES_BACK.update({MSO_SHAPE.PENTAGON: "chevron", MSO_SHAPE.ROUND_2_SAME_RECTANGLE: "roundRect",
                    MSO_SHAPE.FLOWCHART_PROCESS: "rect", MSO_SHAPE.FLOWCHART_ALTERNATE_PROCESS: "roundRect",
                    MSO_SHAPE.FLOWCHART_DECISION: "diamond", MSO_SHAPE.STAR_4_POINT: "star",
                    MSO_SHAPE.STAR_6_POINT: "star", MSO_SHAPE.LEFT_ARROW: "blockArrow", MSO_SHAPE.NOTCHED_RIGHT_ARROW:
                    "blockArrow", MSO_SHAPE.FLOWCHART_CONNECTOR: "ellipse", MSO_SHAPE.OCTAGON: "hexagon"})
CHARTS = {"bar": XL_CHART_TYPE.COLUMN_CLUSTERED, "hbar": XL_CHART_TYPE.BAR_CLUSTERED,
          "stacked": XL_CHART_TYPE.COLUMN_STACKED, "line": XL_CHART_TYPE.LINE_MARKERS, "area": XL_CHART_TYPE.AREA,
          "pie": XL_CHART_TYPE.PIE, "doughnut": XL_CHART_TYPE.DOUGHNUT, "radar": XL_CHART_TYPE.RADAR,
          "polar": XL_CHART_TYPE.RADAR_FILLED, "combo": XL_CHART_TYPE.COLUMN_CLUSTERED,
          "scatter": XL_CHART_TYPE.XY_SCATTER}
_ALIGN = {"left": PP_ALIGN.LEFT, "center": PP_ALIGN.CENTER, "right": PP_ALIGN.RIGHT, "justify": PP_ALIGN.JUSTIFY}
_ALIGN_BACK = {PP_ALIGN.LEFT: "left", PP_ALIGN.CENTER: "center", PP_ALIGN.RIGHT: "right",
               PP_ALIGN.JUSTIFY: "justify", PP_ALIGN.DISTRIBUTE: "justify"}
_ANCHOR = {"top": MSO_ANCHOR.TOP, "middle": MSO_ANCHOR.MIDDLE, "bottom": MSO_ANCHOR.BOTTOM}
_ANCHOR_BACK = {MSO_ANCHOR.TOP: "top", MSO_ANCHOR.MIDDLE: "middle", MSO_ANCHOR.BOTTOM: "bottom"}
_DASH = {"dash": MSO_LINE_DASH_STYLE.DASH, "dot": MSO_LINE_DASH_STYLE.ROUND_DOT}
_TRANSITIONS = {"fade": "<p:fade/>", "slide": '<p:cover dir="l"/>', "push": '<p:push dir="l"/>',
                "zoom": "<p:zoom/>", "flip": '<p:split orient="vert" dir="out"/>'}
_TRANSITIONS_BACK = {"fade": "fade", "cover": "slide", "pull": "slide", "push": "push", "wipe": "push",
                     "zoom": "zoom", "newsflash": "zoom", "split": "flip", "dissolve": "fade", "cut": "none"}
_RPR_AFTER_HIGHLIGHT = ("a:uLnTx", "a:uLn", "a:uFillTx", "a:uFill", "a:latin", "a:ea", "a:cs", "a:sym",
                        "a:hlinkClick", "a:hlinkMouseOver", "a:rtl", "a:extLst")
_PPR_AFTER_BULLET = ("a:tabLst", "a:defRPr", "a:extLst")
_HEX_RE = re.compile(r"^[0-9A-Fa-f]{6}$")
_HREF_RE = re.compile(model.HREF_PATTERN)


def _emu(px: float) -> Emu:
    return Emu(round(float(px) * EMU_PER_PX))


def _rgb(value: str | None) -> RGBColor | None:
    h = model.hex6(value)
    return RGBColor.from_string(h) if h else None


def _set_alpha(parent: Any, opacity: float) -> None:
    """Opacity on every srgbClr below ``parent`` (a solidFill / ln element)."""
    if parent is None or opacity >= 1:
        return
    for clr in parent.iter(qn("a:srgbClr")):
        for old in clr.findall(qn("a:alpha")):
            clr.remove(old)
        alpha = parse_xml(f'<a:alpha {nsdecls("a")} val="{int(max(0.0, opacity) * 100000)}"/>')
        clr.append(alpha)


def _xfrm(shape: Any) -> Any:
    sp_pr = shape._element.find(qn("p:spPr"))
    return sp_pr.find(qn("a:xfrm")) if sp_pr is not None else None


def _flip(shape: Any, el: dict[str, Any]) -> None:
    xfrm = _xfrm(shape)
    if xfrm is None:
        return
    if el.get("flipH"):
        xfrm.set("flipH", "1")
    if el.get("flipV"):
        xfrm.set("flipV", "1")


# =========================================================================== export: text
def _set_bullet(paragraph: Any, numbered: bool, level: int, font_px: float) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    step = int(font_px * 1.15 * EMU_PER_PX)
    p_pr.set("marL", str(step * (level + 1)))
    p_pr.set("indent", str(-step))
    for tag in ("a:buNone", "a:buAutoNum", "a:buChar", "a:buBlip", "a:buFont"):
        for old in p_pr.findall(qn(tag)):
            p_pr.remove(old)
    if numbered:
        p_pr.insert_element_before(parse_xml(f'<a:buAutoNum {nsdecls("a")} type="arabicPeriod"/>'),
                                   *_PPR_AFTER_BULLET)
    else:
        p_pr.insert_element_before(parse_xml(f'<a:buFont {nsdecls("a")} typeface="Arial"/>'), *_PPR_AFTER_BULLET)
        p_pr.insert_element_before(parse_xml(f'<a:buChar {nsdecls("a")} char="•"/>'), *_PPR_AFTER_BULLET)


def _no_bullet(paragraph: Any) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    if p_pr.find(qn("a:buNone")) is None:
        p_pr.insert_element_before(parse_xml(f'<a:buNone {nsdecls("a")}/>'), *_PPR_AFTER_BULLET)


def _write_run(paragraph: Any, r: dict[str, Any], style: dict[str, Any], theme: dict[str, Any], base_color: str,
               font_px: float, font_role: str) -> None:
    text = xml_safe(r.get("t", ""))
    for k, part in enumerate(text.split("\n")):
        if k:
            paragraph.add_line_break()
        if not part:
            continue
        run = paragraph.add_run()
        run.text = part
        f = run.font
        f.size = Pt(max(1.0, min(4000.0, float(r.get("sz") or font_px) * 0.75)))
        if r.get("b") or style.get("bold"):
            f.bold = True
        if r.get("i") or style.get("italic"):
            f.italic = True
        if r.get("u"):
            f.underline = True
        if r.get("s"):
            run._r.get_or_add_rPr().set("strike", "sngStrike")
        color = _rgb(model.resolve_color(r.get("c"), theme) or base_color)
        if color is not None:
            f.color.rgb = color
        f.name = model.font_office(r.get("f") or font_role, theme)
        bg = model.hex6(model.resolve_color(r.get("bg"), theme))
        if bg:
            hl = parse_xml(f'<a:highlight {nsdecls("a")}><a:srgbClr val="{bg}"/></a:highlight>')
            run._r.get_or_add_rPr().insert_element_before(hl, *_RPR_AFTER_HIGHLIGHT)
        href = str(r.get("href") or "")
        if re.match(r"^(https?://|mailto:)", href):
            run.hyperlink.address = href


def _write_text(tf: Any, paras: list[dict[str, Any]] | None, style: dict[str, Any], theme: dict[str, Any], *,
                align: str = "left", valign: str = "top") -> None:
    tf.word_wrap = True
    tf.auto_size = MSO_AUTO_SIZE.NONE
    pad = _emu(float(style.get("pad", 8) if style.get("pad") is not None else 8))
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = pad
    tf.vertical_anchor = _ANCHOR.get(style.get("valign") or valign, MSO_ANCHOR.TOP)
    font_px = float(style.get("fs") or 24)
    font_role = style.get("font") or "body"
    base_color = (model.resolve_color(style.get("color"), theme)
                  or (theme.get("title") if font_role == "heading" else theme.get("text")) or "#111827")
    items = paras or [{"runs": []}]
    for i, para in enumerate(items):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = _ALIGN.get(para.get("align") or style.get("align") or align, PP_ALIGN.LEFT)
        level = max(0, min(4, int(para.get("level") or 0)))
        if level:
            p.level = level
        if style.get("lh"):
            p.line_spacing = max(0.5, min(4.0, float(style["lh"])))
        bullet = para.get("bullet")
        if bullet:
            _set_bullet(p, bullet == "num", level, font_px)
        else:
            _no_bullet(p)
        for r in para.get("runs") or []:
            _write_run(p, r, style, theme, base_color, font_px, font_role)
        if not para.get("runs"):
            p.font.size = Pt(max(1.0, font_px * 0.75))


def _has_text(paras: list[dict[str, Any]] | None) -> bool:
    return any(str(r.get("t", "")).strip() for p in paras or [] for r in p.get("runs") or [])


# =========================================================================== export: elements
def _name(shape: Any, el: dict[str, Any]) -> None:
    role = str(el.get("role") or "")
    shape.name = f"elvin:{role}:{el.get('id', '')}"[:200]


def _add_picture(slide: Any, data: bytes, x: float, y: float, w: float, h: float, *, cover: bool = False) -> Any:
    pic = slide.shapes.add_picture(io.BytesIO(data), _emu(x), _emu(y), _emu(w), _emu(h))
    if cover:
        iw, ih = pic.image.size
        if iw and ih and w and h:
            ia, ba = iw / ih, w / h
            if ia > ba:
                cut = (1 - ba / ia) / 2
                pic.crop_left = pic.crop_right = cut
            elif ia < ba:
                cut = (1 - ia / ba) / 2
                pic.crop_top = pic.crop_bottom = cut
    return pic


def _write_background(slide: Any, sd: dict[str, Any], theme: dict[str, Any], media: dict[str, bytes], w: float,
                      h: float) -> None:
    sbg = sd.get("bg") or {}
    tbg = theme.get("bg") or {}
    gradient = sbg.get("gradient") or (None if sbg.get("color") else tbg.get("gradient"))
    color = sbg.get("color") or (None if gradient else tbg.get("color"))
    fill = slide.background.fill
    if gradient and len(gradient) >= 2:
        c1 = _rgb(model.resolve_color(gradient[0], theme))
        c2 = _rgb(model.resolve_color(gradient[1], theme))
        if c1 is not None and c2 is not None:
            angle = float(gradient[2]) if len(gradient) > 2 and gradient[2] is not None else 180.0
            fill.gradient()
            fill.gradient_angle = (90.0 - angle) % 360.0
            stops = fill.gradient_stops
            stops[0].color.rgb, stops[0].position = c1, 0.0
            stops[-1].color.rgb, stops[-1].position = c2, 1.0
    elif color:
        c = _rgb(model.resolve_color(color, theme))
        if c is not None:
            fill.solid()
            fill.fore_color.rgb = c
    image = sbg.get("image") or tbg.get("image")
    data = media.get(image) if image else None
    picture = _office_picture(data) if data else None
    if picture:
        pic = _add_picture(slide, picture, 0, 0, w, h, cover=True)
        pic.name = "Background"
        dim = float(sbg.get("dim") or 0)
        if dim > 0:
            veil = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, _emu(w), _emu(h))
            veil.name = "Background dim"
            _strip_style(veil)
            veil.fill.solid()
            veil.fill.fore_color.rgb = RGBColor(0, 0, 0)
            _set_alpha(veil._element.spPr.find(qn("a:solidFill")), min(0.9, dim))
            veil.line.fill.background()


def _strip_style(shape: Any) -> None:
    style = shape._element.find(qn("p:style"))
    if style is not None:
        shape._element.remove(style)


def _write_line(slide: Any, el: dict[str, Any], theme: dict[str, Any]) -> None:
    x, y = float(el.get("x") or 0), float(el.get("y") or 0)
    w, h = float(el.get("w") or 0), float(el.get("h") or 0)
    cx, cy = x + w / 2, y + h / 2
    theta = math.radians(float(el.get("rot") or 0))
    dx, dy = math.cos(theta) * w / 2, math.sin(theta) * w / 2
    x1, y1, x2, y2 = cx - dx, cy - dy, cx + dx, cy + dy
    if el.get("flipH"):
        x1, y1, x2, y2 = x2, y2, x1, y1
    conn = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, _emu(x1), _emu(y1), _emu(x2), _emu(y2))
    _name(conn, el)
    color = _rgb(model.resolve_color(el.get("stroke") or el.get("fill"), theme) or theme.get("text") or "#111827")
    if color is not None:
        conn.line.color.rgb = color
    conn.line.width = Pt(max(0.25, float(el.get("sw") or 2) * 0.75))
    if el.get("dash") in _DASH:
        conn.line.dash_style = _DASH[el["dash"]]
    ln = conn._element.spPr.get_or_add_ln()
    opacity = float(el["op"]) if el.get("op") is not None else 1.0
    if opacity < 1:
        _set_alpha(ln, opacity)
    if el.get("shape") == "arrow":
        ln.append(parse_xml(f'<a:tailEnd {nsdecls("a")} type="triangle" w="med" len="med"/>'))


def _write_shape(slide: Any, el: dict[str, Any], theme: dict[str, Any]) -> None:
    kind = el.get("shape") or "rect"
    if kind in ("line", "arrow"):
        _write_line(slide, el, theme)
        return
    w, h = max(1.0, float(el.get("w") or 1)), max(1.0, float(el.get("h") or 1))
    shape = slide.shapes.add_shape(SHAPES.get(kind, MSO_SHAPE.RECTANGLE), _emu(el.get("x") or 0),
                                   _emu(el.get("y") or 0), _emu(w), _emu(h))
    _name(shape, el)
    _strip_style(shape)
    opacity = float(el["op"]) if el.get("op") is not None else 1.0
    if kind == "roundRect":
        radius = float(el.get("radius") if el.get("radius") is not None else 16)
        shape.adjustments[0] = max(0.0, min(0.5, radius / min(w, h)))
    fill = _rgb(model.resolve_color(el.get("fill"), theme))
    if fill is not None:
        shape.fill.solid()
        shape.fill.fore_color.rgb = fill
        _set_alpha(shape._element.spPr.find(qn("a:solidFill")), opacity)
    else:
        shape.fill.background()
    stroke = _rgb(model.resolve_color(el.get("stroke"), theme))
    sw = float(el.get("sw") or 0)
    if stroke is not None and sw > 0:
        shape.line.color.rgb = stroke
        shape.line.width = Pt(sw * 0.75)
        if el.get("dash") in _DASH:
            shape.line.dash_style = _DASH[el["dash"]]
    else:
        shape.line.fill.background()
    shape.rotation = float(el.get("rot") or 0) % 360
    _flip(shape, el)
    if _has_text(el.get("paras")):
        _write_text(shape.text_frame, el.get("paras"), el.get("style") or {}, theme, align="center",
                    valign="middle")


def _write_image(slide: Any, el: dict[str, Any], media: dict[str, bytes]) -> None:
    data = media.get(el.get("src") or "")
    picture = _office_picture(data) if data else None
    if not picture:
        return
    pic = _add_picture(slide, picture, float(el.get("x") or 0), float(el.get("y") or 0),
                       max(1.0, float(el.get("w") or 1)), max(1.0, float(el.get("h") or 1)))
    _name(pic, el)
    crop = el.get("crop") or {}
    pic.crop_left = max(0.0, min(0.95, float(crop.get("l") or 0)))
    pic.crop_top = max(0.0, min(0.95, float(crop.get("t") or 0)))
    pic.crop_right = max(0.0, min(0.95, float(crop.get("r") or 0)))
    pic.crop_bottom = max(0.0, min(0.95, float(crop.get("b") or 0)))
    pic.rotation = float(el.get("rot") or 0) % 360
    _flip(pic, el)
    if float(el.get("radius") or 0) > 0:
        pic.auto_shape_type = MSO_SHAPE.ROUNDED_RECTANGLE
    opacity = float(el["op"]) if el.get("op") is not None else 1.0
    if opacity < 1:
        blip = pic._element.blipFill.find(qn("a:blip"))
        if blip is not None:
            blip.append(parse_xml(f'<a:alphaModFix {nsdecls("a")} amt="{int(opacity * 100000)}"/>'))


def _numbers(values: list[Any], n: int | None = None) -> list[float | None]:
    out = [float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None
           for v in values]
    if n is not None:
        out = (out + [None] * n)[:n]
    return out


def _write_chart(slide: Any, el: dict[str, Any], theme: dict[str, Any]) -> None:
    spec = el.get("chart") or {}
    kind = spec.get("kind") if spec.get("kind") in CHARTS else "bar"
    labels = list(spec.get("labels") or [])[:1000]
    series = [s for s in spec.get("series") or [] if isinstance(s, dict)][:16]
    if not series:
        return
    if kind == "scatter":
        data = XyChartData()
        xs = _numbers(labels)
        for s in series:
            xy = data.add_series(xml_safe(s.get("name") or "Series")[:200])
            for xv, yv in zip(xs, _numbers(s.get("data") or []), strict=False):
                if xv is not None and yv is not None:
                    xy.add_data_point(xv, yv)
    else:
        n = len(labels) or max(len(s.get("data") or []) for s in series)
        data = CategoryChartData()
        data.categories = [("" if lab is None else xml_safe(lab)) for lab in labels] or [str(i + 1) for i in range(n)]
        for s in series:
            data.add_series(xml_safe(s.get("name") or "Series")[:200], _numbers(list(s.get("data") or []), n))
    frame = slide.shapes.add_chart(CHARTS[kind], _emu(el.get("x") or 0), _emu(el.get("y") or 0),
                                   _emu(max(10.0, float(el.get("w") or 10))), _emu(max(10.0, float(el.get("h") or 10))),
                                   data)
    _name(frame, el)
    chart = frame.chart
    title = xml_safe(spec.get("title") or "").strip()
    chart.has_title = bool(title)
    if title:
        chart.chart_title.text_frame.text = title[:300]
    show_legend = spec.get("legend", True) and (len(series) > 1 or kind in ("pie", "doughnut"))
    chart.has_legend = bool(show_legend)
    if show_legend:
        chart.legend.position = XL_LEGEND_POSITION.BOTTOM
        chart.legend.include_in_layout = False
    text_color = _rgb(theme.get("text"))
    chart.font.size = Pt(12)
    if text_color is not None:
        chart.font.color.rgb = text_color
    palette = (theme.get("accent") if spec.get("palette") in (None, "theme") else model.PALETTES.get(spec["palette"])) \
        or model.PALETTES["brand"]
    plot = chart.plots[0]
    for i, s in enumerate(plot.series):
        color = _rgb(palette[i % len(palette)])
        if color is None:
            continue
        if kind in ("pie", "doughnut"):
            for j, point in enumerate(s.points):
                pc = _rgb(palette[j % len(palette)])
                point.format.fill.solid()
                point.format.fill.fore_color.rgb = pc
        elif kind in ("line", "radar", "scatter"):
            s.format.line.color.rgb = color
            if kind == "scatter":
                s.format.line.fill.background()
                s.marker.format.fill.solid()
                s.marker.format.fill.fore_color.rgb = color
        else:
            s.format.fill.solid()
            s.format.fill.fore_color.rgb = color


def _write_table(slide: Any, el: dict[str, Any], theme: dict[str, Any]) -> None:
    """A native PowerPoint table: header row in the accent colour, banded rows, the slide shows through other cells."""
    rows = [r for r in el.get("rows") or [] if r]
    if not rows:
        return
    ncols = max(len(r) for r in rows)
    w = max(1.0, float(el.get("w") or 1))
    h = max(1.0, float(el.get("h") or 1))
    frame = slide.shapes.add_table(len(rows), ncols, _emu(el.get("x") or 0), _emu(el.get("y") or 0), _emu(w), _emu(h))
    _name(frame, el)
    table = frame.table
    header = bool(el.get("header"))
    table.first_row = header
    table.horz_banding = bool(el.get("banded"))
    widths = [float(x) for x in el.get("widths") or [] if isinstance(x, (int, float))]
    if len(widths) != ncols or sum(widths) <= 0:
        widths = [1.0] * ncols
    for ci, frac in enumerate(widths):
        table.columns[ci].width = _emu(w * frac / sum(widths))
    for ri in range(len(rows)):
        table.rows[ri].height = _emu(h / len(rows))
    style = dict(el.get("style") or {})
    style.setdefault("fs", 20)
    header_fill = model.resolve_color(el.get("fill") or "@accent1", theme)
    text = model.resolve_color(style.get("color"), theme) or theme.get("text") or "#111827"
    for ri, row in enumerate(rows):
        is_head = header and ri == 0
        for ci in range(ncols):
            data = row[ci] if ci < len(row) else {"runs": []}
            cell = table.cell(ri, ci)
            fill = model.resolve_color(data.get("bg"), theme) or (header_fill if is_head else None)
            if fill and _rgb(fill) is not None:
                cell.fill.solid()
                cell.fill.fore_color.rgb = _rgb(fill)
            elif el.get("banded") and ri % 2 == (1 if header else 0) and _rgb(header_fill) is not None:
                cell.fill.solid()
                cell.fill.fore_color.rgb = _rgb(header_fill)
                _set_alpha(cell._tc.get_or_add_tcPr().find(qn("a:solidFill")), 0.14)
            else:
                cell.fill.background()
            cell_style = {**style, "color": "#ffffff" if is_head and not data.get("bg") else text,
                          "bold": bool(style.get("bold")) or is_head, "pad": 6}
            cell.margin_left = cell.margin_right = _emu(8)
            cell.margin_top = cell.margin_bottom = _emu(4)
            _write_text(cell.text_frame, [{"runs": data.get("runs") or [], "align": data.get("align")}],
                        cell_style, theme, valign="middle")


def _write_element(slide: Any, el: dict[str, Any], theme: dict[str, Any], media: dict[str, bytes]) -> None:
    kind = el.get("type")
    if kind == "text":
        if not _has_text(el.get("paras")):
            return  # empty placeholder
        box = slide.shapes.add_textbox(_emu(el.get("x") or 0), _emu(el.get("y") or 0),
                                       _emu(max(1.0, float(el.get("w") or 1))), _emu(max(1.0, float(el.get("h") or 1))))
        _name(box, el)
        style = el.get("style") or {}
        _write_text(box.text_frame, el.get("paras"), style, theme)
        fill = _rgb(model.resolve_color(style.get("fill"), theme))
        if fill is not None:
            box.fill.solid()
            box.fill.fore_color.rgb = fill
            _set_alpha(box._element.spPr.find(qn("a:solidFill")),
                       float(el["op"]) if el.get("op") is not None else 1.0)
        box.rotation = float(el.get("rot") or 0) % 360
    elif kind == "shape":
        _write_shape(slide, el, theme)
    elif kind == "image":
        _write_image(slide, el, media)
    elif kind == "chart":
        _write_chart(slide, el, theme)
    elif kind == "table":
        _write_table(slide, el, theme)


def _write_transition(slide: Any, name: str | None) -> None:
    if name not in _TRANSITIONS:
        return
    sld = slide._element
    for old in sld.findall(qn("p:transition")):
        sld.remove(old)
    transition = parse_xml(f'<p:transition {nsdecls("p")} spd="med">{_TRANSITIONS[name]}</p:transition>')
    anchor = sld.find(qn("p:clrMapOvr"))
    if anchor is None:
        anchor = sld.find(qn("p:cSld"))
    anchor.addnext(transition)


def _blank_layout(prs: Any) -> Any:
    for layout in prs.slide_layouts:
        if layout.name.lower() == "blank":
            return layout
    return min(prs.slide_layouts, key=lambda lay: len(lay.placeholders))


def export_pptx(deck: dict[str, Any], media: dict[str, bytes]) -> bytes:
    """Native deck -> .pptx bytes. ``media`` maps image sources to their bytes (missing ones are skipped)."""
    media = media or {}
    w = float(deck.get("w") or model.SLIDE_W)
    h = float(deck.get("h") or model.SLIDE_H)
    theme_name = deck.get("theme") if deck.get("theme") in model.SLIDE_THEMES else model.DEFAULT_SLIDE_THEME
    theme = model.slide_theme(theme_name)
    prs = Presentation()
    prs.slide_width = _emu(w)
    prs.slide_height = _emu(h)
    prs.core_properties.title = xml_safe(deck.get("title") or "")[:255]
    prs.core_properties.keywords = f"elvin-ace; theme:{theme_name}"
    prs.core_properties.author = "Elvin Ace"
    layout = _blank_layout(prs)
    for sd in deck.get("slides") or []:
        slide = prs.slides.add_slide(layout)
        try:
            _write_background(slide, sd, theme, media, w, h)
        except Exception:
            logger.warning("pptx export: background of slide %s skipped", sd.get("id"), exc_info=True)
        for el in sd.get("elements") or []:
            try:
                _write_element(slide, el, theme, media)
            except Exception:  # one odd element must not lose the deck
                logger.warning("pptx export: element %s skipped", el.get("id"), exc_info=True)
        notes = xml_safe(sd.get("notes") or "").strip()
        if notes:
            slide.notes_slide.notes_text_frame.text = notes
        _write_transition(slide, sd.get("transition"))
        if sd.get("hidden"):
            slide._element.set("show", "0")
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


# =========================================================================== import
class _Transform:
    """x' = ox + x * sx, y' = oy + y * sy (EMU -> px, through nested groups)."""

    def __init__(self, ox: float, sx: float, oy: float, sy: float) -> None:
        self.ox, self.sx, self.oy, self.sy = ox, sx, oy, sy

    def point(self, x: float, y: float) -> tuple[float, float]:
        return self.ox + x * self.sx, self.oy + y * self.sy

    def box(self, shape: Any) -> tuple[float, float, float, float]:
        x, y = self.point(float(shape.left or 0), float(shape.top or 0))
        return x, y, float(shape.width or 0) * self.sx, float(shape.height or 0) * self.sy

    def group(self, shape: Any) -> _Transform:
        xfrm = shape._element.grpSpPr.find(qn("a:xfrm"))
        if xfrm is None:
            return self

        def pair(tag: str, a: str, b: str) -> tuple[float, float]:
            node = xfrm.find(qn(tag))
            return (float(node.get(a) or 0), float(node.get(b) or 0)) if node is not None else (0.0, 0.0)

        off_x, off_y = pair("a:off", "x", "y")
        ext_x, ext_y = pair("a:ext", "cx", "cy")
        ch_x, ch_y = pair("a:chOff", "x", "y")
        chext_x, chext_y = pair("a:chExt", "cx", "cy")
        gx = ext_x / chext_x if chext_x else 1.0
        gy = ext_y / chext_y if chext_y else 1.0
        return _Transform(self.ox + self.sx * (off_x - ch_x * gx), self.sx * gx,
                          self.oy + self.sy * (off_y - ch_y * gy), self.sy * gy)


class _In:
    def __init__(self) -> None:
        self.images: list[dict[str, Any]] = []
        self.by_hash: dict[str, str] = {}
        self.ids: set[str] = set()

    def image_key(self, blob: bytes, ext: str, name: str) -> str | None:
        digest = hashlib.sha256(blob).hexdigest()
        if digest in self.by_hash:
            return self.by_hash[digest]
        norm = normalize_image(blob, ext)
        if norm is None:
            return None
        key = f"img{len(self.images) + 1}"
        self.images.append({"key": key, "data": norm[0], "ext": norm[1], "name": (name or key)[:80]})
        self.by_hash[digest] = key
        return key

    def element_id(self, shape_name: str) -> tuple[str, str | None]:
        """Our own exports name shapes ``elvin:<role>:<id>`` - keep id and role when they are usable."""
        role = None
        m = re.match(r"^elvin:([A-Za-z-]{0,24}):([A-Za-z0-9_-]{1,40})$", shape_name or "")
        if m:
            role = m.group(1) or None
            if m.group(2) not in self.ids:
                self.ids.add(m.group(2))
                return m.group(2), role
        new = model.new_id("e")
        self.ids.add(new)
        return new, role


def _color_of(color_format: Any) -> str | None:
    try:
        if color_format is None or color_format.type != MSO_COLOR_TYPE.RGB:
            return None
        rgb = str(color_format.rgb)
    except (AttributeError, TypeError, ValueError):
        return None
    return f"#{rgb.lower()}" if _HEX_RE.match(rgb) else None


def _fill_color(fill: Any) -> str | None:
    try:
        if fill.type == MSO_FILL.SOLID:
            return _color_of(fill.fore_color)
        if fill.type == MSO_FILL.GRADIENT and len(fill.gradient_stops):
            return _color_of(fill.gradient_stops[0].color)
    except (AttributeError, TypeError, ValueError, NotImplementedError):
        return None
    return None


def _alpha_of(parent: Any) -> float | None:
    if parent is None:
        return None
    for alpha in parent.iter(qn("a:alpha")):
        try:
            return round(max(0.0, min(1.0, int(alpha.get("val")) / 100000)), 3)
        except (TypeError, ValueError):
            return None
    return None


def _run_dict(run: Any, text: str) -> dict[str, Any]:
    out: dict[str, Any] = {"t": text}
    f = run.font
    if f.bold:
        out["b"] = True
    if f.italic:
        out["i"] = True
    if f.underline:
        out["u"] = True
    r_pr = run._r.rPr
    if r_pr is not None and r_pr.get("strike") in ("sngStrike", "dblStrike"):
        out["s"] = True
    color = _color_of(f.color)
    if color:
        out["c"] = color
    if f.size is not None:
        px = round(f.size.pt / 0.75, 1)
        if 4 <= px <= 400:
            out["sz"] = px
    key = font_key(f.name)
    if key:
        out["f"] = key
    if r_pr is not None:
        hl = r_pr.find(qn("a:highlight"))
        clr = hl.find(qn("a:srgbClr")) if hl is not None else None
        if clr is not None and _HEX_RE.match(clr.get("val") or ""):
            out["bg"] = f"#{clr.get('val').lower()}"
    try:
        href = run.hyperlink.address
    except (AttributeError, KeyError, ValueError):
        href = None
    if href and _HREF_RE.match(href):
        out["href"] = href[:2000]
    return out


def _read_text(tf: Any, *, body: bool) -> tuple[list[dict[str, Any]], list[float]]:
    paras: list[dict[str, Any]] = []
    sizes: list[float] = []
    for p in list(tf.paragraphs)[:500]:
        runs: list[dict[str, Any]] = []
        for child in p._p.iterchildren():
            tag = child.tag
            if tag == qn("a:r"):
                run = _Run(child, p)
                item = _run_dict(run, run.text)
                if "sz" in item:
                    sizes.append(item["sz"])
                runs.append(item)
            elif tag == qn("a:br"):
                runs.append({"t": "\n"})
            elif tag == qn("a:fld"):
                t = child.find(qn("a:t"))
                if t is not None and t.text:
                    runs.append({"t": t.text})
        entry: dict[str, Any] = {"runs": merge_runs(runs)}
        p_pr = p._p.pPr
        if p_pr is not None and p_pr.find(qn("a:buAutoNum")) is not None:
            entry["bullet"] = "num"
        elif p_pr is not None and (p_pr.find(qn("a:buChar")) is not None or p_pr.find(qn("a:buBlip")) is not None):
            entry["bullet"] = True
        elif body and (p_pr is None or p_pr.find(qn("a:buNone")) is None) and entry["runs"]:
            entry["bullet"] = True  # body placeholders inherit bullets from the master
        if p.level:
            entry["level"] = max(0, min(4, int(p.level)))
        if p.alignment in _ALIGN_BACK:
            entry["align"] = _ALIGN_BACK[p.alignment]
        paras.append(entry)
    while paras and not model.runs_text(paras[-1]["runs"]).strip():
        paras.pop()
    return paras, sizes


def _role_of(shape: Any) -> str | None:
    if not getattr(shape, "is_placeholder", False):
        return None
    try:
        ph = shape.placeholder_format.type
    except (AttributeError, ValueError):
        return None
    if ph in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE, PP_PLACEHOLDER.VERTICAL_TITLE):
        return "title"
    if ph == PP_PLACEHOLDER.SUBTITLE:
        return "subtitle"
    if ph in (PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT, PP_PLACEHOLDER.VERTICAL_BODY):
        return "body"
    return None


def _base(inp: _In, shape: Any, xf: _Transform, kind: str) -> dict[str, Any]:
    x, y, w, h = xf.box(shape)
    el_id, role = inp.element_id(getattr(shape, "name", "") or "")
    el: dict[str, Any] = {"id": el_id, "type": kind, "x": round(x, 1), "y": round(y, 1),
                          "w": round(max(0.0, min(20000.0, w)), 1), "h": round(max(0.0, min(20000.0, h)), 1),
                          "rot": round(float(getattr(shape, "rotation", 0) or 0), 2) % 360}
    if role:
        el["role"] = role
    xfrm = _xfrm(shape)
    if xfrm is not None:
        if xfrm.get("flipH") in ("1", "true"):
            el["flipH"] = True
        if xfrm.get("flipV") in ("1", "true"):
            el["flipV"] = True
    return el


def _text_element(inp: _In, shape: Any, xf: _Transform) -> dict[str, Any] | None:
    role = _role_of(shape)
    paras, sizes = _read_text(shape.text_frame, body=role == "body")
    if not paras:
        return None
    el = _base(inp, shape, xf, "text")
    if role and not el.get("role"):
        el["role"] = role
    defaults = {"title": 52.0, "subtitle": 28.0}
    fs = max(set(sizes), key=sizes.count) if sizes else defaults.get(el.get("role") or "", 24.0)
    tf = shape.text_frame
    anchor = _ANCHOR_BACK.get(tf.vertical_anchor) or ("middle" if el.get("role") == "title" else "top")
    style: dict[str, Any] = {"fs": fs, "font": "heading" if el.get("role") == "title" else "body", "valign": anchor}
    fill = _fill_color(shape.fill) if hasattr(shape, "fill") else None
    if fill:
        style["fill"] = fill
    el["paras"] = paras
    el["style"] = style
    return el


def _shape_element(inp: _In, shape: Any, xf: _Transform) -> dict[str, Any]:
    el = _base(inp, shape, xf, "shape")
    try:
        kind = SHAPES_BACK.get(shape.auto_shape_type, "rect")
    except (ValueError, NotImplementedError, AttributeError):
        kind = "rect"
    el["shape"] = kind
    sp_pr = shape._element.find(qn("p:spPr"))
    fill = _fill_color(shape.fill)
    el["fill"] = fill
    if fill:
        alpha = _alpha_of(sp_pr.find(qn("a:solidFill")) if sp_pr is not None else None)
        if alpha is not None and alpha < 1:
            el["op"] = alpha
    line_color = None
    try:
        if shape.line.fill.type == MSO_FILL.SOLID:
            line_color = _color_of(shape.line.color)
    except (AttributeError, TypeError, ValueError):
        line_color = None
    el["stroke"] = line_color
    width = shape.line.width if line_color else None
    el["sw"] = round(min(80.0, (width.pt / 0.75) if width else 2.0), 2) if line_color else 0
    if kind == "roundRect":
        try:
            el["radius"] = round(float(shape.adjustments[0]) * min(el["w"], el["h"]), 1)
        except (IndexError, TypeError, ValueError):
            el["radius"] = 16
    if shape.has_text_frame:
        paras, sizes = _read_text(shape.text_frame, body=False)
        if paras:
            el["paras"] = paras
            el["style"] = {"fs": max(set(sizes), key=sizes.count) if sizes else 20.0, "align": "center",
                           "valign": _ANCHOR_BACK.get(shape.text_frame.vertical_anchor) or "middle"}
    return el


def _line_element(inp: _In, shape: Any, xf: _Transform) -> dict[str, Any]:
    x1, y1 = xf.point(float(shape.begin_x), float(shape.begin_y))
    x2, y2 = xf.point(float(shape.end_x), float(shape.end_y))
    length = math.hypot(x2 - x1, y2 - y1)
    angle = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 360
    ln = shape._element.spPr.find(qn("a:ln"))
    head = ln.find(qn("a:headEnd")) if ln is not None else None
    tail = ln.find(qn("a:tailEnd")) if ln is not None else None
    has_head = head is not None and head.get("type", "none") != "none"
    has_tail = tail is not None and tail.get("type", "none") != "none"
    el_id, role = inp.element_id(getattr(shape, "name", "") or "")
    color = None
    try:
        color = _color_of(shape.line.color)
    except (AttributeError, TypeError, ValueError):
        color = None
    width = shape.line.width
    el: dict[str, Any] = {"id": el_id, "type": "shape", "shape": "arrow" if (has_head or has_tail) else "line",
                          "x": round((x1 + x2) / 2 - length / 2, 1), "y": round((y1 + y2) / 2 - 10, 1),
                          "w": round(max(1.0, length), 1), "h": 20, "rot": round(angle, 2), "fill": None,
                          "stroke": color or "#111827",
                          "sw": round(min(80.0, (width.pt / 0.75) if width else 2.0), 2)}
    if has_head and not has_tail:
        el["flipH"] = True
    if role:
        el["role"] = role
    alpha = _alpha_of(ln)
    if alpha is not None and alpha < 1:
        el["op"] = alpha
    return el


def _image_element(inp: _In, shape: Any, xf: _Transform) -> dict[str, Any] | None:
    try:
        image = shape.image
        blob, ext = image.blob, image.ext
    except (AttributeError, KeyError, ValueError):  # linked or missing picture
        return None
    key = inp.image_key(blob, ext, getattr(shape, "name", "") or "")
    if key is None:
        return None
    el = _base(inp, shape, xf, "image")
    el["src"] = f"pending:{key}"
    crop = {}
    for k, attr in (("l", "crop_left"), ("t", "crop_top"), ("r", "crop_right"), ("b", "crop_bottom")):
        try:
            val = float(getattr(shape, attr) or 0)
        except (TypeError, ValueError):
            val = 0.0
        if val > 0:
            crop[k] = round(min(0.95, val), 4)
    el["crop"] = crop
    return el


def _chart_element(inp: _In, shape: Any, xf: _Transform) -> dict[str, Any] | None:
    chart = shape.chart
    try:
        ct = chart.chart_type
    except (AttributeError, IndexError, KeyError, NotImplementedError, TypeError, ValueError):
        ct = None
    kind = next((k for k, v in CHARTS.items() if v == ct and k != "combo"), None)
    names = str(ct).upper() if ct is not None else ""
    if kind is None:
        kind = ("pie" if "PIE" in names else "doughnut" if "DOUGHNUT" in names else "hbar" if "BAR" in names
                else "line" if "LINE" in names else "area" if "AREA" in names else "scatter" if "XY" in names
                or "BUBBLE" in names else "radar" if "RADAR" in names else "bar")
    plots = list(chart.plots)
    if len(plots) > 1:
        kind = "combo"
    labels: list[Any] = []
    series: list[dict[str, Any]] = []
    for plot in plots:
        if not labels:
            try:
                labels = [("" if c is None else str(c)) for c in plot.categories][:1000]
            except (AttributeError, IndexError, KeyError, NotImplementedError, TypeError, ValueError):
                labels = []
        for s in plot.series:
            try:
                values = _numbers(list(s.values))[:1000]
            except (AttributeError, IndexError, KeyError, NotImplementedError, TypeError, ValueError):
                values = []
            series.append({"name": str(s.name or "Series")[:200], "data": values})
    if kind == "scatter" and plots:
        first = plots[0].series[0] if plots[0].series else None
        if first is not None:
            xs = first._element.xpath("./c:xVal//c:pt/c:v")
            labels = []
            for node in xs[:1000]:
                try:
                    labels.append(float(node.text))
                except (TypeError, ValueError):
                    labels.append(None)
    if not series:
        return None
    el = _base(inp, shape, xf, "chart")
    title = ""
    try:
        if chart.has_title and chart.chart_title.has_text_frame:
            title = chart.chart_title.text_frame.text
    except (AttributeError, IndexError, KeyError, NotImplementedError, TypeError, ValueError):
        title = ""
    el["chart"] = {"kind": kind, "title": title[:300], "labels": labels, "series": series[:16],
                   "legend": bool(getattr(chart, "has_legend", True))}
    return el


def _table_element(inp: _In, shape: Any, xf: _Transform) -> dict[str, Any] | None:
    """A native table element (cell text with its formatting, cell colours, header / banding, column widths)."""
    table = shape.table
    rows: list[list[dict[str, Any]]] = []
    sizes: list[float] = []
    for row in list(table.rows)[: model.MAX_TABLE_ROWS]:
        cells = []
        for cell in list(row.cells)[: model.MAX_TABLE_COLS]:
            paras, fs = _read_text(cell.text_frame, body=False)
            sizes.extend(fs)
            runs: list[dict[str, Any]] = []
            for k, p in enumerate(paras):
                if k and runs:
                    runs.append({"t": "\n"})
                runs.extend(p.get("runs") or [])
            data: dict[str, Any] = {"runs": merge_runs(runs, 2000)}
            with contextlib.suppress(Exception):
                bg = _fill_color(cell.fill)
                if bg:
                    data["bg"] = bg
            align = paras[0].get("align") if paras else None
            if align in ("center", "right"):
                data["align"] = align
            cells.append(data)
        if cells:
            rows.append(cells)
    if not rows or not any(model.runs_text(c["runs"]).strip() for r in rows for c in r):
        return None
    el = _base(inp, shape, xf, "table")
    el["rows"] = rows
    el["header"] = bool(getattr(table, "first_row", False))
    el["banded"] = bool(getattr(table, "horz_banding", False))
    widths = [float(col.width or 0) for col in list(table.columns)[: model.MAX_TABLE_COLS]]
    if widths and sum(widths) > 0:
        el["widths"] = [round(x / sum(widths), 4) for x in widths]
    el["style"] = {"fs": round(min(sizes), 1) if sizes else 18.0, "font": "body"}
    return el


def _read_shape(inp: _In, shape: Any, xf: _Transform, out: list[dict[str, Any]]) -> None:
    if len(out) >= model.MAX_ELEMENTS:
        return
    try:
        st = shape.shape_type
    except (AttributeError, KeyError, NotImplementedError, ValueError):
        st = None
    el: dict[str, Any] | None = None
    if st == MSO_SHAPE_TYPE.GROUP:
        inner = xf.group(shape)
        for child in shape.shapes:
            _read_shape(inp, child, inner, out)
        return
    if getattr(shape, "has_chart", False):
        el = _chart_element(inp, shape, xf)
    elif getattr(shape, "has_table", False):
        el = _table_element(inp, shape, xf)
    elif st in (MSO_SHAPE_TYPE.PICTURE, MSO_SHAPE_TYPE.LINKED_PICTURE) or hasattr(shape, "image"):
        el = _image_element(inp, shape, xf)
    elif st == MSO_SHAPE_TYPE.LINE or hasattr(shape, "begin_x"):
        el = _line_element(inp, shape, xf)
    elif st == MSO_SHAPE_TYPE.AUTO_SHAPE:
        el = _shape_element(inp, shape, xf)
    elif getattr(shape, "has_text_frame", False) and shape.has_text_frame:
        el = _text_element(inp, shape, xf)
    if el is not None:
        out.append(el)


def _background(inp: _In, slide: Any, sw: int, sh: int, shapes: list[Any]) -> tuple[dict[str, Any], int]:
    """(bg dict, number of leading shapes that make up the background)."""
    bg: dict[str, Any] = {}
    c_sld = slide._element.cSld
    bg_el = c_sld.bg
    if bg_el is not None:
        bg_pr = bg_el.find(qn("p:bgPr"))
        if bg_pr is not None:
            solid = bg_pr.find(qn("a:solidFill"))
            grad = bg_pr.find(qn("a:gradFill"))
            if solid is not None:
                clr = solid.find(qn("a:srgbClr"))
                if clr is not None and _HEX_RE.match(clr.get("val") or ""):
                    bg["color"] = f"#{clr.get('val').lower()}"
            elif grad is not None:
                colors = [c.get("val") for c in grad.iter(qn("a:srgbClr")) if _HEX_RE.match(c.get("val") or "")]
                lin = grad.find(qn("a:lin"))
                clockwise = int(lin.get("ang") or 0) / 60000 if lin is not None else 90.0
                if len(colors) >= 2:
                    bg["gradient"] = [f"#{colors[0].lower()}", f"#{colors[-1].lower()}",
                                      round((clockwise + 90.0) % 360.0, 2)]
                elif colors:
                    bg["color"] = f"#{colors[0].lower()}"
    used = 0
    if shapes:
        first = shapes[0]
        try:
            covers = (getattr(first, "shape_type", None) == MSO_SHAPE_TYPE.PICTURE
                      and abs(int(first.left or 0)) <= sw * 0.02 and abs(int(first.top or 0)) <= sh * 0.02
                      and int(first.width or 0) >= sw * 0.97 and int(first.height or 0) >= sh * 0.97)
        except (AttributeError, TypeError, ValueError):
            covers = False
        if covers:
            try:
                key = inp.image_key(first.image.blob, first.image.ext, "background")
            except (AttributeError, KeyError, ValueError):
                key = None
            if key:
                bg["image"] = f"pending:{key}"
                used = 1
                if len(shapes) > 1 and getattr(shapes[1], "name", "") == "Background dim":
                    sp_pr = shapes[1]._element.find(qn("p:spPr"))
                    alpha = _alpha_of(sp_pr.find(qn("a:solidFill")) if sp_pr is not None else None)
                    if alpha:
                        bg["dim"] = round(min(0.9, alpha), 3)
                    used = 2
    return bg, used


def _read_slide(inp: _In, slide: Any, sw: int, sh: int, scale: float) -> dict[str, Any]:
    shapes = list(slide.shapes)
    bg, skip = _background(inp, slide, sw, sh, shapes)
    xf = _Transform(0.0, scale, 0.0, scale)
    elements: list[dict[str, Any]] = []
    for shape in shapes[skip:]:
        try:
            _read_shape(inp, shape, xf, elements)
        except Exception:  # an odd shape must not stop the import
            logger.debug("pptx import: shape skipped", exc_info=True)
    notes = ""
    try:
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text or ""
    except (AttributeError, KeyError, ValueError):
        notes = ""
    transition = "none"
    tr = slide._element.find(qn("p:transition"))
    if tr is not None:
        kinds = [etree_local(child.tag) for child in tr.iterchildren()]
        transition = next((_TRANSITIONS_BACK[k] for k in kinds if k in _TRANSITIONS_BACK), "fade")
    slide_dict: dict[str, Any] = {"id": model.new_id("s"), "layout": "blank", "bg": bg, "transition": transition,
                                  "notes": notes[:20000], "elements": elements[: model.MAX_ELEMENTS]}
    if slide._element.get("show") in ("0", "false"):
        slide_dict["hidden"] = True
    return slide_dict


def etree_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def import_pptx(data: bytes, *, title: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """.pptx bytes -> (native deck, pictures). Picture sources are ``pending:<key>`` placeholders."""
    prs = Presentation(io.BytesIO(data))
    sw = int(prs.slide_width or 12192000)
    sh = int(prs.slide_height or 6858000)
    scale = model.SLIDE_W / sw
    height = round(max(180.0, min(4000.0, sh * scale)), 1)
    keywords = prs.core_properties.keywords or ""
    m = re.search(r"theme:([a-z]+)", keywords)
    theme = m.group(1) if m and m.group(1) in model.SLIDE_THEMES else "minimal"
    inp = _In()
    slides = [_read_slide(inp, slide, sw, sh, scale) for slide in list(prs.slides)[: model.MAX_SLIDES]]
    if not slides:
        slides = [model.new_slide("blank")]
    first_title = next((model.paras_text(e.get("paras"), " ") for e in slides[0]["elements"]
                        if e.get("role") == "title" and e.get("paras")), "")
    deck_title = ((prs.core_properties.title or "").strip() or first_title.strip() or title or "Imported deck")[:200]
    deck = {"type": "eslides", "v": 1, "title": deck_title, "theme": theme, "w": float(model.SLIDE_W),
            "h": height, "slides": slides}
    used = model.collect_srcs("slides", deck)
    images = [img for img in inp.images if f"pending:{img['key']}" in used]
    return deck, images
