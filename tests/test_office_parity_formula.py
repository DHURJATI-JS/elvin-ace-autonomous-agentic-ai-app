"""NEURONYX parity of the spreadsheet engine (app/services/office/formula.py and its JS twin formula.js):
references to other sheets (Sheet2!A1, 'My sheet'!B2:B9), VLOOKUP / HLOOKUP / INDEX / MATCH, workbook-wide
recalculation (cycles across sheets), and insert / delete rewriting that follows sheet-qualified references on every
sheet (=SUM(Sales!B2:B9) -> B2:B10, #REF! when deleted), sheet rename / delete, floating objects moving with rows and
columns - plus a node.js run that checks the JS twin computes exactly the same."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest

from app.services.office import formula as fx
from app.services.office.formula import Err

ROOT = Path(__file__).resolve().parents[1]
JS_ENGINE = ROOT / "app" / "static" / "js" / "office" / "formula.js"


def code(v):
    return v.code if isinstance(v, Err) else None


def book() -> dict:
    return {"type": "esheet", "v": 1, "title": "Shop", "active": 0, "sheets": [
        {"id": "s1", "name": "Sales", "rows": 50, "cols": 10, "cells": {
            "A1": {"v": "Item"}, "B1": {"v": "Q1"}, "C1": {"v": "Q2"},
            "A2": {"v": "pen"}, "B2": {"v": 3}, "C2": {"v": 4},
            "A3": {"v": "ink"}, "B3": {"v": 5}, "C3": {"v": 6},
            "A4": {"v": "pad"}, "B4": {"v": 7}, "C4": {"v": 8},
            "B12": {"f": "=SUM(B2:B4)"}, "D2": {"f": "=Summary!B1*2"}}},
        {"id": "s2", "name": "Summary", "rows": 50, "cols": 10, "cells": {
            "A1": {"v": "Total"}, "B1": {"f": "=SUM(Sales!B2:B9)"},
            "B2": {"f": '=VLOOKUP("ink",Sales!A2:C4,3,FALSE)'},
            "B3": {"f": '=INDEX(Sales!A2:C4,MATCH("pad",Sales!A2:A4,0),2)'},
            "B4": {"f": "='Q3 plan'!A1+1"}, "B5": {"f": "=Nowhere!A1"}, "B6": {"f": "=Sales!$B$2+A9"},
            "A9": {"v": 10}}},
        {"id": "s3", "name": "Q3 plan", "rows": 10, "cols": 5, "cells": {"A1": {"v": 41}}},
    ]}


# --------------------------------------------------------------------------- references across sheets
def test_references_to_other_sheets_are_evaluated_with_the_workbook():
    sales, summary, plan = fx.evaluate_book(book())
    assert summary["B1"] == 15 and summary["B2"] == 6 and summary["B3"] == 7
    assert summary["B4"] == 42  # 'Q3 plan'!A1 (quoted name with a space)
    assert code(summary["B5"]) == "#REF!"  # a sheet that does not exist
    assert summary["B6"] == 13 and sales["D2"] == 30 and plan["A1"] == 41
    # without the workbook a reference to another sheet is #REF! (never a crash)
    alone = fx.evaluate_cells(book()["sheets"][1]["cells"])
    assert code(alone["B1"]) == "#REF!" and alone["A9"] == 10


def test_sheet_names_quote_and_parse():
    assert fx.quote_sheet("Sales") == "Sales" and fx.quote_sheet("Q3 plan") == "'Q3 plan'"
    assert fx.quote_sheet("It's") == "'It''s'" and fx.quote_sheet("A1") == "'A1'"
    assert fx.referenced_sheets("=SUM('It''s'!A1:B2)+Sales!C3+D4") == {"It's", "Sales"}
    assert fx.parse("=Sales!A1:B2") == ("range", 0, 0, 1, 1, "Sales")
    assert fx.parse("=Sales!A1:Sales!B2")[5] == "Sales"
    with pytest.raises(fx.FormulaSyntaxError):
        fx.parse("=Sales!A1:Other!B2")  # a range stays on one sheet
    with pytest.raises(fx.FormulaSyntaxError):
        fx.parse("='Sales'A1")


def test_cycles_across_sheets_are_circular():
    b = {"sheets": [{"name": "A", "cells": {"A1": {"f": "=B!A1+1"}}}, {"name": "B", "cells": {"A1": {"f": "=A!A1+1"}}},
                    {"name": "C", "cells": {"A1": {"f": "=A!A1*2"}, "A2": {"v": 3}}}]}
    a, b_vals, c = fx.evaluate_book(b)
    assert code(a["A1"]) == code(b_vals["A1"]) == code(c["A1"]) == "#CIRC!" and c["A2"] == 3


# --------------------------------------------------------------------------- lookups
LOOK = {"A1": {"v": "Item"}, "B1": {"v": "Price"}, "C1": {"v": "Stock"},
        "A2": {"v": "apple"}, "B2": {"v": 1.5}, "C2": {"v": 10},
        "A3": {"v": "banana"}, "B3": {"v": 0.5}, "C3": {"v": 0},
        "A4": {"v": "cherry"}, "B4": {"v": 4}, "C4": {"v": 25},
        "E1": {"v": 10}, "E2": {"v": 20}, "E3": {"v": 30}, "E4": {"v": 40},
        "G1": {"v": 90}, "G2": {"v": 60}, "G3": {"v": 30}}


@pytest.mark.parametrize(("formula", "expected"), [
    ('=VLOOKUP("banana",A2:C4,2,FALSE)', 0.5), ('=VLOOKUP("BANANA",A2:C4,3,0)', 0),
    ('=VLOOKUP("ch*",A2:C4,3,FALSE)', 25), ('=VLOOKUP("?pple",A2:C4,2,FALSE)', 1.5),
    ("=VLOOKUP(25,E1:E4,1)", 20), ("=VLOOKUP(40,E1:E4,1,TRUE)", 40), ("=VLOOKUP(99,E1:E4,1)", 40),
    ('=HLOOKUP("Stock",A1:C4,4,FALSE)', 25), ('=HLOOKUP("Price",A1:C4,2,FALSE)', 1.5),
    ("=INDEX(A2:C4,2,3)", 0), ("=INDEX(A2:C4,3,1)", "cherry"), ("=INDEX(E1:E4,3)", 30), ("=INDEX(A1:C1,2)", "Price"),
    ('=MATCH("cherry",A2:A4,0)', 3), ("=MATCH(35,E1:E4)", 3), ("=MATCH(35,E1:E4,1)", 3), ("=MATCH(30,G1:G3,-1)", 3),
    ("=MATCH(50,G1:G3,-1)", 2), ('=MATCH("Stock",A1:C1,0)', 3),
    ('=INDEX(B2:B4,MATCH("apple",A2:A4,0))*2', 3),
])
def test_lookup_functions(formula, expected):
    value = fx.evaluate_cells({**LOOK, "Z9": {"f": formula}})["Z9"]
    if isinstance(expected, str):
        assert value == expected, (formula, value)
    else:
        assert isinstance(value, float) and math.isclose(value, expected), (formula, value)


@pytest.mark.parametrize(("formula", "err"), [
    ('=VLOOKUP("kiwi",A2:C4,2,FALSE)', "#N/A"), ("=VLOOKUP(5,E1:E4,1)", "#N/A"),
    ('=VLOOKUP("apple",A2:C4,4,FALSE)', "#REF!"), ('=VLOOKUP("apple",A2:C4,0,FALSE)', "#VALUE!"),
    ('=VLOOKUP("apple",5,1)', "#VALUE!"), ("=INDEX(A2:C4,4,1)", "#REF!"),
    ("=INDEX(A2:C4,-1,1)", "#VALUE!"), ('=MATCH("x",A2:C4,0)', "#N/A"), ('=MATCH("kiwi",A2:A4,0)', "#N/A"),
    ("=VLOOKUP(1,Nowhere!A1:B2,2)", "#REF!"), ("=VLOOKUP(1/0,E1:E4,1)", "#DIV/0!"), ("=VLOOKUP(1,E1:E4)", "#VALUE!"),
])
def test_lookup_errors(formula, err):
    assert code(fx.evaluate_cells({**LOOK, "Z9": {"f": formula}})["Z9"]) == err, formula


def test_lookup_functions_are_supported_and_listed():
    assert {"VLOOKUP", "HLOOKUP", "INDEX", "MATCH"} <= fx.SUPPORTED_FUNCTIONS
    assert len(fx.SUPPORTED_FUNCTIONS) == 38


# --------------------------------------------------------------------------- rewriting with sheet-qualified references
@pytest.mark.parametrize(("formula", "target", "home", "expected"), [
    ("=SUM(B2:B9)", "Sales", "Sales", "=SUM(B2:B10)"),                       # own sheet, unqualified
    ("=SUM(Sales!B2:B9)", "Sales", "Summary", "=SUM(Sales!B2:B10)"),         # another sheet points here
    ("=SUM(B2:B9)", "Sales", "Summary", "=SUM(B2:B9)"),                      # Summary's own cells do not move
    ("=SUM('Q3 plan'!B2:B9)+Sales!B4", "Q3 plan", "Summary", "=SUM('Q3 plan'!B2:B10)+Sales!B4"),
    ("=sales!B4+SALES!$B$9", "Sales", "Summary", "=sales!B5+SALES!$B$10"),  # names compare case-insensitively
    ("=Sales!A1:Sales!B9", "Sales", "Summary", "=Sales!A1:Sales!B10"),
])
def test_shift_formula_follows_sheet_qualified_references(formula, target, home, expected):
    assert fx.shift_formula(formula, "row", 2, 1, target=target, home=home) == expected


def test_shift_formula_deleted_qualified_references_become_ref():
    assert fx.shift_formula("=SUM(Sales!B2:B9)+Sales!B3", "row", 1, -8, target="Sales", home="Summary") \
        == "=SUM(#REF!)+#REF!"
    assert fx.shift_formula("=Sales!C1+Other!C1", "col", 2, -1, target="Sales", home="Summary") == "=#REF!+Other!C1"
    # legacy call (no sheet names): only unqualified references move
    assert fx.shift_formula("=A3+Sales!A3", "row", 0, 1) == "=A4+Sales!A3"


def test_shift_book_rewrites_every_sheet_and_moves_floating_objects():
    b = book()
    b["sheets"][0]["elements"] = [{"id": "p1", "type": "shape", "shape": "rect", "x": 300, "y": 26 * 3, "w": 50,
                                   "h": 20},
                                  {"id": "p2", "type": "shape", "shape": "rect", "x": 10, "y": 0, "w": 50, "h": 20}]
    out = fx.shift_book(b, 0, "row", 2, 1)  # insert a row above row 3 of Sales
    sales, summary = out["sheets"][0], out["sheets"][1]
    assert sales["cells"]["B13"] == {"f": "=SUM(B2:B5)"} and sales["cells"]["D2"] == {"f": "=Summary!B1*2"}
    assert summary["cells"]["B1"] == {"f": "=SUM(Sales!B2:B10)"}
    assert summary["cells"]["B2"] == {"f": '=VLOOKUP("ink",Sales!A2:C5,3,FALSE)'}
    assert summary["cells"]["B6"] == {"f": "=Sales!$B$2+A9"}  # above the insert: unchanged
    assert [e["y"] for e in sales["elements"]] == [26 * 4, 0]  # the shape below the new row moves down
    values = fx.evaluate_book(out)
    assert values[1]["B1"] == 15 and values[1]["B2"] == 6  # the results did not change
    assert b["sheets"][1]["cells"]["B1"] == {"f": "=SUM(Sales!B2:B9)"}  # the input is untouched
    gone = fx.shift_book(b, 0, "row", 1, -3)  # delete rows 2-4 of Sales
    assert gone["sheets"][1]["cells"]["B1"] == {"f": "=SUM(Sales!B2:B6)"}
    assert gone["sheets"][1]["cells"]["B2"] == {"f": '=VLOOKUP("ink",#REF!,3,FALSE)'}
    cols = fx.shift_book(b, 0, "col", 0, 2)  # two columns before A on Sales
    assert cols["sheets"][1]["cells"]["B2"] == {"f": '=VLOOKUP("ink",Sales!C2:E4,3,FALSE)'}
    assert [e["x"] for e in cols["sheets"][0]["elements"]] == [300 + 2 * 104, 10 + 2 * 104]


def test_rename_and_delete_sheet_follow_in_formulas():
    b = book()
    fx.rename_sheet_in_book(b, "Sales", "Sales 2026")
    assert b["sheets"][1]["cells"]["B1"] == {"f": "=SUM('Sales 2026'!B2:B9)"}
    b["sheets"][0]["name"] = "Sales 2026"
    assert fx.evaluate_book(b)[1]["B1"] == 15
    fx.drop_sheet_in_book(b, "q3 PLAN")
    assert b["sheets"][1]["cells"]["B4"] == {"f": "=#REF!+1"}
    assert fx.translate_formula("='Q3 plan'!A1+Sales!$B$2", 1, 1) == "='Q3 plan'!B2+Sales!$B$2"


def test_sort_rows_can_use_values_computed_with_the_workbook():
    b = {"sheets": [{"name": "Data", "cells": {"A1": {"v": "Name"}, "B1": {"v": "Score"}, "A2": {"v": "x"},
                                               "B2": {"f": "=Ref!A1"}, "A3": {"v": "y"}, "B3": {"f": "=Ref!A2"}}},
                    {"name": "Ref", "cells": {"A1": {"v": 1}, "A2": {"v": 9}}}]}
    values = fx.evaluate_book(b)[0]
    out = fx.sort_rows(b["sheets"][0], 1, desc=True, values=values)
    assert out["cells"]["A2"] == {"v": "y"} and out["cells"]["B2"] == {"f": "=Ref!A1"}  # moved, translated


# --------------------------------------------------------------------------- JavaScript twin parity
def _node() -> str | None:
    bundled = ROOT / ".venv" / "Lib" / "site-packages" / "playwright" / "driver" / "node.exe"
    if bundled.is_file():
        return str(bundled)
    return shutil.which("node")


SHIFTS = [["=SUM(Sales!B2:B9)+B3", "row", 2, 1, "Sales", "Summary"], ["=SUM(B2:B9)", "row", 2, 1, "Sales", "Sales"],
          ["='Q3 plan'!A1:B3+Sales!A1", "col", 0, -1, "Q3 plan", "Summary"],
          ["=Sales!A1:Sales!B9", "row", 1, -9, "Sales", "Summary"], ["=A3+Sales!A3", "row", 0, 1, None, None]]


def test_js_engine_matches_python_on_workbooks_lookups_and_rewriting(tmp_path):
    node = _node()
    if node is None:
        pytest.skip("no node.js runtime available")
    lookups = {**LOOK}
    for n, (formula, _expected) in enumerate(test_lookup_functions.pytestmark[0].args[1]):  # type: ignore[attr-defined]
        lookups[f"Z{n + 1}"] = {"f": formula}
    for n, (formula, _err) in enumerate(test_lookup_errors.pytestmark[0].args[1]):  # type: ignore[attr-defined]
        lookups[f"Y{n + 1}"] = {"f": formula}
    data = {"book": book(), "lookups": lookups, "shifts": SHIFTS, "renames": [["=SUM(Sales!B2:B9)+Sales!A1:Sales!A2",
                                                                                "Sales", "Q1 data"]]}
    (tmp_path / "input.json").write_text(json.dumps(data), encoding="utf-8")
    harness = tmp_path / "parity.mjs"
    harness.write_text(
        f'import * as fx from "{JS_ENGINE.as_uri()}";\n'
        'import { readFileSync } from "node:fs";\n'
        "const input = JSON.parse(readFileSync(process.argv[2], 'utf8'));\n"
        "const plain = (vals) => Object.fromEntries(Object.entries(vals)\n"
        "  .map(([k, v]) => [k, fx.isErr(v) ? { err: v.code } : v]));\n"
        "const book = fx.evaluateBook(input.book).map(plain);\n"
        "const lookups = plain(fx.evaluateCells(input.lookups));\n"
        "const shifts = input.shifts.map(([f, a, at, n, target, home]) =>\n"
        "  fx.shiftFormula(f, a, at, n, { target, home }));\n"
        "const renames = input.renames.map(([f, o, n]) => fx.renameSheetRefs(f, o, n));\n"
        "const shifted = fx.shiftBook(input.book, 0, 'row', 2, 1).sheets.map((s) => s.cells);\n"
        "console.log(JSON.stringify({ book, lookups, shifts, renames, shifted }));\n", encoding="utf-8")
    proc = subprocess.run([node, str(harness), str(tmp_path / "input.json")], capture_output=True, text=True,  # noqa: S603
                          timeout=120, check=False)
    assert proc.returncode == 0, proc.stderr
    js = json.loads(proc.stdout)

    def same(py: dict, other: dict) -> None:
        for ref, value in py.items():
            got = other[ref]
            if isinstance(value, Err):
                assert got == {"err": value.code}, ref
            elif isinstance(value, (bool, str)) or value is None:
                assert got == value, (ref, value, got)
            else:
                assert isinstance(got, (int, float)) and math.isclose(value, got, rel_tol=1e-12), (ref, value, got)

    for py_vals, js_vals in zip(fx.evaluate_book(book()), js["book"], strict=True):
        same(py_vals, js_vals)
    same(fx.evaluate_cells(lookups), js["lookups"])
    assert js["shifts"] == [fx.shift_formula(f, a, at, n, target=t, home=h) for f, a, at, n, t, h in SHIFTS]
    assert js["renames"] == [fx.rename_sheet_refs("=SUM(Sales!B2:B9)+Sales!A1:Sales!A2", "Sales", "Q1 data")]
    assert js["shifted"] == [s["cells"] for s in fx.shift_book(book(), 0, "row", 2, 1)["sheets"]]
