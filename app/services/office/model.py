"""Native office formats (JSON), themes, slide layouts, validation and new-file factories.

Every office file is one UTF-8 JSON object stored in its workspace category folder:

* ``documents/<name>.edoc``     - ``{"type": "edoc", ...}``
* ``spreadsheets/<name>.esheet`` - ``{"type": "esheet", ...}``
* ``presentations/<name>.eslides`` - ``{"type": "eslides", ...}``

The browser editors (static/js/office/*) read and write exactly these structures; exporters/importers
(docx_io, xlsx_io, pptx_io) and the AI converters (ai.py) produce/consume them. Colours are ``#rgb``,
``#rrggbb``, ``#rrggbbaa`` or a theme token ``@accent1..4 | @title | @text | @bg`` (resolved with the theme).
Image sources are workspace media URLs ``/api/office/media/<file_id>`` (or small ``data:image/...`` URLs).

Rich text ``Run``::

    {"t": "text", "b": true, "i": true, "u": true, "s": true (strike), "c": colour, "bg": highlight colour,
     "sz": font size in px, "f": font key, "href": "https://..." | "mailto:..." | "/relative"}

Document (.edoc)::

    {"type": "edoc", "v": 1, "title": str, "theme": DOC_THEMES key,
     "page": {"size": "A4"|"Letter", "margin": px},
     "bg": {"color": colour|null, "image": src|null, "opacity": 0..1},
     "blocks": [
       {"id", "type": "heading", "level": 1-3, "runs": [Run], "align"?},
       {"id", "type": "paragraph", "runs": [Run], "align"?, "indent"?: 0-8},
       {"id", "type": "list", "ordered": bool, "items": [{"runs": [Run], "level": 0-4}]},
       {"id", "type": "quote", "runs": [Run]},
       {"id", "type": "table", "header": bool, "rows": [[{"runs": [Run], "bg"?, "align"?}]], "widths"?: [fractions]},
       {"id", "type": "image", "src", "w", "h", "rot", "crop": {"l","t","r","b"}, "align", "caption", "alt"},
       {"id", "type": "drawing", "h": px, "elements": [Element]},     # free-form shapes inside the page width
       {"id", "type": "pagebreak"}, {"id", "type": "divider"}]}

Canvas ``Element`` (slides, document drawings and floating objects of sheets; px on a 1280x720 slide)::

    common: {"id", "type": "text"|"shape"|"image"|"chart"|"table", "x", "y", "w", "h", "rot": deg, "op": 0..1,
             "role"?: "title"|"subtitle"|"body"|..., "ph"?: placeholder text, "lock"?: bool}
    text:   {"paras": [Para], "style": TextStyle}
    shape:  {"shape": SHAPES, "fill", "stroke", "sw", "dash": "solid"|"dash"|"dot", "radius", "flipH", "flipV",
             "paras"?: [Para], "style"?: TextStyle}      # line/arrow run horizontally through the box centre
    image:  {"src", "crop": {"l","t","r","b"} (fractions cut from each side), "radius", "flipH", "flipV"}
    chart:  {"chart": {"kind": CHART_KINDS, "title", "labels": [...], "series": [{"name", "data": [...]}],
                       "palette", "stacked", "legend", "trend"}}
    table:  {"rows": [[{"runs": [Run], "bg"?, "align"?}]], "header": bool (first row styled), "banded": bool,
             "widths"?: [fractions], "fill"?: header colour, "stroke"?: grid colour, "style": TextStyle (fs, font,
             color)}
    Para = {"runs": [Run], "align"?, "bullet"?: true|"num", "level"?: 0-4}
    TextStyle = {"fs", "color", "font", "align", "valign": "top"|"middle"|"bottom", "lh", "bold", "italic",
                 "fill", "pad", "shadow"}

Presentation (.eslides)::

    {"type": "eslides", "v": 1, "title", "theme": SLIDE_THEMES key, "w": 1280, "h": 720,
     "slides": [{"id", "layout": LAYOUTS key, "bg": {"color"?, "gradient"?: [c1, c2, angle], "image"?, "dim"?},
                 "transition": TRANSITIONS, "notes": str, "hidden"?: bool, "elements": [Element]}]}

Spreadsheet (.esheet)::

    {"type": "esheet", "v": 1, "title", "active": index,
     "sheets": [{"id", "name", "rows", "cols",
                 "cells": {"A1": {"v": number|str|bool|null, "f": "=FORMULA", "fmt": NUMBER_FORMATS,
                                  "b", "i", "u", "c", "bg", "al": "left"|"center"|"right"}},
                 "colw": {"A": px}, "freeze": frozen top rows,
                 "filter": null | {"col": "B", "op": FILTER_OPS, "q": str},
                 "charts": [{"id", "type": CHART_KINDS, "title", "range": "A1:D7", "series": "cols"|"rows",
                             "trend": bool, "palette": PALETTES, "w", "h"}],
                 "cf": [{"range": "B2:D9", "type": "scale"|"bars", "colors": [c1, c2, (c3)]}],
                 "elements"?: [Element]}]}   # floating shapes / pictures / text boxes, px from the top-left of A1
                                              # (rows 26 px, columns "colw" or 104 px - see formula.SHEET_ROW_PX)

    Formulas may refer to other sheets of the workbook: ``=Sales!B2``, ``=SUM('Q1 data'!B2:B9)``.
"""

from __future__ import annotations

import copy
import json
import re
import secrets
from typing import Any

import jsonschema

# --------------------------------------------------------------------------- kinds & limits
KINDS: dict[str, dict[str, str]] = {
    "doc": {"ext": "edoc", "folder": "documents", "label": "Document", "mime": "application/vnd.elvin.edoc+json",
            "icon": "doc"},
    "sheet": {"ext": "esheet", "folder": "spreadsheets", "label": "Spreadsheet",
              "mime": "application/vnd.elvin.esheet+json", "icon": "sheet"},
    "slides": {"ext": "eslides", "folder": "presentations", "label": "Presentation",
               "mime": "application/vnd.elvin.eslides+json", "icon": "slides"},
}
EXT_TO_KIND = {v["ext"]: k for k, v in KINDS.items()}
TYPE_TO_KIND = {"edoc": "doc", "esheet": "sheet", "eslides": "slides"}
KIND_TO_TYPE = {v: k for k, v in TYPE_TO_KIND.items()}

#: Office limits (module constants, see the final report).
MAX_CONTENT_BYTES = 8 * 1024 * 1024
MAX_BLOCKS = 5000
MAX_SLIDES = 300
MAX_ELEMENTS = 200
MAX_SHEETS = 20
MAX_SHEET_ROWS = 5000
MAX_SHEET_COLS = 104
MAX_CHARTS = 20
MAX_TABLE_ROWS = 200
MAX_TABLE_COLS = 20
MAX_DATA_URL = 1_500_000

SLIDE_W, SLIDE_H = 1280, 720
PAGE_SIZES = {"A4": (794, 1123), "Letter": (816, 1056)}

