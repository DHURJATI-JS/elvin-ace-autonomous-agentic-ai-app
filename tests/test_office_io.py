"""Office suite file formats: Word / Excel / PowerPoint / CSV export -> open with the real libraries -> import back.

Every importer returns native content whose pictures are ``pending:<key>`` placeholders; after the placeholders are
replaced (as app/services/office/convert.py does) the content must pass model.validate()."""

from __future__ import annotations

import io
import re
import zipfile

import pytest
from docx import Document
from docx.enum.text import WD_BREAK
from docx.shared import Inches
from openpyxl import Workbook, load_workbook
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE, MSO_SHAPE_TYPE
from pptx.util import Emu

from app.services.office import docx_io, model, pptx_io, xlsx_io
from app.services.office import formula as fx

IMG = "/api/office/media/5"
IMG2 = "/api/office/media/6"


def _png(color=(220, 40, 40), size=(80, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _resolve(kind: str, content: dict, images: list[dict]) -> dict:
    """Do what convert.import_bytes does: store pictures (here: fake media ids) and validate."""
    for img in images:
        assert set(img) >= {"key", "data", "ext", "name"}
        assert img["ext"] in ("png", "jpg", "gif", "bmp", "webp")
        Image.open(io.BytesIO(img["data"])).verify()
    mapping = {f"pending:{img['key']}": f"/api/office/media/{900 + n}" for n, img in enumerate(images)}
    model.replace_srcs(kind, content, mapping)
    assert not any(s.startswith("pending:") for s in model.collect_srcs(kind, content))
    return model.validate(kind, content)


# =========================================================================== Word
def _sample_doc() -> dict:
    doc = model.new_content("doc", "Quarterly report", "classic")
    doc["bg"]["color"] = "#fffdf7"
    doc["blocks"] = [
        {"id": "b1", "type": "heading", "level": 1, "runs": [{"t": "Quarterly report"}]},
        {"id": "b2", "type": "paragraph", "align": "justify", "runs": [
            {"t": "Revenue grew "}, {"t": "12%", "b": True, "c": "#16a34a"}, {"t": " this quarter. ", "i": True},
            {"t": "Details", "href": "https://example.com/report"}]},
        {"id": "b3", "type": "heading", "level": 2, "runs": [{"t": "Highlights"}]},
        {"id": "b4", "type": "list", "ordered": True, "items": [
            {"runs": [{"t": "First win"}], "level": 0}, {"runs": [{"t": "Nested detail"}], "level": 1}]},
        {"id": "b5", "type": "list", "ordered": False, "items": [{"runs": [{"t": "Bullet A"}], "level": 0},
                                                                   {"runs": [{"t": "Bullet B"}], "level": 0}]},
        {"id": "b6", "type": "quote", "runs": [{"t": "Stay hungry, stay foolish."}]},
        {"id": "b7", "type": "table", "header": True, "widths": [0.7, 0.3], "rows": [
            [{"runs": [{"t": "Product"}]}, {"runs": [{"t": "Q1"}]}],
            [{"runs": [{"t": "Alpha"}], "bg": "#fef9c3"}, {"runs": [{"t": "120"}], "align": "right"}],
            [{"runs": [{"t": "Beta"}]}, {"runs": [{"t": "80"}], "align": "right"}]]},
        {"id": "b8", "type": "image", "src": IMG, "w": 300, "h": 200, "rot": 12, "crop": {"l": 0.1, "r": 0.1},
         "align": "center", "caption": "A red box", "alt": "red box"},
        {"id": "b9", "type": "drawing", "h": 220, "elements": [
            {"id": "e1", "type": "shape", "shape": "star", "x": 20, "y": 20, "w": 120, "h": 120, "rot": 10,
             "fill": "@accent1", "stroke": "#111111", "sw": 2},
            {"id": "e2", "type": "shape", "shape": "arrow", "x": 160, "y": 60, "w": 200, "h": 20, "rot": -20,
             "stroke": "#ef4444", "sw": 3},
            {"id": "e3", "type": "text", "x": 380, "y": 30, "w": 220, "h": 120,
             "paras": [{"runs": [{"t": "A text box that wraps over a few lines"}]}],
             "style": {"fs": 18, "fill": "#e0e7ff"}},
            {"id": "e4", "type": "image", "x": 420, "y": 150, "w": 100, "h": 60, "src": IMG, "crop": {}}]},
        {"id": "b10", "type": "pagebreak"},
        {"id": "b11", "type": "divider"},
        {"id": "b12", "type": "paragraph", "runs": [{"t": "After the break", "bg": "#fde68a", "s": True,
                                                     "f": "mono", "sz": 20}]},
    ]
    return model.validate("doc", doc)


def test_docx_export_opens_with_python_docx_and_contains_the_content():
    data = docx_io.export_docx(_sample_doc(), {IMG: _png()})
    d = Document(io.BytesIO(data))
    assert d.core_properties.title == "Quarterly report"
    styled = [(p.style.name, p.text) for p in d.paragraphs if p.text]
    assert ("Heading 1", "Quarterly report") in styled
    assert ("Heading 2", "Highlights") in styled
    assert ("List Number", "First win") in styled and ("List Number 2", "Nested detail") in styled
    assert ("List Bullet", "Bullet A") in styled
    assert ("Quote", "Stay hungry, stay foolish.") in styled
    assert ("Caption", "A red box") in styled
    body = next(p for p in d.paragraphs if p.text.startswith("Revenue grew"))
    bold = next(r for r in body.runs if r.text == "12%")
    assert bold.bold is True and str(bold.font.color.rgb) == "16A34A"
    assert body.text == "Revenue grew 12% this quarter. Details"  # the hyperlink text is part of the paragraph
    assert any(rel.reltype.endswith("/hyperlink") and rel.target_ref == "https://example.com/report"
               for rel in d.part.rels.values())
    table = d.tables[0]
    assert [[c.text for c in row.cells] for row in table.rows] == [["Product", "Q1"], ["Alpha", "120"], ["Beta", "80"]]
    assert all(r.bold for r in table.rows[0].cells[0].paragraphs[0].runs)
    assert len(d.inline_shapes) == 2  # the picture + the rasterised drawing
    xml = d.element.xml
    assert 'w:type="page"' in xml and "<w:pBdr>" in xml and 'w:fill="FEF9C3"' in xml
    assert d.element.find("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}background") is not None


def test_docx_roundtrip_keeps_structure_formatting_and_pictures():
    data = docx_io.export_docx(_sample_doc(), {IMG: _png()})
    doc, images = docx_io.import_docx(data, title="fallback title")
    assert doc["title"] == "Quarterly report" and doc["theme"] == "classic"
    assert len(images) == 2
    _resolve("doc", doc, images)
    kinds = [b["type"] for b in doc["blocks"]]
    assert kinds == ["heading", "paragraph", "heading", "list", "list", "quote", "table", "image", "image",
                     "pagebreak", "divider", "paragraph"]
    blocks = doc["blocks"]
    para = blocks[1]
    assert model.runs_text(para["runs"]) == "Revenue grew 12% this quarter. Details" and para["align"] == "justify"
    assert {"t": "12%", "b": True, "c": "#16a34a"} in para["runs"]
    assert any(r.get("href") == "https://example.com/report" for r in para["runs"])
    ordered, bullets = blocks[3], blocks[4]
    assert ordered["ordered"] is True and [i["level"] for i in ordered["items"]] == [0, 1]
    assert bullets["ordered"] is False and len(bullets["items"]) == 2
    table = blocks[6]
    assert table["header"] is True and model.runs_text(table["rows"][1][0]["runs"]) == "Alpha"
    assert table["rows"][1][0]["bg"] == "#fef9c3" and table["rows"][1][1]["align"] == "right"
    picture = blocks[7]
    assert picture["caption"] == "A red box" and picture["alt"] == "red box" and picture["src"].startswith("/api/")
    last = blocks[-1]["runs"][0]
    assert last["t"] == "After the break" and last["s"] and last["bg"] == "#fde68a" and last["f"] == "mono"
    assert last["sz"] == 20


def test_docx_import_of_a_foreign_document():
    d = Document()
    d.core_properties.title = ""
    d.add_paragraph("Project Atlas", style="Title")
    d.add_paragraph("Goals", style="Heading 1")
    d.add_paragraph("Ship the beta", style="List Number")
    d.add_paragraph("Collect feedback", style="List Number")
    p = d.add_paragraph("Before a break ")
    p.add_run().add_break(WD_BREAK.PAGE)
    t = d.add_table(rows=2, cols=3)
    t.cell(0, 0).merge(t.cell(0, 1))
    t.cell(0, 0).text = "Merged"
    t.cell(1, 2).text = "x"
    d.add_picture(io.BytesIO(_png((10, 200, 30), (40, 40))), width=Inches(1))
    d.add_paragraph("Figure 1", style="Caption")
    doc, images = docx_io.import_docx(_save_docx(d), title="Atlas.docx")
    _resolve("doc", doc, images)
    assert doc["title"] == "Project Atlas"
    kinds = [b["type"] for b in doc["blocks"]]
    assert kinds[:3] == ["heading", "heading", "list"] and "table" in kinds and "pagebreak" in kinds
    lst = doc["blocks"][2]
    assert lst["ordered"] is True and [model.runs_text(i["runs"]) for i in lst["items"]] == ["Ship the beta",
                                                                                              "Collect feedback"]
    table = next(b for b in doc["blocks"] if b["type"] == "table")
    assert len(table["rows"]) == 2 and all(len(r) == 3 for r in table["rows"])
    image = next(b for b in doc["blocks"] if b["type"] == "image")
    assert image["caption"] == "Figure 1" and round(image["w"]) == 96


def _save_docx(d) -> bytes:
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def test_drawing_rasteriser_and_picture_normaliser():
    block = {"id": "d1", "type": "drawing", "h": 100, "elements": [
        {"id": "r", "type": "shape", "shape": "rect", "x": 10, "y": 10, "w": 50, "h": 50, "fill": "#ff0000"}]}
    png = docx_io.render_drawing(block, model.doc_theme("modern"), {}, 200, scale=1.0)
    with Image.open(io.BytesIO(png)) as img:
        assert img.size == (200, 100)
        assert img.getpixel((30, 30))[:3] == (255, 0, 0) and img.getpixel((150, 80))[3] == 0
    tiff = io.BytesIO()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(tiff, "TIFF")
    data, ext = docx_io.normalize_image(tiff.getvalue(), "tiff")
    assert ext == "png" and Image.open(io.BytesIO(data)).format == "PNG"
    assert docx_io.normalize_image(b"not a picture", "png") is None


# =========================================================================== Excel + CSV
def _sample_book() -> dict:
    book = model.new_content("sheet", "Sales 2026")
    sh = book["sheets"][0]
    sh["name"] = "Sales"
    rows = [["Product", "Q1", "Q2", "Total"], ["Alpha", 120, 150, None], ["Beta", 80, 95.5, None],
            ["Gamma", 45, 60, None]]
    for r, row in enumerate(rows):
        for c, v in enumerate(row):
            if v is not None:
                sh["cells"][fx.ref_str(c, r)] = {"v": v}
    for r in range(1, 4):
        sh["cells"][fx.ref_str(3, r)] = {"f": f"=SUM(B{r + 1}:C{r + 1})", "fmt": "currency"}
    sh["cells"]["A1"]["b"] = True
    sh["cells"]["A5"] = {"v": "Average", "b": True}
    sh["cells"]["B5"] = {"f": "=AVERAGE(B2:B4)", "fmt": "number"}
    sh["cells"]["C5"] = {"f": "=ROUND(AVERAGE(C2:C4),1)"}
    sh["cells"]["D5"] = {"v": 0.125, "fmt": "percent", "bg": "#fef9c3", "c": "#b91c1c", "al": "center"}
    sh["cells"]["E1"] = {"v": "=not a formula"}
    sh.update({"freeze": 1, "colw": {"A": 161}, "filter": {"col": "B", "op": "gt", "q": "50"},
               "cf": [{"range": "B2:C4", "type": "scale", "colors": ["#f87171", "#fbbf24", "#22c55e"]},
                      {"range": "D2:D4", "type": "bars", "colors": ["#3b82f6"]}],
               "charts": [{"id": "c1", "type": "bar", "title": "Quarterly sales", "range": "A1:C4", "series": "cols",
                           "trend": True, "palette": "ocean", "w": 480, "h": 300},
                          {"id": "c2", "type": "line", "title": "Trend", "range": "A1:C4", "series": "cols",
                           "palette": "sunset", "w": 480, "h": 300},
                          {"id": "c3", "type": "combo", "title": "Mix", "range": "A1:C4", "series": "cols"},
                          {"id": "c4", "type": "pie", "title": "Share", "range": "A1:B4", "series": "cols"},
                          {"id": "c5", "type": "scatter", "title": "Spread", "range": "B1:C4", "series": "cols"},
                          {"id": "c6", "type": "stacked", "title": "By row", "range": "A1:C4", "series": "rows"}]})
    other = model.new_sheet("Notes")
    other["cells"] = {"A1": {"v": "free text"}, "A2": {"v": 46372, "fmt": "date"}}
    book["sheets"].append(other)
    return model.validate("sheet", book)


def test_xlsx_export_has_formulas_formats_freeze_cf_and_native_charts():
    data = xlsx_io.export_xlsx(_sample_book())
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert len([n for n in names if re.match(r"xl/charts/chart\d+\.xml$", n)]) == 6
    wb = load_workbook(io.BytesIO(data))
    assert wb.sheetnames == ["Sales", "Notes"] and wb.properties.title == "Sales 2026"
    ws = wb["Sales"]
    assert ws["D2"].value == "=SUM(B2:C2)" and ws["D2"].number_format == '"$"#,##0.00'
    assert ws["B5"].value == "=AVERAGE(B2:B4)" and ws["B5"].number_format == "#,##0.00"
    assert ws["D5"].number_format == "0.00%" and ws["D5"].fill.fgColor.rgb == "FFFEF9C3"
    assert ws["D5"].font.color.rgb == "FFB91C1C" and ws["D5"].alignment.horizontal == "center"
    assert ws["A1"].font.b is True
    assert ws["E1"].value == "=not a formula" and ws["E1"].data_type == "s"
    assert ws.freeze_panes == "A2" and ws.auto_filter.ref == "A1:E5"
    assert round(ws.column_dimensions["A"].width) == 23
    rules = {str(c.sqref): [r.type for r in c.rules] for c in ws.conditional_formatting}
    assert rules == {"B2:C4": ["colorScale"], "D2:D4": ["dataBar"]}
    assert len(ws._charts) == 6
    assert wb["Notes"]["A2"].number_format == "yyyy-mm-dd"


def test_xlsx_roundtrip_restores_cells_formats_and_charts():
    book = xlsx_io.import_xlsx(xlsx_io.export_xlsx(_sample_book()), title="ignored")
    model.validate("sheet", book)
    assert book["title"] == "Sales 2026" and [s["name"] for s in book["sheets"]] == ["Sales", "Notes"]
    sh = book["sheets"][0]
    cells = sh["cells"]
    assert cells["D2"] == {"f": "=SUM(B2:C2)", "fmt": "currency"}
    assert cells["B5"] == {"f": "=AVERAGE(B2:B4)", "fmt": "number"}
    assert cells["C5"]["f"] == "=ROUND(AVERAGE(C2:C4),1)"
    assert cells["D5"] == {"v": 0.125, "fmt": "percent", "c": "#b91c1c", "bg": "#fef9c3", "al": "center"}
    assert cells["A1"] == {"v": "Product", "b": True} and cells["C3"] == {"v": 95.5}
    assert sh["freeze"] == 1 and sh["colw"]["A"] == 161 and sh["rows"] == 100 and sh["cols"] == 26
    assert sh["cf"] == [{"range": "B2:C4", "type": "scale", "colors": ["#f87171", "#fbbf24", "#22c55e"]},
                        {"range": "D2:D4", "type": "bars", "colors": ["#3b82f6"]}]
    charts = [(c["type"], c["range"], c["series"], c["title"]) for c in sh["charts"]]
    assert charts == [("bar", "A1:C4", "cols", "Quarterly sales"), ("line", "A1:C4", "cols", "Trend"),
                      ("combo", "A1:C4", "cols", "Mix"), ("pie", "A1:B4", "cols", "Share"),
                      ("scatter", "B1:C4", "cols", "Spread"), ("stacked", "A1:C4", "rows", "By row")]
    assert sh["charts"][0]["trend"] is True
    values = fx.evaluate_cells(cells)
    assert values["D2"] == 270 and values["B5"] == pytest.approx(81.6667, rel=1e-4)
    notes = book["sheets"][1]["cells"]
    assert notes["A2"] == {"v": 46372, "fmt": "date"}


def test_xlsx_import_keeps_supported_formulas_and_uses_cached_values_otherwise():
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    ws["A1"], ws["A2"] = 2, 3
    ws["A3"] = "=SUM(A1:A2)"
    ws["B1"] = "=TODAY()"
    ws["B2"] = "=Other!A1"
    wb.create_sheet("Other")["A1"] = "remote"
    buf = io.BytesIO()
    wb.save(buf)
    patched = _with_cached_values(buf.getvalue(), {"TODAY()": "46372", "Other!A1": "remote"})
    book = xlsx_io.import_xlsx(patched, title="Cached")
    model.validate("sheet", book)
    cells = book["sheets"][0]["cells"]
    assert cells["A3"] == {"f": "=SUM(A1:A2)"}
    assert cells["B1"] == {"v": 46372} and "f" not in cells["B1"]
    # references to other sheets of the workbook are supported: the formula stays and computes Excel's value
    assert cells["B2"] == {"f": "=Other!A1"}
    assert fx.evaluate_book(book)[0]["B2"] == "remote"
    assert book["title"] == "Cached"


def _with_cached_values(data: bytes, cached: dict[str, str]) -> bytes:
    """openpyxl writes formulas without cached results: add them like Excel would."""
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            raw = src.read(item.filename)
            if item.filename.startswith("xl/worksheets/sheet"):
                xml = raw.decode("utf-8")
                for formula, value in cached.items():
                    t = ' t="str"' if not value.replace(".", "").isdigit() else ""
                    xml = re.sub(rf'<c r="([A-Z]+\d+)"([^>]*)><f>{re.escape(formula)}</f><v\s*/?>(</v>)?',
                                 rf'<c r="\1"\2{t}><f>{formula}</f><v>{value}</v>', xml)
                raw = xml.encode("utf-8")
            dst.writestr(item, raw)
    return out.getvalue()


def test_csv_export_shows_computed_values_and_import_parses_numbers():
    book = _sample_book()
    text = xlsx_io.export_csv(book)
    lines = text.strip().splitlines()
    assert lines[0] == "Product,Q1,Q2,Total,'=not a formula"
    assert lines[1] == "Alpha,120,150,$270.00,"
    assert lines[4] == "Average,81.67,101.8,12.50%,"
    assert xlsx_io.export_csv(book, 1).splitlines() == ["free text", "2026-12-16"]
    back = xlsx_io.import_csv(text.encode("utf-8"), title="back")
    model.validate("sheet", back)
    cells = back["sheets"][0]["cells"]
    assert cells["D2"] == {"v": 270.0, "fmt": "currency"} and cells["D5"] == {"v": 0.125, "fmt": "percent"}
    assert cells["E1"] == {"v": "=not a formula", "b": True} and back["sheets"][0]["freeze"] == 1
    euro = xlsx_io.import_csv("﻿Name;Share;Price;Date\nAlpha;12,5%;3,75;2026-12-16\n".encode(), title="euro")
    model.validate("sheet", euro)
    c = euro["sheets"][0]["cells"]
    assert c["B2"] == {"v": 0.125, "fmt": "percent"} and c["C2"] == {"v": 3.75}
    assert c["D2"] == {"v": 46372.0, "fmt": "date"}
    tsv = xlsx_io.import_csv("a\tb\n1\t2\n", title="tabs")
    assert tsv["sheets"][0]["cells"]["B2"] == {"v": 2.0}


# =========================================================================== PowerPoint
def _sample_deck() -> dict:
    deck = model.new_content("slides", "Launch plan", "aurora")
    s1 = deck["slides"][0]
    s1["notes"] = "Welcome everyone. Introduce the team."
    s1["bg"] = {"image": IMG, "dim": 0.3}
    s2 = model.new_slide("title-content", title="Key points", body=["Fast", "Local-first", "Private"])
    s2["notes"] = "Explain each point."
    s2["transition"] = "push"
    s2["bg"] = {"gradient": ["#0c4a6e", "#0891b2", 135]}
    s2["elements"] += [
        {"id": "pic1", "type": "image", "x": 900, "y": 400, "w": 300, "h": 200, "rot": 5, "src": IMG2,
         "crop": {"l": 0.1, "r": 0.1}},
        {"id": "shp1", "type": "shape", "shape": "star", "x": 60, "y": 560, "w": 120, "h": 120, "rot": 15,
         "fill": "@accent2", "stroke": "#ffffff", "sw": 3, "op": 0.8, "paras": [{"runs": [{"t": "New"}]}],
         "style": {"fs": 20}},
        {"id": "box1", "type": "shape", "shape": "roundRect", "x": 220, "y": 560, "w": 160, "h": 80, "radius": 20,
         "fill": "#ffffff", "stroke": None, "sw": 0},
        {"id": "arr1", "type": "shape", "shape": "arrow", "x": 300, "y": 600, "w": 300, "h": 20, "rot": -30,
         "stroke": "#facc15", "sw": 4},
        {"id": "ch1", "type": "chart", "x": 640, "y": 160, "w": 560, "h": 220, "chart": {
            "kind": "bar", "title": "Users", "labels": ["Jan", "Feb", "Mar"], "palette": "ocean", "legend": True,
            "series": [{"name": "2026", "data": [10, 20, 35]}, {"name": "2025", "data": [5, 9, None]}]}},
    ]
    s3 = model.new_slide("big-number", stat="87%", caption="of users love it")
    s3.update({"hidden": True, "transition": "zoom", "bg": {"color": "#111827"}})
    deck["slides"] += [s2, s3]
    return model.validate("slides", deck)


def _media() -> dict[str, bytes]:
    return {IMG: _png((200, 50, 90), (400, 300)), IMG2: _png((30, 120, 220), (160, 90))}


def test_pptx_export_has_backgrounds_notes_transitions_charts_and_shapes():
    data = pptx_io.export_pptx(_sample_deck(), _media())
    prs = Presentation(io.BytesIO(data))
    assert (prs.slide_width, prs.slide_height) == (Emu(1280 * 9525), Emu(720 * 9525))
    assert prs.core_properties.title == "Launch plan" and len(prs.slides) == 3
    s1, s2, s3 = prs.slides
    first = s1.shapes[0]
    assert first.shape_type == MSO_SHAPE_TYPE.PICTURE and first.name == "Background"
    assert (first.left, first.top, first.width, first.height) == (0, 0, prs.slide_width, prs.slide_height)
    assert first.crop_top == pytest.approx(0.125) and first.crop_bottom == pytest.approx(0.125)  # 4:3 -> 16:9
    assert [sh.text_frame.text for sh in s1.shapes if sh.has_text_frame and sh.text_frame.text] == ["Launch plan"]
    assert s1.notes_slide.notes_text_frame.text == "Welcome everyone. Introduce the team."
    assert b"<p:fade/>" in _slide_xml(s1) and b'<p:push dir="l"/>' in _slide_xml(s2) and b"<p:zoom/>" in _slide_xml(s3)
    assert s3._element.get("show") == "0"
    texts = [sh.text_frame.text for sh in s2.shapes if sh.has_text_frame and sh.text_frame.text]
    assert "Key points" in texts and "Fast\nLocal-first\nPrivate" in texts and "New" in texts
    assert b'<a:buChar char="\xe2\x80\xa2"/>' in _slide_xml(s2)
    assert b"<a:gradFill" in _slide_xml(s2) and b'ang="2700000"' in _slide_xml(s2)
    kinds = [sh.shape_type for sh in s2.shapes]
    assert MSO_SHAPE_TYPE.PICTURE in kinds and MSO_SHAPE_TYPE.CHART in kinds and MSO_SHAPE_TYPE.LINE in kinds
    star = next(sh for sh in s2.shapes if sh.name.endswith(":shp1"))
    assert star.auto_shape_type == MSO_SHAPE.STAR_5_POINT and round(star.rotation) == 15
    chart = next(sh for sh in s2.shapes if sh.has_chart).chart
    assert list(chart.plots[0].categories) == ["Jan", "Feb", "Mar"] and chart.chart_title.text_frame.text == "Users"
    assert b'<a:tailEnd type="triangle"' in _slide_xml(s2)
    picture = next(sh for sh in s2.shapes if sh.name.endswith(":pic1"))
    assert picture.crop_left == pytest.approx(0.1) and round(picture.rotation) == 5


def _slide_xml(slide) -> bytes:
    from lxml import etree

    return etree.tostring(slide._element, encoding="utf-8")


def test_pptx_roundtrip_keeps_layout_text_notes_and_pictures():
    deck, images = pptx_io.import_pptx(pptx_io.export_pptx(_sample_deck(), _media()), title="fallback")
    assert deck["title"] == "Launch plan" and deck["theme"] == "aurora" and (deck["w"], deck["h"]) == (1280, 720)
    assert len(images) == 2  # background + picture (each stored once)
    _resolve("slides", deck, images)
    s1, s2, s3 = deck["slides"]
    assert s1["bg"]["image"].startswith("/api/office/media/") and s1["bg"]["dim"] == pytest.approx(0.3)
    assert s1["notes"] == "Welcome everyone. Introduce the team." and s1["transition"] == "fade"
    title = next(e for e in s1["elements"] if e.get("role") == "title")
    assert model.paras_text(title["paras"]) == "Launch plan" and (title["x"], title["w"]) == (110, 1060)
    assert s2["bg"]["gradient"] == ["#0c4a6e", "#0891b2", 135.0] and s2["transition"] == "push"
    body = next(e for e in s2["elements"] if e.get("role") == "body")
    assert [model.runs_text(p["runs"]) for p in body["paras"]] == ["Fast", "Local-first", "Private"]
    assert all(p.get("bullet") is True for p in body["paras"])
    by_id = {e["id"]: e for e in s2["elements"]}
    assert by_id["pic1"]["crop"] == {"l": 0.1, "r": 0.1} and by_id["pic1"]["rot"] == pytest.approx(5)
    assert by_id["shp1"]["shape"] == "star" and by_id["shp1"]["op"] == pytest.approx(0.8)
    assert by_id["box1"]["shape"] == "roundRect" and by_id["box1"]["radius"] == pytest.approx(20, abs=0.5)
    arrow = by_id["arr1"]
    assert arrow["shape"] == "arrow" and arrow["rot"] == pytest.approx(330, abs=0.01)
    assert (arrow["x"], arrow["w"]) == pytest.approx((300, 300), abs=0.6)
    chart = by_id["ch1"]["chart"]
    assert chart["kind"] == "bar" and chart["labels"] == ["Jan", "Feb", "Mar"] and chart["title"] == "Users"
    assert chart["series"][0] == {"name": "2026", "data": [10.0, 20.0, 35.0]}
    assert chart["series"][1]["data"] == [5.0, 9.0, None]
    assert s3["hidden"] is True and s3["transition"] == "zoom" and s3["bg"] == {"color": "#111827"}


def test_pptx_import_of_a_foreign_deck():
    prs = Presentation()  # default 4:3 template with real placeholders
    s = prs.slides.add_slide(prs.slide_layouts[0])
    s.shapes.title.text = "Board update"
    s.placeholders[1].text = "December"
    s2 = prs.slides.add_slide(prs.slide_layouts[1])
    s2.shapes.title.text = "Agenda"
    s2.placeholders[1].text_frame.text = "Numbers"
    s2.placeholders[1].text_frame.add_paragraph().text = "Hiring"
    group = s2.shapes.add_group_shape()
    group.shapes.add_shape(MSO_SHAPE.OVAL, Emu(914400), Emu(914400), Emu(914400), Emu(457200))
    group.shapes.add_shape(MSO_SHAPE.RECTANGLE, Emu(2743200), Emu(914400), Emu(457200), Emu(457200))
    s2.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Emu(0), Emu(0), Emu(914400), Emu(914400))
    table = s2.shapes.add_table(2, 2, Emu(0), Emu(4572000), Emu(2743200), Emu(914400)).table
    table.cell(0, 0).text, table.cell(1, 1).text = "Head", "Cell"
    buf = io.BytesIO()
    prs.save(buf)
    deck, images = pptx_io.import_pptx(buf.getvalue(), title="board.pptx")
    _resolve("slides", deck, images)
    assert deck["title"] == "Board update" and deck["theme"] == "minimal"
    assert deck["w"] == 1280 and deck["h"] == 960  # 4:3 kept
    first = deck["slides"][0]["elements"]
    assert {e.get("role") for e in first} >= {"title", "subtitle"}
    agenda = deck["slides"][1]["elements"]
    body = next(e for e in agenda if e.get("role") == "body")
    assert [model.runs_text(p["runs"]) for p in body["paras"]] == ["Numbers", "Hiring"]
    assert all(p.get("bullet") for p in body["paras"])
    shapes = [e for e in agenda if e["type"] == "shape"]
    assert {e["shape"] for e in shapes} == {"ellipse", "rect", "line"}
    oval = next(e for e in shapes if e["shape"] == "ellipse")
    assert (oval["x"], oval["y"], oval["w"]) == pytest.approx((128, 128, 128), abs=0.6)  # 1 inch = 128 px here
    line = next(e for e in shapes if e["shape"] == "line")
    assert line["rot"] == pytest.approx(45) and line["w"] == pytest.approx(181.0, abs=0.6)
    # tables come back as native table elements (cells, header row, column widths)
    tbl = next(e for e in agenda if e["type"] == "table")
    assert [[model.runs_text(c["runs"]) for c in row] for row in tbl["rows"]] == [["Head", ""], ["", "Cell"]]
    assert tbl["header"] is True and tbl["widths"] == [0.5, 0.5]


def test_exporters_accept_minimal_content():
    assert Document(io.BytesIO(docx_io.export_docx(model.new_content("doc", "Empty"), {}))).paragraphs
    assert load_workbook(io.BytesIO(xlsx_io.export_xlsx(model.new_content("sheet", "Empty")))).sheetnames == ["Sheet1"]
    deck = model.new_content("slides", "Empty")
    deck["slides"][0]["elements"][0]["paras"] = []  # an untouched placeholder is not exported
    prs = Presentation(io.BytesIO(pptx_io.export_pptx(deck, {})))
    assert len(prs.slides) == 1 and not [sh for sh in prs.slides[0].shapes if sh.has_text_frame]
    assert xlsx_io.export_csv(model.new_content("sheet", "Empty")) == ""


def test_exporters_drop_control_characters_instead_of_failing():
    doc = model.new_content("doc", "Bell\x07 title")
    doc["blocks"][1]["runs"] = [{"t": "tab\there, bell\x07, nul\x00 gone"}]
    text = "\n".join(p.text for p in Document(io.BytesIO(docx_io.export_docx(doc, {}))).paragraphs)
    assert "tab\there, bell, nul gone" in text
    book = model.new_content("sheet", "Ctl")
    book["sheets"][0]["name"] = "Odd\x01 name"
    book["sheets"][0]["cells"] = {"A1": {"v": "x\x02y"}}
    wb = load_workbook(io.BytesIO(xlsx_io.export_xlsx(book)))
    assert wb.sheetnames == ["Odd name"] and wb.active["A1"].value == "xy"
    deck = model.new_content("slides", "Ctl")
    deck["slides"][0]["elements"][0]["paras"] = [{"runs": [{"t": "a\x0bb"}]}]
    deck["slides"][0]["notes"] = "note\x1f!"
    slide = Presentation(io.BytesIO(pptx_io.export_pptx(deck, {}))).slides[0]
    assert slide.notes_slide.notes_text_frame.text == "note!"
    assert [sh.text_frame.text for sh in slide.shapes if sh.has_text_frame] == ["ab"]
