"""Excel (.xlsx) and CSV export / import for spreadsheets (.esheet).

* :func:`export_xlsx` - values and formulas (references to other sheets follow Excel's sheet titles), number formats,
  bold/italic/underline/colour/fill/alignment, column widths, frozen header rows, auto-filter, conditional formatting
  (colour scales, data bars), NATIVE Excel charts for every sheet chart (bar, horizontal bar, stacked, line, area,
  pie, doughnut, radar, polar -> filled radar, scatter, combo = bars + lines) with titles, palette colours and linear
  trend lines, and the floating pictures / shapes / text boxes of a sheet as pictures anchored to their cells.
* :func:`import_xlsx` - formulas are kept when the engine supports every function and every sheet they refer to
  (other sheets included), otherwise Excel's cached value is used; formats, styles, widths, frozen rows,
  conditional formats and charts come back too.
* :func:`export_csv` / :func:`import_csv` - computed display values; delimiter sniffing (, ; tab), BOM, numbers,
  percentages, currencies and ISO dates.
"""

from __future__ import annotations

import csv
import io
import logging
import math
import re
from datetime import date, datetime, time
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.chart import (
    AreaChart,
    BarChart,
    DoughnutChart,
    LineChart,
    PieChart,
    RadarChart,
    Reference,
    ScatterChart,
    Series,
)
from openpyxl.chart.marker import DataPoint
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.chart.trendline import Trendline
from openpyxl.drawing.line import LineProperties
from openpyxl.formatting.rule import ColorScaleRule, DataBarRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.services.office import formula as fx
from app.services.office import model

logger = logging.getLogger(__name__)

NUMBER_FORMATS = {"number": "#,##0.00", "integer": "#,##0", "currency": '"$"#,##0.00', "percent": "0.00%",
                  "date": "yyyy-mm-dd", "text": "@"}
_DEFAULT_THEME = model.DOC_THEMES[model.DEFAULT_DOC_THEME]
_SHEET_TITLE_BAD = re.compile(r"[\[\]:*?/\\]")
_SHEET_REF = re.compile(r"^(?:(?:'((?:[^']|'')+)'|([^'!]+))!)?(\$?[A-Za-z]{1,3}\$?\d+(?::\$?[A-Za-z]{1,3}\$?\d+)?)$")
_PX_PER_CM = 96 / 2.54


# =========================================================================== helpers
def _argb(color: str | None) -> str | None:
    h = model.hex6(model.resolve_color(color, _DEFAULT_THEME))
    return f"FF{h}" if h else None


def _clean_text(value: str) -> str:
    return ILLEGAL_CHARACTERS_RE.sub("", value)[:32767]


def _excel_title(name: str, taken: set[str]) -> str:
    base = _SHEET_TITLE_BAD.sub("_", _clean_text(name or "Sheet")).strip().strip("'")[:31] or "Sheet"
    title = base
    n = 2
    while title.lower() in taken:
        suffix = f" ({n})"
        title = base[: 31 - len(suffix)] + suffix
        n += 1
    taken.add(title.lower())
    return title


def _palette(name: str | None) -> list[str]:
    return model.PALETTES.get(name or "", model.PALETTES["brand"])


# =========================================================================== export
def _chart_object(kind: str) -> Any:
    if kind in ("bar", "hbar", "stacked", "combo"):
        chart = BarChart()
        chart.type = "bar" if kind == "hbar" else "col"
        if kind == "stacked":
            chart.grouping = "stacked"
            chart.overlap = 100
        return chart
    if kind == "line":
        return LineChart()
    if kind == "area":
        return AreaChart()
    if kind == "pie":
        return PieChart()
    if kind == "doughnut":
        return DoughnutChart()
    if kind in ("radar", "polar"):
        chart = RadarChart()
        if kind == "polar":
            chart.type = "filled"
        return chart
    if kind == "scatter":
        chart = ScatterChart()
        chart.style = 13
        return chart
    return BarChart()