SHAPES = ["rect", "roundRect", "ellipse", "triangle", "diamond", "pentagon", "hexagon", "star", "blockArrow",
          "chevron", "line", "arrow"]
CHART_KINDS = ["bar", "hbar", "stacked", "line", "area", "pie", "doughnut", "radar", "polar", "scatter", "combo"]
PALETTES: dict[str, list[str]] = {
    "brand": ["#7c5cff", "#22d3ee", "#f472b6", "#f59e0b", "#22c55e", "#3b82f6", "#ef4444", "#a3e635"],
    "ocean": ["#0ea5e9", "#06b6d4", "#14b8a6", "#3b82f6", "#6366f1", "#0284c7", "#2dd4bf", "#818cf8"],
    "sunset": ["#f97316", "#ef4444", "#ec4899", "#f59e0b", "#e11d48", "#fb923c", "#facc15", "#c026d3"],
    "forest": ["#16a34a", "#65a30d", "#0d9488", "#84cc16", "#15803d", "#4d7c0f", "#22c55e", "#a16207"],
    "mono": ["#111827", "#374151", "#6b7280", "#9ca3af", "#d1d5db", "#4b5563", "#1f2937", "#e5e7eb"],
    "neon": ["#39ff14", "#ff2bd6", "#00f0ff", "#fff01f", "#ff6b00", "#bc13fe", "#00ff9f", "#ff073a"],
    "pastel": ["#a5b4fc", "#fbcfe8", "#bbf7d0", "#fde68a", "#bae6fd", "#ddd6fe", "#fecaca", "#c7d2fe"],
}
NUMBER_FORMATS = ["general", "number", "integer", "currency", "percent", "date", "text"]
FILTER_OPS = ["contains", "eq", "ne", "gt", "lt", "gte", "lte", "empty", "nonempty"]
TRANSITIONS = ["none", "fade", "slide", "zoom", "flip", "push"]
ALIGNS = ["left", "center", "right", "justify"]
FONT_KEYS = ["heading", "body", "sans", "serif", "mono", "display", "hand"]
#: CSS stacks (browser) and the font name used in Word/PowerPoint exports.
FONTS: dict[str, dict[str, str]] = {
    "sans": {"css": '"Segoe UI Variable Text","Segoe UI",system-ui,Arial,sans-serif', "office": "Segoe UI"},
    "serif": {"css": 'Georgia,Cambria,"Times New Roman",serif', "office": "Georgia"},
    "mono": {"css": '"Cascadia Code",Consolas,"Courier New",monospace', "office": "Consolas"},
    "display": {"css": '"Segoe UI Black","Arial Black",Impact,sans-serif', "office": "Arial Black"},
    "hand": {"css": '"Segoe Print","Comic Sans MS",cursive', "office": "Segoe Print"},
    "semibold": {"css": '"Segoe UI Variable Display","Segoe UI Semibold","Segoe UI",system-ui,sans-serif',
                 "office": "Segoe UI Semibold"},
}

# --------------------------------------------------------------------------- themes
SLIDE_THEMES: dict[str, dict[str, Any]] = {
    "aurora": {"label": "Aurora", "dark": True, "bg": {"gradient": ["#1e1b4b", "#5b21b6", 135]},
               "title": "#ffffff", "text": "#e4defc", "accent": ["#a78bfa", "#22d3ee", "#f472b6", "#facc15"],
               "heading": "semibold", "body": "sans", "palette": "brand"},
    "minimal": {"label": "Minimal", "dark": False, "bg": {"color": "#ffffff"}, "title": "#111827",
                "text": "#374151", "accent": ["#2563eb", "#0ea5e9", "#f59e0b", "#10b981"],
                "heading": "semibold", "body": "sans", "palette": "ocean"},
    "midnight": {"label": "Midnight", "dark": True, "bg": {"color": "#0b1020"}, "title": "#f8fafc",
                 "text": "#cbd5e1", "accent": ["#38bdf8", "#818cf8", "#f472b6", "#34d399"],
                 "heading": "semibold", "body": "sans", "palette": "ocean"},
    "sunset": {"label": "Sunset", "dark": True, "bg": {"gradient": ["#f97316", "#be185d", 135]},
               "title": "#ffffff", "text": "#fff1e6", "accent": ["#fde68a", "#fecdd3", "#ffffff", "#fb923c"],
               "heading": "display", "body": "sans", "palette": "sunset"},
    "forest": {"label": "Forest", "dark": True, "bg": {"gradient": ["#052e16", "#166534", 160]},
               "title": "#ecfccb", "text": "#d9f99d", "accent": ["#a3e635", "#facc15", "#5eead4", "#fda4af"],
               "heading": "serif", "body": "sans", "palette": "forest"},
    "ocean": {"label": "Ocean", "dark": True, "bg": {"gradient": ["#0c4a6e", "#0891b2", 135]},
              "title": "#f0f9ff", "text": "#e0f2fe", "accent": ["#67e8f9", "#fde047", "#a5b4fc", "#f9a8d4"],
              "heading": "semibold", "body": "sans", "palette": "ocean"},
    "paper": {"label": "Paper", "dark": False, "bg": {"color": "#faf7f0"}, "title": "#3f3a33", "text": "#57534e",
              "accent": ["#b45309", "#0f766e", "#9f1239", "#4338ca"], "heading": "serif", "body": "serif",
              "palette": "sunset"},
    "neon": {"label": "Neon", "dark": True, "bg": {"color": "#050505"}, "title": "#39ff14", "text": "#e5e5e5",
             "accent": ["#ff2bd6", "#00f0ff", "#fff01f", "#39ff14"], "heading": "display", "body": "mono",
             "palette": "neon"},
    "corporate": {"label": "Corporate", "dark": False, "bg": {"gradient": ["#f8fafc", "#e2e8f0", 180]},
                  "title": "#0f172a", "text": "#334155", "accent": ["#1d4ed8", "#0891b2", "#ea580c", "#16a34a"],
                  "heading": "semibold", "body": "sans", "palette": "brand"},
    # NEURONYX's design themes (Arch dark, Rose, Mono) - Paper, Midnight, Forest, Sunset and Ocean exist above
    "arch-dark": {"label": "Arch dark", "dark": True, "bg": {"color": "#0a0e13"}, "title": "#e6ecf2",
                  "text": "#d4dbe4", "accent": ["#1793d1", "#3fb2ef", "#8b98a8", "#f59e0b"], "heading": "semibold",
                  "body": "sans", "palette": "ocean"},
    "rose": {"label": "Rose", "dark": False, "bg": {"color": "#fff1f2"}, "title": "#9f1239", "text": "#4c1d2a",
             "accent": ["#e11d48", "#be123c", "#f472b6", "#f59e0b"], "heading": "serif", "body": "sans",
             "palette": "sunset"},
    "mono": {"label": "Mono", "dark": False, "bg": {"color": "#f4f4f5"}, "title": "#18181b", "text": "#27272a",
             "accent": ["#52525b", "#27272a", "#a1a1aa", "#71717a"], "heading": "semibold", "body": "sans",
             "palette": "mono"},
}
DEFAULT_SLIDE_THEME = "aurora"

