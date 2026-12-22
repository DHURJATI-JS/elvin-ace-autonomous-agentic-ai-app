"""NEURONYX parity of the office formats and exports: the 8 NEURONYX design themes (none removed), slide table
elements (validated, exported as native PowerPoint tables, imported back), floating pictures / shapes on sheets
(validated, exported to .xlsx as anchored pictures), references to other sheets in .xlsx / .csv, and the document
background picture in .docx (Word page background, blended with the page colour; dark themes give a dark page)."""

from __future__ import annotations

import io
import zipfile

import pytest
from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

from app.services.office import docx_io, model, pptx_io, xlsx_io
from app.services.office import formula as fx

NEURONYX_THEMES = ["Arch dark", "Paper", "Midnight", "Forest", "Sunset", "Ocean", "Rose", "Mono"]
EXISTING_SLIDE_THEMES = ["aurora", "minimal", "midnight", "sunset", "forest", "ocean", "paper", "neon", "corporate"]
EXISTING_DOC_THEMES = ["modern", "classic", "elegant", "vivid", "ocean", "mono"]


def png_bytes(size=(64, 36), color=(124, 92, 255)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


# --------------------------------------------------------------------------- themes
def test_every_neuronyx_theme_exists_for_documents_and_slides():
    for themes in (model.SLIDE_THEMES, model.DOC_THEMES):
        labels = {t["label"].split(" (")[0].lower() for t in themes.values()}
        for name in NEURONYX_THEMES:
            assert name.lower() in labels, name
    assert all(k in model.SLIDE_THEMES for k in EXISTING_SLIDE_THEMES)  # nothing was removed
    assert all(k in model.DOC_THEMES for k in EXISTING_DOC_THEMES)
    for key in ("arch-dark", "midnight", "forest", "sunset"):
        assert model.DOC_THEMES[key]["dark"] is True and docx_io.is_dark(model.DOC_THEMES[key]["paper"])
    for key in model.DOC_THEMES:
        model.validate("doc", model.new_content("doc", "Themed", key))
    for key in model.SLIDE_THEMES:
        model.validate("slides", model.new_content("slides", "Themed", key))


# --------------------------------------------------------------------------- slide tables
def _table(**extra) -> dict:
    rows = [[{"runs": [{"t": "Plan"}]}, {"runs": [{"t": "Cost"}]}],
            [{"runs": [{"t": "Hosting"}]}, {"runs": [{"t": "$20", "b": True}], "align": "right"}],
            [{"runs": [{"t": "Domain"}]}]]  # short row: padded on validation
    return {"id": "tb1", "type": "table", "x": 100, "y": 150, "w": 600, "h": 180, "rot": 0, "rows": rows,
            "header": True, "banded": True, "widths": [0.6, 0.4], "style": {"fs": 22, "font": "body"}, **extra}


def test_table_elements_validate_and_stay_rectangular():
    deck = model.new_content("slides", "Tables")
    deck["slides"][0]["elements"].append(_table())
    model.validate("slides", deck)
    assert len(deck["slides"][0]["elements"][-1]["rows"][2]) == 2
    bad = model.new_content("slides", "Tables")
    bad["slides"][0]["elements"].append({**_table(), "rows": []})
    with pytest.raises(model.OfficeFormatError):
        model.validate("slides", bad)
    assert "Hosting | $20" in model.plain_text("slides", deck)


def test_pptx_exports_tables_natively_and_imports_them_back():
    deck = model.new_content("slides", "Tables", "arch-dark")
    deck["slides"][0]["elements"].append(_table())
    model.validate("slides", deck)
    data = pptx_io.export_pptx(deck, {})
    prs = Presentation(io.BytesIO(data))
    frames = [s for s in prs.slides[0].shapes if getattr(s, "has_table", False)]
    assert len(frames) == 1
    table = frames[0].table
    assert [[c.text for c in r.cells] for r in table.rows] == [["Plan", "Cost"], ["Hosting", "$20"], ["Domain", ""]]
    assert table.first_row is True and str(table.cell(0, 0).fill.fore_color.rgb) == "1793D1"  # theme accent
    back, _images = pptx_io.import_pptx(data, title="t.pptx")
    tbl = next(e for e in back["slides"][0]["elements"] if e["type"] == "table")
    assert [[model.runs_text(c["runs"]) for c in r] for r in tbl["rows"]] == [["Plan", "Cost"], ["Hosting", "$20"],
                                                                             ["Domain", ""]]
    assert tbl["header"] is True and tbl["widths"] == pytest.approx([0.6, 0.4], abs=0.01)
    assert any(r["t"] == "$20" and r.get("b") for c in tbl["rows"][1] for r in c["runs"])  # formatting kept
    from app.services.office import convert

    md = convert.slides_to_markdown(deck)
    assert "| Plan | Cost |" in md and "| Hosting | **$20** |" in md


def test_table_elements_in_document_drawings_export_to_word():
    doc = model.new_content("doc", "Drawing table")
    doc["blocks"].append({"id": "dr1", "type": "drawing", "h": 220, "elements": [_table(x=10, y=10)]})
    model.validate("doc", doc)
    png = docx_io.render_drawing(doc["blocks"][-1], model.doc_theme("modern"), {}, 650)
    from PIL import Image

    img = Image.open(io.BytesIO(png))
    assert img.size == (1300, 440) and img.getbbox() is not None  # something was drawn
    assert Document(io.BytesIO(docx_io.export_docx(doc, {}))).inline_shapes


# --------------------------------------------------------------------------- docx background picture
def test_docx_export_writes_the_background_picture_blended_with_the_page():
    doc = model.new_content("doc", "Background", "modern")
    doc["bg"] = {"color": "#ffffff", "image": "/api/office/media/5", "opacity": 0.25}
    data = docx_io.export_docx(doc, {"/api/office/media/5": png_bytes((40, 60), (0, 0, 255))})
    d = Document(io.BytesIO(data))
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    background = d.element.find(f"{w}background")
    assert background is not None
    fill = background.find(f"{{{docx_io.VML}}}background/{{{docx_io.VML}}}fill")
    assert fill is not None and fill.get("type") == "frame"
    rid = fill.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
    blob = d.part.related_parts[rid].blob
    from PIL import Image

    page = Image.open(io.BytesIO(blob)).convert("RGB")
    assert page.size == (round(794 * docx_io.BG_DPI_SCALE), round(1123 * docx_io.BG_DPI_SCALE))
    r, g, b = page.getpixel((page.width // 2, page.height // 2))
    assert (r, g, b) == pytest.approx((191, 191, 255), abs=4)  # 25 % blue over the white page
    assert d.settings.element.find(f"{w}displayBackgroundShape") is not None
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert any(n.startswith("word/media/") for n in z.namelist())


def test_docx_dark_theme_gives_a_dark_page_and_no_picture_without_media():
    doc = model.new_content("doc", "Dark", "arch-dark")
    doc["bg"] = {"color": None, "image": "/api/office/media/404", "opacity": 0.2}  # missing picture: skipped
    d = Document(io.BytesIO(docx_io.export_docx(doc, {})))
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    background = d.element.find(f"{w}background")
    assert background is not None and background.get(f"{w}color") == "0A0E13"
    assert background.find(f"{{{docx_io.VML}}}background") is None
    assert str(d.styles["Normal"].font.color.rgb) == "D4DBE4"  # light text on the dark page


# --------------------------------------------------------------------------- sheets: other sheets + floating objects
def _book() -> dict:
    long = "Quarterly revenue by region and channel"  # > 31 characters: Excel shortens the title
    return {"type": "esheet", "v": 1, "title": "Book", "active": 0, "sheets": [
        {"id": "a", "name": long, "rows": 20, "cols": 6, "cells": {"A1": {"v": 10}, "A2": {"v": 32}},
         "colw": {"A": 150},
         "elements": [{"id": "pic1", "type": "image", "src": "/api/office/media/9", "x": 160, "y": 60, "w": 120,
                       "h": 60, "rot": 0, "crop": {}},
                      {"id": "box1", "type": "shape", "shape": "roundRect", "x": 10, "y": 300, "w": 90, "h": 40,
                       "rot": 0, "fill": "@accent1", "paras": [{"runs": [{"t": "Note"}]}], "style": {"fs": 14}}]},
        {"id": "b", "name": "Summary", "rows": 20, "cols": 6, "cells": {
            "A1": {"f": f"=SUM('{long}'!A1:A2)"}, "A2": {"f": f"=VLOOKUP(32,'{long}'!A1:A2,1,FALSE)"}}}]}


def test_sheet_floating_objects_validate():
    book = _book()
    model.validate("sheet", book)
    assert model.collect_srcs("sheet", book) == {"/api/office/media/9"}
    book["sheets"][0]["elements"].append(dict(book["sheets"][0]["elements"][0]))
    with pytest.raises(model.OfficeFormatError, match="duplicate element"):
        model.validate("sheet", book)
    dropped = model.replace_srcs("sheet", _book(), {"/api/office/media/9": None})
    assert [e["id"] for e in dropped["sheets"][0]["elements"]] == ["box1"]


def test_xlsx_export_maps_sheet_titles_in_formulas_and_anchors_pictures():
    data = xlsx_io.export_xlsx(_book(), {"/api/office/media/9": png_bytes((120, 60))})
    wb = load_workbook(io.BytesIO(data))
    title = wb.sheetnames[0]
    assert len(title) <= 31 and wb.sheetnames[1] == "Summary"
    assert wb["Summary"]["A1"].value == f"=SUM('{title}'!A1:A2)"
    ws = wb[title]
    assert len(ws._images) == 2
    anchors = sorted((img.anchor._from.col, img.anchor._from.row) for img in ws._images)
    assert anchors == [(0, 11), (1, 2)]  # x 160 px is in column B (A is 150 px wide), y 60 px in row 3
    back = xlsx_io.import_xlsx(data, title="Book")
    model.validate("sheet", back)
    long = back["sheets"][0]["name"]
    assert back["sheets"][1]["cells"]["A1"] == {"f": f"=SUM('{long}'!A1:A2)"}
    assert fx.evaluate_book(back)[1]["A1"] == 42


def test_csv_export_computes_references_to_other_sheets():
    text = xlsx_io.export_csv(_book(), sheet=1)
    assert text.splitlines()[:2] == ["42", "32"]