def _colorize(chart: Any, kind: str, colors: list[str]) -> None:
    for i, s in enumerate(chart.series):
        hex_ = colors[i % len(colors)].lstrip("#")[:6].upper()
        if kind == "scatter":
            s.marker.symbol = "circle"
            s.marker.size = 7
            s.marker.graphicalProperties = GraphicalProperties(solidFill=hex_, ln=LineProperties(solidFill=hex_))
            s.graphicalProperties = GraphicalProperties(ln=LineProperties(noFill=True))
        elif kind in ("line", "radar"):
            s.graphicalProperties = GraphicalProperties(ln=LineProperties(solidFill=hex_, w=28575))
        else:
            s.graphicalProperties = GraphicalProperties(solidFill=hex_, ln=LineProperties(solidFill=hex_))
    if kind in ("pie", "doughnut") and chart.series:
        s = chart.series[0]
        n = 0
        if s.val is not None and s.val.numRef is not None:
            try:
                c1, r1, c2, r2 = fx.parse_range(_SHEET_REF.match(s.val.numRef.f).group(3).replace("$", ""))
                n = max(c2 - c1, r2 - r1) + 1
            except (AttributeError, ValueError):
                n = 0
        for j in range(min(n, 64)):
            pt = DataPoint(idx=j)
            pt.graphicalProperties = GraphicalProperties(solidFill=colors[j % len(colors)].lstrip("#")[:6].upper())
            s.dPt.append(pt)


def _build_chart(ws: Any, spec: dict[str, Any]) -> Any | None:
    try:
        c1, r1, c2, r2 = fx.parse_range(str(spec.get("range") or ""))
    except ValueError:
        return None
    kind = spec.get("type") or "bar"
    by_rows = spec.get("series") == "rows"
    min_col, max_col, min_row, max_row = c1 + 1, c2 + 1, r1 + 1, r2 + 1
    chart = _chart_object(kind)
    if kind == "scatter":
        if max_col <= min_col or max_row <= min_row:
            return None
        xvalues = Reference(ws, min_col=min_col, min_row=min_row + 1, max_row=max_row)
        for col in range(min_col + 1, max_col + 1):
            values = Reference(ws, min_col=col, min_row=min_row, max_row=max_row)
            chart.series.append(Series(values, xvalues, title_from_data=True))
    elif by_rows and max_row > min_row:
        data = Reference(ws, min_col=min_col, max_col=max_col, min_row=min_row + 1, max_row=max_row)
        chart.add_data(data, from_rows=True, titles_from_data=True)
        if max_col > min_col:
            chart.set_categories(Reference(ws, min_col=min_col + 1, max_col=max_col, min_row=min_row))
    elif max_col > min_col:
        data = Reference(ws, min_col=min_col + 1, max_col=max_col, min_row=min_row, max_row=max_row)
        chart.add_data(data, titles_from_data=True)
        chart.set_categories(Reference(ws, min_col=min_col, min_row=min_row + 1, max_row=max_row))
    else:
        chart.add_data(Reference(ws, min_col=min_col, min_row=min_row, max_row=max_row), titles_from_data=True)
    if not chart.series:
        return None
    colors = _palette(spec.get("palette"))
    if kind == "combo" and len(chart.series) > 1:
        line = LineChart()
        for s in chart.series[1:]:
            line.series.append(s)
        chart.series = chart.series[:1]
        _colorize(chart, "bar", colors)
        _colorize(line, "line", colors[1:] + colors[:1])
        chart += line
    else:
        _colorize(chart, kind, colors)
    if spec.get("trend") and kind in ("bar", "line", "scatter", "area", "combo"):
        for s in chart.series:
            s.trendline = Trendline(trendlineType="linear")
    title = _clean_text(str(spec.get("title") or "")).strip()
    if title:
        chart.title = title[:250]
    chart.width = max(6.0, min(60.0, float(spec.get("w") or 480) / _PX_PER_CM))
    chart.height = max(4.0, min(40.0, float(spec.get("h") or 300) / _PX_PER_CM))
    return chart