DOC_THEMES: dict[str, dict[str, Any]] = {
    "modern": {"label": "Modern", "heading": "semibold", "body": "sans", "title": "#4c1d95", "text": "#1f2937",
               "accent": ["#7c3aed", "#0891b2", "#db2777", "#d97706"], "paper": "#ffffff"},
    "classic": {"label": "Classic", "heading": "serif", "body": "serif", "title": "#111827", "text": "#111827",
                "accent": ["#1e3a8a", "#7f1d1d", "#365314", "#78350f"], "paper": "#ffffff"},
    "elegant": {"label": "Elegant", "heading": "serif", "body": "sans", "title": "#7c2d12", "text": "#292524",
                "accent": ["#b45309", "#9f1239", "#0f766e", "#4338ca"], "paper": "#fffdf7"},
    "vivid": {"label": "Vivid", "heading": "display", "body": "sans", "title": "#db2777", "text": "#111827",
              "accent": ["#db2777", "#7c3aed", "#0891b2", "#f59e0b"], "paper": "#ffffff"},
    "ocean": {"label": "Ocean", "heading": "semibold", "body": "sans", "title": "#075985", "text": "#0f172a",
              "accent": ["#0284c7", "#0d9488", "#6366f1", "#f59e0b"], "paper": "#ffffff"},
    "mono": {"label": "Mono (typewriter)", "heading": "mono", "body": "mono", "title": "#111111", "text": "#222222",
             "accent": ["#111111", "#555555", "#888888", "#bbbbbb"], "paper": "#fbfbf8"},
    # NEURONYX's design themes (Arch dark, Paper, Midnight, Forest, Sunset, Rose); dark ones get a dark page
    "arch-dark": {"label": "Arch dark", "dark": True, "heading": "semibold", "body": "sans", "title": "#3fb2ef",
                  "text": "#d4dbe4", "accent": ["#1793d1", "#3fb2ef", "#8b98a8", "#f59e0b"], "paper": "#0a0e13"},
    "paper": {"label": "Paper", "heading": "serif", "body": "serif", "title": "#3f3a33", "text": "#44403c",
              "accent": ["#b45309", "#0f766e", "#9f1239", "#4338ca"], "paper": "#faf7f0"},
    "midnight": {"label": "Midnight", "dark": True, "heading": "semibold", "body": "sans", "title": "#a5b4fc",
                 "text": "#cbd5e1", "accent": ["#818cf8", "#38bdf8", "#f472b6", "#34d399"], "paper": "#0b1026"},
    "forest": {"label": "Forest", "dark": True, "heading": "serif", "body": "sans", "title": "#a3e635",
               "text": "#d2e5d8", "accent": ["#3fb950", "#a3e635", "#5eead4", "#facc15"], "paper": "#0f1f17"},
    "sunset": {"label": "Sunset", "dark": True, "heading": "display", "body": "sans", "title": "#fdba74",
               "text": "#f4dccf", "accent": ["#f97316", "#fdba74", "#f472b6", "#facc15"], "paper": "#2b1320"},
    "rose": {"label": "Rose", "heading": "serif", "body": "sans", "title": "#be123c", "text": "#4c1d2a",
             "accent": ["#e11d48", "#be123c", "#db2777", "#f59e0b"], "paper": "#fff1f2"},
}
DEFAULT_DOC_THEME = "modern"

# --------------------------------------------------------------------------- slide layouts
_T = "text"
LAYOUTS: dict[str, dict[str, Any]] = {
    "title": {"label": "Title", "elements": [
        {"role": "title", "type": _T, "x": 110, "y": 210, "w": 1060, "h": 170, "ph": "Presentation title",
         "style": {"fs": 66, "font": "heading", "bold": True, "align": "center", "valign": "bottom"}},
        {"role": "subtitle", "type": _T, "x": 190, "y": 400, "w": 900, "h": 100, "ph": "Subtitle",
         "style": {"fs": 28, "font": "body", "align": "center", "valign": "top"}}]},
    "title-content": {"label": "Title + bullets", "elements": [
        {"role": "title", "type": _T, "x": 80, "y": 44, "w": 1120, "h": 110, "ph": "Slide title",
         "style": {"fs": 46, "font": "heading", "bold": True, "align": "left", "valign": "middle"}},
        {"role": "body", "type": _T, "x": 80, "y": 170, "w": 1120, "h": 500, "ph": "Add your points",
         "bullets": True, "style": {"fs": 28, "font": "body", "align": "left", "valign": "top", "lh": 1.35}}]},
    "two-column": {"label": "Two columns", "elements": [
        {"role": "title", "type": _T, "x": 80, "y": 44, "w": 1120, "h": 110, "ph": "Slide title",
         "style": {"fs": 46, "font": "heading", "bold": True, "align": "left", "valign": "middle"}},
        {"role": "left", "type": _T, "x": 80, "y": 170, "w": 545, "h": 500, "ph": "Left column",
         "bullets": True, "style": {"fs": 26, "font": "body", "valign": "top", "lh": 1.35}},
        {"role": "right", "type": _T, "x": 655, "y": 170, "w": 545, "h": 500, "ph": "Right column",
         "bullets": True, "style": {"fs": 26, "font": "body", "valign": "top", "lh": 1.35}}]},
    "section": {"label": "Section", "elements": [
        {"role": "accent", "type": "shape", "shape": "rect", "x": 100, "y": 240, "w": 120, "h": 10,
         "fill": "@accent1", "stroke": None, "sw": 0},
        {"role": "title", "type": _T, "x": 100, "y": 270, "w": 1080, "h": 150, "ph": "Section title",
         "style": {"fs": 60, "font": "heading", "bold": True, "align": "left", "valign": "top"}},
        {"role": "subtitle", "type": _T, "x": 100, "y": 430, "w": 1080, "h": 90, "ph": "What this part covers",
         "style": {"fs": 26, "font": "body", "align": "left", "valign": "top"}}]},
    "image-left": {"label": "Image left", "elements": [
        {"role": "image", "type": "shape", "shape": "rect", "x": 0, "y": 0, "w": 600, "h": 720,
         "fill": "@accent1", "stroke": None, "sw": 0, "op": 0.35},
        {"role": "title", "type": _T, "x": 650, "y": 70, "w": 570, "h": 130, "ph": "Slide title",
         "style": {"fs": 42, "font": "heading", "bold": True, "valign": "bottom"}},
        {"role": "body", "type": _T, "x": 650, "y": 220, "w": 570, "h": 440, "ph": "Add your points",
         "bullets": True, "style": {"fs": 26, "font": "body", "valign": "top", "lh": 1.35}}]},
    "image-right": {"label": "Image right", "elements": [
        {"role": "image", "type": "shape", "shape": "rect", "x": 680, "y": 0, "w": 600, "h": 720,
         "fill": "@accent2", "stroke": None, "sw": 0, "op": 0.35},
        {"role": "title", "type": _T, "x": 60, "y": 70, "w": 570, "h": 130, "ph": "Slide title",
         "style": {"fs": 42, "font": "heading", "bold": True, "valign": "bottom"}},
        {"role": "body", "type": _T, "x": 60, "y": 220, "w": 570, "h": 440, "ph": "Add your points",
         "bullets": True, "style": {"fs": 26, "font": "body", "valign": "top", "lh": 1.35}}]},
    "quote": {"label": "Quote", "elements": [
        {"role": "mark", "type": _T, "x": 100, "y": 70, "w": 200, "h": 160, "paras_text": ["“"],
         "style": {"fs": 180, "font": "serif", "color": "@accent1", "valign": "top"}},
        {"role": "quote", "type": _T, "x": 140, "y": 190, "w": 1000, "h": 300, "ph": "A memorable quote",
         "style": {"fs": 44, "font": "serif", "italic": True, "align": "center", "valign": "middle", "lh": 1.3}},
        {"role": "author", "type": _T, "x": 140, "y": 510, "w": 1000, "h": 70, "ph": "- Author",
         "style": {"fs": 24, "font": "body", "align": "center", "valign": "top", "color": "@accent1"}}]},
    "big-number": {"label": "Big number", "elements": [
        {"role": "stat", "type": _T, "x": 100, "y": 150, "w": 1080, "h": 280, "ph": "87%",
         "style": {"fs": 160, "font": "heading", "bold": True, "align": "center", "valign": "bottom",
                   "color": "@accent1"}},
        {"role": "caption", "type": _T, "x": 160, "y": 450, "w": 960, "h": 120, "ph": "What the number means",
         "style": {"fs": 30, "font": "body", "align": "center", "valign": "top"}}]},
    "chart": {"label": "Chart", "elements": [
        {"role": "title", "type": _T, "x": 80, "y": 36, "w": 1120, "h": 100, "ph": "Slide title",
         "style": {"fs": 42, "font": "heading", "bold": True, "valign": "middle"}},
        {"role": "chart", "type": "chart", "x": 110, "y": 150, "w": 1060, "h": 520,
         "chart": {"kind": "bar", "title": "", "labels": ["A", "B", "C", "D"],
                   "series": [{"name": "Series 1", "data": [4, 7, 5, 9]}], "legend": True}}]},
    "title-only": {"label": "Title only", "elements": [
        {"role": "title", "type": _T, "x": 80, "y": 44, "w": 1120, "h": 110, "ph": "Slide title",
         "style": {"fs": 46, "font": "heading", "bold": True, "valign": "middle"}}]},
    "blank": {"label": "Blank", "elements": []},
}
DEFAULT_LAYOUT = "title-content"


class OfficeFormatError(ValueError):
    """Content does not match the native format (message names the offending path)."""


# --------------------------------------------------------------------------- small helpers
def new_id(prefix: str = "") -> str:
    return f"{prefix}{secrets.token_hex(4)}"


def runs(text: str, **fmt: Any) -> list[dict[str, Any]]:
    """``[{"t": text, **fmt}]`` (empty text -> empty run list)."""
    if not text:
        return []
    run: dict[str, Any] = {"t": text}
    run.update({k: v for k, v in fmt.items() if v not in (None, False, "")})
    return [run]


def runs_text(items: list[dict[str, Any]] | None) -> str:
    return "".join(str(r.get("t", "")) for r in (items or []))


def para(text: str, *, bullet: bool | str = False, level: int = 0, align: str | None = None,
         **fmt: Any) -> dict[str, Any]:
    p: dict[str, Any] = {"runs": runs(text, **fmt)}
    if bullet:
        p["bullet"] = bullet
    if level:
        p["level"] = max(0, min(4, int(level)))
    if align:
        p["align"] = align
    return p


def paras_text(paras: list[dict[str, Any]] | None, sep: str = "\n") -> str:
    return sep.join(runs_text(p.get("runs")) for p in (paras or []))


def resolve_color(value: str | None, theme: dict[str, Any], default: str | None = None) -> str | None:
    """Theme token -> concrete ``#rrggbb`` (or the value itself)."""
    if not value:
        return default
    if value.startswith("@"):
        key = value[1:]
        if key.startswith("accent"):
            idx = int(key[6:] or 1) - 1
            accents = theme.get("accent") or ["#7c5cff"]
            return accents[idx % len(accents)]
        if key == "bg":
            bg = theme.get("bg") or {}
            return bg.get("color") or (bg.get("gradient") or [theme.get("paper", "#ffffff")])[0]
        return theme.get(key) or default
    return value


def hex6(value: str | None) -> str | None:
    """``#rgb`` / ``#rrggbbaa`` -> ``rrggbb`` (no ``#``) for Office libraries; None stays None."""
    if not value or not value.startswith("#"):
        return None
    h = value[1:]
    if len(h) in (3, 4):
        h = "".join(c * 2 for c in h[:3])
    return h[:6].upper() if len(h) >= 6 else None


def slide_theme(name: str | None) -> dict[str, Any]:
    return SLIDE_THEMES.get(name or "", SLIDE_THEMES[DEFAULT_SLIDE_THEME])


def doc_theme(name: str | None) -> dict[str, Any]:
    return DOC_THEMES.get(name or "", DOC_THEMES[DEFAULT_DOC_THEME])


def font_office(key: str | None, theme: dict[str, Any]) -> str:
    if key in ("heading", "body"):
        key = theme.get(key) or "sans"
    return FONTS.get(key or "sans", FONTS["sans"])["office"]


# --------------------------------------------------------------------------- factories
def element_from_template(tpl: dict[str, Any], *, text: str | list[str] | None = None) -> dict[str, Any]:
    """A concrete element from a layout template; ``text`` fills it (list = one paragraph per item)."""
    el = {k: copy.deepcopy(v) for k, v in tpl.items() if k not in ("bullets", "paras_text")}
    el["id"] = new_id("e")
    el.setdefault("rot", 0)
    if el["type"] in ("text",):
        bullet = bool(tpl.get("bullets"))
        lines: list[str]
        if text is None:
            lines = list(tpl.get("paras_text") or [])
        elif isinstance(text, str):
            lines = [text] if text else []
        else:
            lines = [t for t in text if t is not None]
        el["paras"] = [para(str(line), bullet=bullet and len(lines) > 0) for line in lines]
        el.setdefault("style", {})
    return el