def _element_picture(el: dict[str, Any], media: dict[str, bytes]) -> tuple[bytes, float, float] | None:
    """PNG + display size (px, rotation included) of a floating element of a sheet."""
    from app.services.office import docx_io

    if el.get("type") == "image":
        data = media.get(el.get("src") or "")
        return docx_io._picture_png(data, el) if data else None  # noqa: SLF001 - shared picture pipeline
    layer = docx_io.render_element(el, model.slide_theme("minimal"), media, scale=2.0)
    if layer is None:
        return None
    buf = io.BytesIO()
    layer.save(buf, "PNG", optimize=True)
    return buf.getvalue(), layer.width / 2.0, layer.height / 2.0


def _write_elements(ws: Any, sh: dict[str, Any], media: dict[str, bytes]) -> None:
    """Floating pictures / shapes as pictures anchored to the cell under their top-left corner. The sheet's default
    row height and column width follow the editor's grid (26 px / 104 px) so they land where they were placed."""
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
    from openpyxl.drawing.xdr import XDRPositiveSize2D
    from openpyxl.utils.units import pixels_to_EMU

    elements = [e for e in sh.get("elements") or [] if isinstance(e, dict)]
    if not elements:
        return
    ws.sheet_format.defaultRowHeight = round(fx.SHEET_ROW_PX * 0.75, 2)
    ws.sheet_format.customHeight = True
    ws.sheet_format.defaultColWidth = round(fx.SHEET_COL_PX / 7.0, 2)
    lefts = [fx.col_left(sh, c) for c in range(int(sh.get("cols") or 26) + 1)]
    for el in elements[: model.MAX_ELEMENTS]:
        try:
            pic = _element_picture(el, media)
        except Exception:  # one odd element must not lose the workbook
            logger.debug("xlsx export: element %s skipped", el.get("id"), exc_info=True)
            continue
        if pic is None:
            continue
        png, w, h = pic
        cx = float(el.get("x") or 0) + float(el.get("w") or 0) / 2
        cy = float(el.get("y") or 0) + float(el.get("h") or 0) / 2
        x, y = max(0.0, cx - w / 2), max(0.0, cy - h / 2)
        col = max(0, min(len(lefts) - 2, sum(1 for left in lefts[1:] if left <= x)))
        row = int(y // fx.SHEET_ROW_PX)
        img = XLImage(io.BytesIO(png))
        img.width, img.height = round(w), round(h)
        marker = AnchorMarker(col=col, colOff=pixels_to_EMU(round(x - lefts[col])), row=row,
                              rowOff=pixels_to_EMU(round(y - row * fx.SHEET_ROW_PX)))
        img.anchor = OneCellAnchor(_from=marker, ext=XDRPositiveSize2D(pixels_to_EMU(round(w)),
                                                                        pixels_to_EMU(round(h))))
        ws.add_image(img)


def _write_sheet(ws: Any, sh: dict[str, Any], titles: dict[str, str] | None = None,
                 media: dict[str, bytes] | None = None) -> None:
    cells = sh.get("cells") or {}

    def excel_names(name: str) -> str:  # sheet names in formulas -> the (possibly shortened) Excel titles
        return (titles or {}).get(name.strip().lower(), name)

    for ref, cell in cells.items():
        try:
            col, row = fx.parse_ref(ref)
        except ValueError:
            continue
        xc = ws.cell(row=row + 1, column=col + 1)
        if cell.get("f"):
            text = str(cell["f"])
            xc.value = fx.map_sheet_refs(text, excel_names) if "!" in text and titles else text
        else:
            v = cell.get("v")
            if isinstance(v, str):
                xc.value = _clean_text(v)
                if v.startswith("="):
                    xc.data_type = "s"  # a literal text, not a formula
            elif isinstance(v, (bool, int, float)) and not (isinstance(v, float) and not math.isfinite(v)):
                xc.value = v
        if cell.get("fmt") in NUMBER_FORMATS:
            xc.number_format = NUMBER_FORMATS[cell["fmt"]]
        color = _argb(cell.get("c"))
        if cell.get("b") or cell.get("i") or cell.get("u") or color:
            xc.font = Font(bold=bool(cell.get("b")), italic=bool(cell.get("i")),
                           underline="single" if cell.get("u") else None, color=color)
        fill = _argb(cell.get("bg"))
        if fill:
            xc.fill = PatternFill(fill_type="solid", start_color=fill, end_color=fill)
        if cell.get("al") in ("left", "center", "right"):
            xc.alignment = Alignment(horizontal=cell["al"])
    for letters, px in (sh.get("colw") or {}).items():
        if re.fullmatch(r"[A-Z]{1,3}", letters):
            ws.column_dimensions[letters].width = round(max(2.0, float(px) / 7.0), 2)
    freeze = int(sh.get("freeze") or 0)
    if freeze > 0:
        ws.freeze_panes = f"A{freeze + 1}"
    ncols, nrows = fx.used_bounds(cells)
    if sh.get("filter") and ncols and nrows:
        ws.auto_filter.ref = f"A1:{get_column_letter(ncols)}{nrows}"
    for cf in sh.get("cf") or []:
        rng = str(cf.get("range") or "").replace("$", "")
        if not rng:
            continue
        colors = [c for c in (_argb(x) for x in cf.get("colors") or []) if c]
        if cf.get("type") == "bars":
            rule = DataBarRule(start_type="min", end_type="max", color=colors[0] if colors else "FF638EC6",
                               showValue=True)
        elif len(colors) >= 3:
            rule = ColorScaleRule(start_type="min", start_color=colors[0], mid_type="percentile", mid_value=50,
                                  mid_color=colors[1], end_type="max", end_color=colors[2])
        else:
            rule = ColorScaleRule(start_type="min", start_color=colors[0] if colors else "FFF8696B",
                                  end_type="max", end_color=colors[1] if len(colors) > 1 else "FF63BE7B")
        try:
            ws.conditional_formatting.add(rng, rule)
        except (ValueError, TypeError):
            logger.debug("conditional format %s skipped", rng)
    anchor_col = get_column_letter(max(ncols, 1) + 2)
    row_cursor = 2
    for spec in (sh.get("charts") or [])[: model.MAX_CHARTS]:
        try:
            chart = _build_chart(ws, spec)
        except Exception:
            logger.warning("xlsx export: chart %s skipped", spec.get("id"), exc_info=True)
            chart = None
        if chart is None:
            continue
        ws.add_chart(chart, f"{anchor_col}{row_cursor}")
        row_cursor += max(14, int(float(spec.get("h") or 300) / 20) + 2)
    try:
        _write_elements(ws, sh, media or {})
    except Exception:  # the cells and charts are worth more than the floating pictures
        logger.warning("xlsx export: floating objects of %s skipped", sh.get("name"), exc_info=True)


def export_xlsx(book: dict[str, Any], media: dict[str, bytes] | None = None) -> bytes:
    """Native workbook -> .xlsx bytes (formulas stay formulas; Excel recalculates on open). ``media`` maps the image
    sources of floating pictures to their bytes."""
    wb = Workbook()
    wb.remove(wb.active)
    taken: set[str] = set()
    sheets = book.get("sheets") or [model.new_sheet()]
    titles = {str(sh.get("name") or "Sheet").strip().lower(): _excel_title(str(sh.get("name") or "Sheet"), taken)
              for sh in sheets}
    for sh in sheets:
        ws = wb.create_sheet(title=titles[str(sh.get("name") or "Sheet").strip().lower()])
        _write_sheet(ws, sh, titles, media)
    active = int(book.get("active") or 0)
    if 0 <= active < len(wb.worksheets):
        wb.active = active
    wb.properties.title = _clean_text(str(book.get("title") or ""))[:255]
    wb.properties.creator = "Elvin Ace"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# =========================================================================== import
def _fmt_name(cell: Any) -> str | None:
    nf = str(cell.number_format or "General")
    low = nf.lower()
    if low == "general":
        return None
    if nf == "@":
        return "text"
    if "%" in nf:
        return "percent"
    if any(sym in nf for sym in ("$", "€", "£", "¥")) or "[$" in nf:
        return "currency"
    if getattr(cell, "is_date", False) or re.search(r"(yy|dd|mmm|m/d|d/m)", low):
        return "date"
    if "0.0" in nf or "#.#" in nf:
        return "number"
    if "0" in nf:
        return "integer"
    return None


def _color_hex(color: Any) -> str | None:
    try:
        if color is None or getattr(color, "type", None) != "rgb":
            return None
        rgb = str(color.rgb)
    except (AttributeError, TypeError, ValueError):
        return None
    if not re.fullmatch(r"[0-9A-Fa-f]{6,8}", rgb):
        return None
    return f"#{rgb[-6:].lower()}"


def _supported_formula(text: str, sheets: dict[str, str] | None = None) -> bool:
    """The engine can evaluate it: known functions, no external workbooks, other sheets only when they are imported
    too (``sheets`` = Excel title (lower case) -> native sheet name)."""
    if "[" in text:
        return False
    try:
        fx.parse(text)
    except (fx.FormulaSyntaxError, ValueError, RecursionError):
        return False
    if any(s.strip().lower() not in (sheets or {}) for s in fx.referenced_sheets(text)):
        return False
    return fx.referenced_functions(text) <= fx.SUPPORTED_FUNCTIONS


def _plain(value: Any) -> tuple[Any, str | None]:
    """A cached / literal Excel value as a native cell value (+ format hint for dates)."""
    if value is None:
        return None, None
    if isinstance(value, bool):
        return value, None
    if isinstance(value, (int, float)):
        return (value, None) if math.isfinite(float(value)) else (None, None)
    if isinstance(value, datetime):
        return fx.date_to_serial(value.date()), "date"
    if isinstance(value, date):
        return fx.date_to_serial(value), "date"
    if isinstance(value, time):
        return value.isoformat(timespec="minutes"), None
    text = str(value)[:32000]
    return (text, None) if text != "" else (None, None)


def _range_of(ref_text: str | None, sheet_title: str) -> tuple[int, int, int, int] | None:
    if not ref_text:
        return None
    m = _SHEET_REF.match(ref_text.strip())
    if not m:
        return None
    sheet = (m.group(1) or "").replace("''", "'") or m.group(2)
    if sheet and sheet != sheet_title:
        return None
    try:
        return fx.parse_range(m.group(3).replace("$", ""))
    except ValueError:
        return None


def _chart_title(chart: Any) -> str:
    t = getattr(chart, "title", None)
    try:
        if t is not None and t.tx is not None and t.tx.rich is not None:
            return "".join(r.t or "" for p in t.tx.rich.p for r in (p.r or []))[:300]
    except AttributeError:
        pass
    return ""


def _chart_kind(chart: Any, parts: list[Any]) -> str:
    names = [type(c).__name__ for c in parts]
    if "BarChart" in names and "LineChart" in names:
        return "combo"
    name = names[0] if names else type(chart).__name__
    first = parts[0] if parts else chart
    if name in ("BarChart", "BarChart3D"):
        if getattr(first, "grouping", None) in ("stacked", "percentStacked"):
            return "stacked"
        return "hbar" if getattr(first, "type", "col") == "bar" else "bar"
    if name in ("LineChart", "LineChart3D", "StockChart"):
        return "line"
    if name in ("AreaChart", "AreaChart3D"):
        return "area"
    if name in ("PieChart", "PieChart3D", "ProjectedPieChart"):
        return "pie"
    if name == "DoughnutChart":
        return "doughnut"
    if name == "RadarChart":
        return "polar" if getattr(first, "type", None) == "filled" else "radar"
    if name in ("ScatterChart", "BubbleChart"):
        return "scatter"
    return "bar"


def _read_chart(chart: Any, sheet_title: str) -> dict[str, Any] | None:
    parts = list(getattr(chart, "_charts", None) or [chart])
    series = [s for part in parts for s in getattr(part, "series", [])]
    boxes: list[tuple[int, int, int, int]] = []
    vertical = 0
    for s in series:
        refs = []
        for holder in (s.val, s.cat, s.xVal, s.yVal):
            if holder is None:
                continue
            for ref in (getattr(holder, "numRef", None), getattr(holder, "strRef", None)):
                if ref is not None and getattr(ref, "f", None):
                    refs.append(ref.f)
        if s.tx is not None and s.tx.strRef is not None and s.tx.strRef.f:
            refs.append(s.tx.strRef.f)
        for ref in refs:
            box = _range_of(ref, sheet_title)
            if box:
                boxes.append(box)
        value_ref = None
        for holder in (s.val, s.yVal):
            if holder is not None and holder.numRef is not None:
                value_ref = _range_of(holder.numRef.f, sheet_title)
        if value_ref and value_ref[0] == value_ref[2]:
            vertical += 1
    if not boxes:
        return None
    c1 = min(b[0] for b in boxes)
    r1 = min(b[1] for b in boxes)
    c2 = max(b[2] for b in boxes)
    r2 = max(b[3] for b in boxes)
    width = float(getattr(chart, "width", 15) or 15) * _PX_PER_CM
    height = float(getattr(chart, "height", 7.5) or 7.5) * _PX_PER_CM
    return {"id": model.new_id("c"), "type": _chart_kind(chart, parts), "title": _chart_title(chart),
            "range": fx.range_str(c1, r1, c2, r2), "series": "cols" if vertical >= max(1, len(series) / 2) else "rows",
            "trend": any(getattr(s, "trendline", None) is not None for s in series), "palette": "brand",
            "w": round(max(120.0, min(3000.0, width))), "h": round(max(100.0, min(2000.0, height)))}


def _read_cf(ws: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        entries = list(ws.conditional_formatting)
    except (AttributeError, TypeError, ValueError):
        return out
    for entry in entries:
        rng = str(entry.sqref).split()[0].replace("$", "") if entry.sqref else ""
        if not re.fullmatch(model.RANGE_PATTERN, rng):
            continue
        for rule in entry.rules:
            if rule.type == "colorScale" and rule.colorScale is not None:
                colors = [c for c in (_color_hex(x) for x in rule.colorScale.color or []) if c][:3]
                out.append({"range": rng, "type": "scale", "colors": colors or ["#f8696b", "#63be7b"]})
            elif rule.type == "dataBar" and rule.dataBar is not None:
                color = _color_hex(rule.dataBar.color)
                out.append({"range": rng, "type": "bars", "colors": [color or "#638ec6"]})
            if len(out) >= 40:
                return out
    return out


def _cells_of(ws: Any) -> list[Any]:
    store = getattr(ws, "_cells", None)
    if isinstance(store, dict):
        return [c for (r, c_), c in sorted(store.items()) if r <= model.MAX_SHEET_ROWS and c_ <= model.MAX_SHEET_COLS]
    return [c for row in ws.iter_rows(max_row=min(ws.max_row, model.MAX_SHEET_ROWS),
                                      max_col=min(ws.max_column, model.MAX_SHEET_COLS)) for c in row]


def _read_sheet(ws: Any, wsv: Any, name: str, sheets: dict[str, str] | None = None) -> dict[str, Any]:
    sheet = model.new_sheet(name)
    cells: dict[str, dict[str, Any]] = {}
    max_r = max_c = 0
    for xc in _cells_of(ws):
        row, col = xc.row, xc.column
        out: dict[str, Any] = {}
        value = xc.value
        ftext = None
        if xc.data_type == "f" or (isinstance(value, str) and value.startswith("=")):
            ftext = value if isinstance(value, str) else getattr(value, "text", None)
            if ftext and not ftext.startswith("="):
                ftext = "=" + ftext
        if ftext and len(ftext) <= 4000 and _supported_formula(ftext, sheets):
            if "!" in ftext and sheets:  # Excel titles -> the native sheet names (they may have been made unique)
                ftext = fx.map_sheet_refs(ftext, lambda n: sheets.get(n.strip().lower(), n))
            out["f"] = ftext
        else:
            cached = wsv.cell(row=row, column=col).value if (ftext and wsv is not None) else (None if ftext else value)
            v, hint = _plain(cached)
            if v is not None:
                out["v"] = v
            if hint and not out.get("fmt"):
                out["fmt"] = hint
        fmt = _fmt_name(xc)
        if fmt:
            out["fmt"] = fmt
        font = xc.font
        if font is not None:
            if font.b:
                out["b"] = True
            if font.i:
                out["i"] = True
            if font.u:
                out["u"] = True
            color = _color_hex(font.color)
            if color and color != "#000000":
                out["c"] = color
        fill = xc.fill
        if fill is not None and getattr(fill, "fill_type", None) == "solid":
            bg = _color_hex(fill.fgColor)
            if bg and str(fill.fgColor.rgb) != "00000000":
                out["bg"] = bg
        align = getattr(xc.alignment, "horizontal", None)
        if align in ("left", "center", "right"):
            out["al"] = align
        if "v" not in out and "f" not in out and "bg" not in out:
            continue
        cells[f"{get_column_letter(col)}{row}"] = out
        max_r = max(max_r, row)
        max_c = max(max_c, col)
    sheet["cells"] = cells
    sheet["rows"] = min(model.MAX_SHEET_ROWS, max(100, max_r))
    sheet["cols"] = min(model.MAX_SHEET_COLS, max(26, max_c))
    colw: dict[str, int] = {}
    for key, dim in ws.column_dimensions.items():
        width = getattr(dim, "width", None)
        if not width:
            continue
        lo = dim.min or 0
        hi = dim.max or lo
        if not lo:
            try:
                lo = hi = fx.col_to_index(key) + 1
            except ValueError:
                continue
        for idx in range(lo, min(hi, sheet["cols"]) + 1):
            colw[get_column_letter(idx)] = round(max(20.0, min(1200.0, float(width) * 7)))
    sheet["colw"] = colw
    if ws.freeze_panes:
        try:
            _c, r = fx.parse_ref(str(ws.freeze_panes))
            sheet["freeze"] = max(0, min(50, r))
        except ValueError:
            pass
    sheet["cf"] = _read_cf(ws)
    charts = []
    for chart in list(getattr(ws, "_charts", []) or [])[: model.MAX_CHARTS]:
        try:
            spec = _read_chart(chart, ws.title)
        except Exception:
            logger.debug("xlsx import: chart skipped", exc_info=True)
            spec = None
        if spec:
            charts.append(spec)
    sheet["charts"] = charts
    return sheet


def _unique_name(name: str, taken: set[str]) -> str:
    base = (name or "Sheet").strip()[:40] or "Sheet"
    out = base
    n = 2
    while out.lower() in taken:
        suffix = f" ({n})"
        out = base[: 40 - len(suffix)] + suffix
        n += 1
    taken.add(out.lower())
    return out


def import_xlsx(data: bytes, *, title: str) -> dict[str, Any]:
    """.xlsx bytes -> native workbook (first 20 sheets, 5000 rows x 104 columns each)."""
    wb = load_workbook(io.BytesIO(data), data_only=False)
    try:
        values = load_workbook(io.BytesIO(data), data_only=True)
    except Exception:  # noqa: BLE001 - a second parse of the same file; failing only loses cached values
        values = None
    sheets: list[dict[str, Any]] = []
    taken: set[str] = set()
    names = [(ws, _unique_name(ws.title, taken)) for ws in wb.worksheets[: model.MAX_SHEETS]]
    titles = {ws.title.strip().lower(): name for ws, name in names}
    for ws, name in names:
        wsv = values[ws.title] if values is not None and ws.title in values.sheetnames else None
        sheets.append(_read_sheet(ws, wsv, name, titles))
    if not sheets:
        sheets = [model.new_sheet()]
    active = 0
    try:
        active = wb.worksheets.index(wb.active)
    except (ValueError, AttributeError):
        active = 0
    book_title = (wb.properties.title or "").strip() or title or "Imported workbook"
    return {"type": "esheet", "v": 1, "title": book_title[:200], "active": active if active < len(sheets) else 0,
            "sheets": sheets}


# =========================================================================== CSV
def export_csv(book: dict[str, Any], sheet: int | None = None) -> str:
    """One sheet as CSV with computed, formatted values (what the grid shows)."""
    sheets = book.get("sheets") or []
    if not sheets:
        return ""
    idx = max(0, min(len(sheets) - 1, int(book.get("active") or 0) if sheet is None else int(sheet)))
    sh = sheets[idx]
    cells = sh.get("cells") or {}
    values = fx.evaluate_book(book)[idx]  # references to other sheets resolved
    ncols, nrows = fx.used_bounds(cells)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    for r in range(nrows):
        row = []
        for c in range(ncols):
            ref = fx.ref_str(c, r)
            value = values.get(ref)
            text = fx.display_value(value, (cells.get(ref) or {}).get("fmt"))
            if isinstance(value, str) and text[:1] in ("=", "+", "@"):
                text = "'" + text  # spreadsheet apps must not run text as a formula (CSV injection)
            row.append(text)
        writer.writerow(row)
    return out.getvalue()


def _decode(data: bytes | str) -> str:
    if isinstance(data, str):
        return data.lstrip("﻿")
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _sniff(sample: str) -> str:
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
    except csv.Error:
        first = sample.splitlines()[0] if sample else ""
        counts = {d: first.count(d) for d in (",", ";", "\t")}
        best = max(counts, key=lambda d: counts[d])
        return best if counts[best] else ","


_EURO_DECIMAL = re.compile(r"^\s*[-+]?\$?(?:\d{1,3}(?:\.\d{3})+|\d+),\d+\s*%?\s*$")


def import_csv(data: bytes | str, *, title: str) -> dict[str, Any]:
    """CSV/TSV -> native workbook with one sheet (numbers, %, currency and dates recognised)."""
    text = _decode(data)
    delimiter = _sniff(text[:8192])
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    cells: dict[str, dict[str, Any]] = {}
    max_r = max_c = 0
    for r, row in enumerate(reader):
        if r >= model.MAX_SHEET_ROWS:
            break
        for c, raw in enumerate(row[: model.MAX_SHEET_COLS]):
            if raw == "" or raw.isspace():
                continue
            if raw.startswith("'") and raw[1:2] in ("=", "+", "@", "-"):
                value, fmt = raw[1:][:32000], None  # the export's formula-injection guard
            else:
                candidate = raw
                if delimiter == ";" and _EURO_DECIMAL.match(raw):
                    candidate = raw.replace(".", "").replace(",", ".")
                value, fmt = fx.parse_input(candidate)
                if isinstance(value, str):
                    value = raw.strip()[:32000]
            if value is None or value == "":
                continue
            cell: dict[str, Any] = {"v": value}
            if fmt:
                cell["fmt"] = fmt
            cells[fx.ref_str(c, r)] = cell
            max_r = max(max_r, r + 1)
            max_c = max(max_c, c + 1)
    sheet = model.new_sheet((title or "Sheet1")[:40])
    sheet["cells"] = cells
    sheet["rows"] = min(model.MAX_SHEET_ROWS, max(100, max_r))
    sheet["cols"] = min(model.MAX_SHEET_COLS, max(26, max_c))
    header = [cells.get(fx.ref_str(c, 0), {}).get("v") for c in range(max_c)]
    below = [cells[k]["v"] for k in cells if fx.parse_ref(k)[1] > 0]
    if max_r > 1 and header and all(isinstance(h, str) for h in header if h is not None) and any(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in below):
        sheet["freeze"] = 1
        for c in range(max_c):
            if fx.ref_str(c, 0) in cells:
                cells[fx.ref_str(c, 0)]["b"] = True
    return {"type": "esheet", "v": 1, "title": (title or "Imported data")[:200], "active": 0, "sheets": [sheet]}