def new_slide(layout: str = DEFAULT_LAYOUT, **content: Any) -> dict[str, Any]:
    """A slide built from a layout; ``content`` maps roles (title, subtitle, body, left, right, ...) to text."""
    spec = LAYOUTS.get(layout) or LAYOUTS[DEFAULT_LAYOUT]
    elements = []
    for tpl in spec["elements"]:
        role = tpl.get("role")
        value = content.get(role) if role else None
        elements.append(element_from_template(tpl, text=value))
    return {"id": new_id("s"), "layout": layout if layout in LAYOUTS else DEFAULT_LAYOUT, "bg": {},
            "transition": "fade", "notes": "", "elements": elements}


def new_sheet(name: str = "Sheet1", rows: int = 100, cols: int = 26) -> dict[str, Any]:
    return {"id": new_id("sh"), "name": name[:40] or "Sheet1", "rows": rows, "cols": cols, "cells": {}, "colw": {},
            "freeze": 0, "filter": None, "charts": [], "cf": []}


def new_content(kind: str, title: str, theme: str | None = None) -> dict[str, Any]:
    title = (title or "Untitled").strip()[:200] or "Untitled"
    if kind == "doc":
        return {"type": "edoc", "v": 1, "title": title, "theme": theme if theme in DOC_THEMES else DEFAULT_DOC_THEME,
                "page": {"size": "A4", "margin": 72}, "bg": {"color": None, "image": None, "opacity": 0.18},
                "blocks": [{"id": new_id("b"), "type": "heading", "level": 1, "runs": runs(title)},
                           {"id": new_id("b"), "type": "paragraph", "runs": []}]}
    if kind == "sheet":
        return {"type": "esheet", "v": 1, "title": title, "active": 0, "sheets": [new_sheet()]}
    if kind == "slides":
        th = theme if theme in SLIDE_THEMES else DEFAULT_SLIDE_THEME
        return {"type": "eslides", "v": 1, "title": title, "theme": th, "w": SLIDE_W, "h": SLIDE_H,
                "slides": [new_slide("title", title=title)]}
    raise OfficeFormatError(f"unknown kind {kind!r}")


# --------------------------------------------------------------------------- JSON schemas
COLOR_PATTERN = r"^(#([0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})|@(accent[1-4]|title|text|bg))$"
SRC_PATTERN = r"^(/api/office/media/[0-9]{1,12}|data:image/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+)$"
HREF_PATTERN = r"^(https?://|mailto:|/(?!/))[^\s\"'<>\\]*$"
CELL_REF_PATTERN = r"^[A-Z]{1,3}[1-9][0-9]{0,5}$"
RANGE_PATTERN = r"^\$?[A-Z]{1,3}\$?[1-9][0-9]{0,5}(:\$?[A-Z]{1,3}\$?[1-9][0-9]{0,5})?$"

_NUM = {"type": "number"}
_BOOL = {"type": "boolean"}
_ID = {"type": "string", "minLength": 1, "maxLength": 40, "pattern": r"^[A-Za-z0-9_-]+$"}
_COLOR = {"type": ["string", "null"], "maxLength": 12, "pattern": COLOR_PATTERN}
_SRC = {"type": ["string", "null"], "maxLength": MAX_DATA_URL, "pattern": SRC_PATTERN}
_ALIGN = {"enum": ALIGNS}
_RUN = {"type": "object", "required": ["t"], "properties": {
    "t": {"type": "string", "maxLength": 20000}, "b": _BOOL, "i": _BOOL, "u": _BOOL, "s": _BOOL,
    "c": _COLOR, "bg": _COLOR, "sz": {"type": "number", "minimum": 4, "maximum": 400},
    "f": {"enum": FONT_KEYS}, "href": {"type": "string", "maxLength": 2000, "pattern": HREF_PATTERN}}}
_RUNS = {"type": "array", "maxItems": 2000, "items": _RUN}
_PARA = {"type": "object", "required": ["runs"], "properties": {
    "runs": _RUNS, "align": _ALIGN, "bullet": {"enum": [True, False, "num"]},
    "level": {"type": "integer", "minimum": 0, "maximum": 4}}}
_STYLE = {"type": "object", "properties": {
    "fs": {"type": "number", "minimum": 4, "maximum": 400}, "color": _COLOR, "font": {"enum": FONT_KEYS},
    "align": _ALIGN, "valign": {"enum": ["top", "middle", "bottom"]},
    "lh": {"type": "number", "minimum": 0.6, "maximum": 4}, "bold": _BOOL, "italic": _BOOL, "fill": _COLOR,
    "pad": {"type": "number", "minimum": 0, "maximum": 200}, "shadow": _BOOL}}
_CROP = {"type": "object", "properties": {k: {"type": "number", "minimum": 0, "maximum": 0.95} for k in "ltrb"}}
_CHART_DATA = {"type": "object", "required": ["kind", "labels", "series"], "properties": {
    "kind": {"enum": CHART_KINDS}, "title": {"type": "string", "maxLength": 300},
    "labels": {"type": "array", "maxItems": 1000, "items": {"type": ["string", "number", "null"]}},
    "series": {"type": "array", "maxItems": 16, "items": {"type": "object", "required": ["data"], "properties": {
        "name": {"type": "string", "maxLength": 200},
        "data": {"type": "array", "maxItems": 1000, "items": {"type": ["number", "null"]}}}}},
    "palette": {"enum": [*PALETTES, "theme"]}, "stacked": _BOOL, "legend": _BOOL, "trend": _BOOL}}
_COORD = {"type": "number", "minimum": -20000, "maximum": 20000}
_SIZE = {"type": "number", "minimum": 0, "maximum": 20000}
_TABLE_ROWS = {"type": "array", "minItems": 1, "maxItems": MAX_TABLE_ROWS, "items": {
    "type": "array", "minItems": 1, "maxItems": MAX_TABLE_COLS, "items": {
        "type": "object", "required": ["runs"], "properties": {"runs": _RUNS, "bg": _COLOR, "align": _ALIGN}}}}
_WIDTHS = {"type": "array", "maxItems": MAX_TABLE_COLS, "items": {"type": "number", "minimum": 0, "maximum": 1}}
_ELEMENT = {"type": "object", "required": ["id", "type", "x", "y", "w", "h"], "properties": {
    "id": _ID, "type": {"enum": ["text", "shape", "image", "chart", "table"]}, "x": _COORD, "y": _COORD, "w": _SIZE,
    "h": _SIZE, "rot": {"type": "number", "minimum": -3600, "maximum": 3600},
    "op": {"type": "number", "minimum": 0, "maximum": 1}, "role": {"type": "string", "maxLength": 24},
    "ph": {"type": "string", "maxLength": 120}, "lock": _BOOL,
    "paras": {"type": "array", "maxItems": 500, "items": _PARA}, "style": _STYLE,
    "shape": {"enum": SHAPES}, "fill": _COLOR, "stroke": _COLOR,
    "sw": {"type": "number", "minimum": 0, "maximum": 80}, "dash": {"enum": ["solid", "dash", "dot"]},
    "radius": {"type": "number", "minimum": 0, "maximum": 2000}, "flipH": _BOOL, "flipV": _BOOL,
    "src": _SRC, "crop": _CROP, "chart": _CHART_DATA,
    "rows": _TABLE_ROWS, "header": _BOOL, "banded": _BOOL, "widths": _WIDTHS},
    "allOf": [
        {"if": {"properties": {"type": {"const": "shape"}}}, "then": {"required": ["shape"]}},
        {"if": {"properties": {"type": {"const": "image"}}}, "then": {"required": ["src"]}},
        {"if": {"properties": {"type": {"const": "chart"}}}, "then": {"required": ["chart"]}},
        {"if": {"properties": {"type": {"const": "table"}}}, "then": {"required": ["rows"]}},
        {"if": {"properties": {"type": {"const": "text"}}}, "then": {"required": ["paras"]}}]}
_ELEMENTS = {"type": "array", "maxItems": MAX_ELEMENTS, "items": _ELEMENT}


def _block_rule(kind: str, required: list[str]) -> dict[str, Any]:
    return {"if": {"properties": {"type": {"const": kind}}, "required": ["type"]}, "then": {"required": required}}


_BLOCK = {"type": "object", "required": ["id", "type"], "properties": {
    "id": _ID, "type": {"enum": ["heading", "paragraph", "list", "quote", "table", "image", "drawing", "pagebreak",
                                 "divider"]},
    "level": {"type": "integer", "minimum": 1, "maximum": 3}, "runs": _RUNS, "align": _ALIGN,
    "indent": {"type": "integer", "minimum": 0, "maximum": 8}, "ordered": _BOOL,
    "items": {"type": "array", "maxItems": 2000, "items": {"type": "object", "required": ["runs"], "properties": {
        "runs": _RUNS, "level": {"type": "integer", "minimum": 0, "maximum": 4}}}},
    "header": _BOOL,
    "rows": {"type": "array", "minItems": 1, "maxItems": MAX_TABLE_ROWS, "items": {
        "type": "array", "minItems": 1, "maxItems": MAX_TABLE_COLS, "items": {
            "type": "object", "required": ["runs"], "properties": {"runs": _RUNS, "bg": _COLOR, "align": _ALIGN}}}},
    "widths": {"type": "array", "maxItems": MAX_TABLE_COLS, "items": {"type": "number", "minimum": 0, "maximum": 1}},
    "src": _SRC, "w": {"type": "number", "minimum": 8, "maximum": 4000},
    "h": {"type": "number", "minimum": 8, "maximum": 6000},
    "rot": {"type": "number", "minimum": -3600, "maximum": 3600},
    "crop": _CROP, "caption": {"type": "string", "maxLength": 1000}, "alt": {"type": "string", "maxLength": 1000},
    "elements": _ELEMENTS},
    "allOf": [_block_rule("heading", ["level", "runs"]), _block_rule("paragraph", ["runs"]),
              _block_rule("list", ["items"]), _block_rule("quote", ["runs"]), _block_rule("table", ["rows"]),
              _block_rule("image", ["src", "w", "h"]), _block_rule("drawing", ["h", "elements"])]}

EDOC_SCHEMA: dict[str, Any] = {
    "type": "object", "required": ["type", "title", "blocks"], "properties": {
        "type": {"const": "edoc"}, "v": {"type": "integer"}, "title": {"type": "string", "maxLength": 200},
        "theme": {"enum": list(DOC_THEMES)},
        "page": {"type": "object", "properties": {"size": {"enum": list(PAGE_SIZES)},
                                                  "margin": {"type": "number", "minimum": 16, "maximum": 160}}},
        "bg": {"type": "object", "properties": {"color": _COLOR, "image": _SRC,
                                                "opacity": {"type": "number", "minimum": 0, "maximum": 1}}},
        "blocks": {"type": "array", "maxItems": MAX_BLOCKS, "items": _BLOCK}}}

_CELL = {"type": "object", "properties": {
    "v": {"type": ["number", "string", "boolean", "null"], "maxLength": 32000},
    "f": {"type": "string", "maxLength": 4000, "pattern": "^="}, "fmt": {"enum": NUMBER_FORMATS},
    "b": _BOOL, "i": _BOOL, "u": _BOOL, "c": _COLOR, "bg": _COLOR, "al": {"enum": ["left", "center", "right"]}}}
_SHEET_CHART = {"type": "object", "required": ["id", "type", "range"], "properties": {
    "id": _ID, "type": {"enum": CHART_KINDS}, "title": {"type": "string", "maxLength": 300},
    "range": {"type": "string", "pattern": RANGE_PATTERN}, "series": {"enum": ["cols", "rows"]}, "trend": _BOOL,
    "palette": {"enum": list(PALETTES)}, "w": {"type": "number", "minimum": 120, "maximum": 3000},
    "h": {"type": "number", "minimum": 100, "maximum": 2000}}}
_SHEET = {"type": "object", "required": ["id", "name", "rows", "cols", "cells"], "properties": {
    "id": _ID, "name": {"type": "string", "minLength": 1, "maxLength": 40},
    "rows": {"type": "integer", "minimum": 1, "maximum": MAX_SHEET_ROWS},
    "cols": {"type": "integer", "minimum": 1, "maximum": MAX_SHEET_COLS},
    "cells": {"type": "object", "patternProperties": {CELL_REF_PATTERN: _CELL}, "additionalProperties": False},
    "colw": {"type": "object", "patternProperties": {"^[A-Z]{1,3}$": {"type": "number", "minimum": 20,
                                                                          "maximum": 1200}},
             "additionalProperties": False},
    "freeze": {"type": "integer", "minimum": 0, "maximum": 50},
    "filter": {"type": ["object", "null"], "required": ["col", "op"], "properties": {
        "col": {"type": "string", "pattern": "^[A-Z]{1,3}$"}, "op": {"enum": FILTER_OPS},
        "q": {"type": "string", "maxLength": 200}}},
    "charts": {"type": "array", "maxItems": MAX_CHARTS, "items": _SHEET_CHART},
    "cf": {"type": "array", "maxItems": 40, "items": {"type": "object", "required": ["range", "type"], "properties": {
        "range": {"type": "string", "pattern": RANGE_PATTERN}, "type": {"enum": ["scale", "bars"]},
        "colors": {"type": "array", "minItems": 1, "maxItems": 3, "items": _COLOR}}}},
    "elements": {"type": "array", "maxItems": MAX_ELEMENTS, "items": _ELEMENT}}}
ESHEET_SCHEMA: dict[str, Any] = {
    "type": "object", "required": ["type", "title", "sheets"], "properties": {
        "type": {"const": "esheet"}, "v": {"type": "integer"}, "title": {"type": "string", "maxLength": 200},
        "active": {"type": "integer", "minimum": 0},
        "sheets": {"type": "array", "minItems": 1, "maxItems": MAX_SHEETS, "items": _SHEET}}}

_SLIDE = {"type": "object", "required": ["id", "elements"], "properties": {
    "id": _ID, "layout": {"enum": list(LAYOUTS)},
    "bg": {"type": "object", "properties": {
        "color": _COLOR, "image": _SRC, "dim": {"type": "number", "minimum": 0, "maximum": 0.9},
        "gradient": {"type": ["array", "null"], "minItems": 3, "maxItems": 3,
                     "prefixItems": [_COLOR, _COLOR, {"type": "number", "minimum": -360, "maximum": 360}]}}},
    "transition": {"enum": TRANSITIONS}, "notes": {"type": "string", "maxLength": 20000}, "hidden": _BOOL,
    "elements": _ELEMENTS}}
ESLIDES_SCHEMA: dict[str, Any] = {
    "type": "object", "required": ["type", "title", "slides"], "properties": {
        "type": {"const": "eslides"}, "v": {"type": "integer"}, "title": {"type": "string", "maxLength": 200},
        "theme": {"enum": list(SLIDE_THEMES)}, "w": {"type": "number", "minimum": 320, "maximum": 4000},
        "h": {"type": "number", "minimum": 180, "maximum": 4000},
        "slides": {"type": "array", "minItems": 1, "maxItems": MAX_SLIDES, "items": _SLIDE}}}

SCHEMAS = {"doc": EDOC_SCHEMA, "sheet": ESHEET_SCHEMA, "slides": ESLIDES_SCHEMA}
_VALIDATORS = {k: jsonschema.Draft202012Validator(v) for k, v in SCHEMAS.items()}
_REF_RE = re.compile(r"^([A-Z]{1,3})([1-9][0-9]{0,5})$")


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _path(err: jsonschema.ValidationError) -> str:
    return "/".join(str(p) for p in err.absolute_path) or "(root)"


def validate(kind: str, content: Any) -> dict[str, Any]:
    """Check ``content`` against the native format of ``kind``; returns it (defaults filled in).

    Raises :class:`OfficeFormatError` with a readable message on the first problem.
    """
    if kind not in SCHEMAS:
        raise OfficeFormatError(f"unknown kind {kind!r}")
    if not isinstance(content, dict):
        raise OfficeFormatError("content must be a JSON object")
    try:
        size = len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise OfficeFormatError(f"content is not JSON serialisable: {exc}") from exc
    if size > MAX_CONTENT_BYTES:
        raise OfficeFormatError(f"file too large ({size // 1024} KB > {MAX_CONTENT_BYTES // 1024} KB)")
    errors = sorted(_VALIDATORS[kind].iter_errors(content), key=lambda e: len(list(e.absolute_path)))
    if errors:
        err = errors[0]
        raise OfficeFormatError(f"invalid {KINDS[kind]['label'].lower()} at {_path(err)}: {err.message[:300]}")
    if kind == "doc":
        _check_doc(content)
    elif kind == "sheet":
        _check_sheet(content)
    else:
        _check_slides(content)
    return content


def _unique(ids: list[str], what: str) -> None:
    seen: set[str] = set()
    for i in ids:
        if i in seen:
            raise OfficeFormatError(f"duplicate {what} id {i!r}")
        seen.add(i)


def _check_elements(elements: list[dict[str, Any]], where: str) -> None:
    _unique([e["id"] for e in elements], f"element in {where}")
    for e in elements:
        if e["type"] == "table":
            width = max(len(r) for r in e["rows"])
            for r in e["rows"]:
                while len(r) < width:  # keep tables rectangular
                    r.append({"runs": []})


def _check_doc(doc: dict[str, Any]) -> None:
    doc.setdefault("v", 1)
    doc.setdefault("theme", DEFAULT_DOC_THEME)
    doc.setdefault("page", {"size": "A4", "margin": 72})
    doc.setdefault("bg", {"color": None, "image": None, "opacity": 0.18})
    _unique([b["id"] for b in doc["blocks"]], "block")
    for b in doc["blocks"]:
        if b["type"] == "table":
            width = max(len(r) for r in b["rows"])
            for r in b["rows"]:
                while len(r) < width:  # keep tables rectangular
                    r.append({"runs": []})
        elif b["type"] == "drawing":
            _check_elements(b["elements"], f"drawing {b['id']}")


def _check_sheet(book: dict[str, Any]) -> None:
    book.setdefault("v", 1)
    if not 0 <= int(book.get("active", 0)) < len(book["sheets"]):
        book["active"] = 0
    _unique([s["id"] for s in book["sheets"]], "sheet")
    names = [s["name"].strip().lower() for s in book["sheets"]]
    if len(set(names)) != len(names):
        raise OfficeFormatError("sheet names must be unique")
    for sh in book["sheets"]:
        sh.setdefault("colw", {})
        sh.setdefault("freeze", 0)
        sh.setdefault("filter", None)
        sh.setdefault("charts", [])
        sh.setdefault("cf", [])
        for ref in sh["cells"]:
            m = _REF_RE.match(ref)
            if not m:
                raise OfficeFormatError(f"bad cell reference {ref!r}")
            if _col_index(m.group(1)) >= sh["cols"] or int(m.group(2)) > sh["rows"]:
                raise OfficeFormatError(f"cell {ref} is outside sheet {sh['name']!r} ({sh['rows']}x{sh['cols']})")
        _unique([c["id"] for c in sh["charts"]], f"chart in {sh['name']}")
        if sh.get("elements"):
            _check_elements(sh["elements"], f"sheet {sh['name']!r}")


def _check_slides(deck: dict[str, Any]) -> None:
    deck.setdefault("v", 1)
    deck.setdefault("theme", DEFAULT_SLIDE_THEME)
    deck.setdefault("w", SLIDE_W)
    deck.setdefault("h", SLIDE_H)
    _unique([s["id"] for s in deck["slides"]], "slide")
    for i, s in enumerate(deck["slides"], 1):
        s.setdefault("bg", {})
        s.setdefault("notes", "")
        s.setdefault("transition", "fade")
        _check_elements(s["elements"], f"slide {i}")


def detect_kind(content: Any) -> str | None:
    if isinstance(content, dict):
        return TYPE_TO_KIND.get(str(content.get("type")))
    return None


# --------------------------------------------------------------------------- text, summaries, previews
def plain_text(kind: str, content: dict[str, Any], limit: int = 200_000) -> str:
    """Readable text of a file (search, previews, word counts, AI context)."""
    out: list[str] = []
    if kind == "doc":
        for b in content.get("blocks", []):
            t = b.get("type")
            if t in ("heading", "paragraph", "quote"):
                out.append(runs_text(b.get("runs")))
            elif t == "list":
                out.extend(("- " + runs_text(i.get("runs"))) for i in b.get("items", []))
            elif t == "table":
                out.extend(" | ".join(runs_text(c.get("runs")) for c in r) for r in b.get("rows", []))
            elif t == "image" and b.get("caption"):
                out.append(b["caption"])
            elif t == "drawing":
                out.extend(element_text(e) for e in b.get("elements", []))
    elif kind == "slides":
        for n, s in enumerate(content.get("slides", []), 1):
            out.append(f"[Slide {n}]")
            out.extend(element_text(e) for e in s.get("elements", []))
            if s.get("notes"):
                out.append("Notes: " + s["notes"])
    elif kind == "sheet":
        for sh in content.get("sheets", []):
            out.append(f"[{sh.get('name')}]")
            for ref, cell in list(sh.get("cells", {}).items())[:5000]:
                v = cell.get("f") or cell.get("v")
                if v not in (None, ""):
                    out.append(f"{ref}: {v}")
            out.extend(element_text(e) for e in sh.get("elements") or [])
    text = "\n".join(x for x in out if x)
    return text[:limit]


def element_text(e: dict[str, Any]) -> str:
    """Readable text of a canvas element (text boxes, shapes with text, table cells)."""
    if e.get("type") == "table":
        return "\n".join(" | ".join(runs_text(c.get("runs")) for c in row) for row in e.get("rows") or [])
    return paras_text(e.get("paras")) if e.get("paras") else ""


def summary(kind: str, content: dict[str, Any]) -> dict[str, Any]:
    """Small preview stored in ``WorkspaceFile.meta["office"]`` (hub cards, search results)."""
    info: dict[str, Any] = {"kind": kind, "title": content.get("title", "")}
    if kind == "doc":
        text = plain_text(kind, content, 50_000)
        blocks = content.get("blocks", [])
        first_para = next((runs_text(b.get("runs")) for b in blocks if b.get("type") == "paragraph"
                           and runs_text(b.get("runs")).strip()), "")
        image = next((b.get("src") for b in blocks
                      if b.get("type") == "image" and str(b.get("src", "")).startswith("/")),
                     None)
        info.update({"words": len(text.split()), "blocks": len(blocks), "snippet": first_para[:220],
                     "theme": content.get("theme"), "image": image,
                     "headings": [runs_text(b.get("runs"))[:80] for b in blocks if b.get("type") == "heading"][:6]})
    elif kind == "slides":
        slides = content.get("slides", [])
        theme_name = content.get("theme") or DEFAULT_SLIDE_THEME
        theme = slide_theme(theme_name)
        first = slides[0] if slides else {}
        title = next((paras_text(e.get("paras"), " ") for e in first.get("elements", [])
                      if e.get("role") == "title" and e.get("paras")), "") or content.get("title", "")
        bg = dict(theme.get("bg") or {})
        bg.update({k: v for k, v in (first.get("bg") or {}).items() if v})
        info.update({"slides": len(slides), "theme": theme_name, "first_title": title[:120], "bg": bg,
                     "title_color": theme.get("title"), "accent": (theme.get("accent") or ["#7c5cff"])[0]})
    elif kind == "sheet":
        sheets = content.get("sheets", [])
        sh = sheets[0] if sheets else {"cells": {}}
        preview: list[list[str]] = []
        for r in range(1, 6):
            row = []
            for c in range(5):
                col = chr(65 + c)
                cell = sh.get("cells", {}).get(f"{col}{r}") or {}
                v = cell.get("f") if cell.get("f") else cell.get("v")
                row.append("" if v is None else str(v)[:18])
            preview.append(row)
        info.update({"sheets": len(sheets), "cells": sum(len(s.get("cells", {})) for s in sheets),
                     "charts": sum(len(s.get("charts", [])) for s in sheets), "preview": preview})
    return info


def _walk_srcs(kind: str, content: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
    """(holder dict, key) pairs of every image source in a file."""
    found: list[tuple[dict[str, Any], str]] = []

    def elements(items: list[dict[str, Any]]) -> None:
        for e in items or []:
            if e.get("type") == "image" and e.get("src"):
                found.append((e, "src"))

    if kind == "doc":
        bg = content.get("bg") or {}
        if bg.get("image"):
            found.append((bg, "image"))
        for b in content.get("blocks", []):
            if b.get("type") == "image" and b.get("src"):
                found.append((b, "src"))
            elif b.get("type") == "drawing":
                elements(b.get("elements", []))
    elif kind == "slides":
        for s in content.get("slides", []):
            bg = s.get("bg") or {}
            if bg.get("image"):
                found.append((bg, "image"))
            elements(s.get("elements", []))
    elif kind == "sheet":
        for sh in content.get("sheets", []):
            elements(sh.get("elements") or [])
    return found


def collect_srcs(kind: str, content: dict[str, Any]) -> set[str]:
    """Every image source used by a document / deck (exporters pre-load them with store.gather_media)."""
    return {holder[key] for holder, key in _walk_srcs(kind, content)}


def replace_srcs(kind: str, content: dict[str, Any], mapping: dict[str, str | None]) -> dict[str, Any]:
    """Replace image sources in place (importers use ``"pending:<key>"`` placeholders until images are stored).
    A mapping to None removes the image (element/block dropped, background cleared)."""
    for holder, key in _walk_srcs(kind, content):
        if holder[key] in mapping:
            holder[key] = mapping[holder[key]]
    if kind == "doc":
        content["blocks"] = [b for b in content.get("blocks", [])
                             if not (b.get("type") == "image" and not b.get("src"))]
        for b in content["blocks"]:
            if b.get("type") == "drawing":
                b["elements"] = [e for e in b.get("elements", [])
                                 if not (e.get("type") == "image" and not e.get("src"))]
    elif kind == "slides":
        for s in content.get("slides", []):
            s["elements"] = [e for e in s.get("elements", []) if not (e.get("type") == "image" and not e.get("src"))]
    elif kind == "sheet":
        for sh in content.get("sheets", []):
            if sh.get("elements"):
                sh["elements"] = [e for e in sh["elements"] if not (e.get("type") == "image" and not e.get("src"))]
    return content


def client_meta() -> dict[str, Any]:
    """Everything the browser editors need (embedded as JSON in the office templates)."""
    return {"kinds": KINDS, "slide_themes": SLIDE_THEMES, "doc_themes": DOC_THEMES, "layouts": LAYOUTS,
            "shapes": SHAPES, "chart_kinds": CHART_KINDS, "palettes": PALETTES, "number_formats": NUMBER_FORMATS,
            "filter_ops": FILTER_OPS, "transitions": TRANSITIONS, "fonts": FONTS, "font_keys": FONT_KEYS,
            "page_sizes": PAGE_SIZES, "slide": {"w": SLIDE_W, "h": SLIDE_H},
            "table_limits": {"rows": MAX_TABLE_ROWS, "cols": MAX_TABLE_COLS},
            "limits": {"blocks": MAX_BLOCKS, "slides": MAX_SLIDES, "elements": MAX_ELEMENTS, "sheets": MAX_SHEETS,
                       "rows": MAX_SHEET_ROWS, "cols": MAX_SHEET_COLS, "charts": MAX_CHARTS,
                       "content_bytes": MAX_CONTENT_BYTES}}
