"""Spreadsheet formula engine (app/services/office/formula.py) and its JavaScript twin (static/js/office/formula.js):
grammar and precedence, functions, ranges and references, recalculation, error values, circular references, long
dependency chains, row/column insert/delete rewriting (#REF!), translation, sorting, input parsing and display."""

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


def ev(cells: dict) -> dict:
    return fx.evaluate_cells(cells)


def one(formula: str, extra: dict | None = None):
    return ev({**(extra or {}), "Z99": {"f": formula}})["Z99"]


def code(value) -> str | None:
    return value.code if isinstance(value, Err) else None


# --------------------------------------------------------------------------- grammar & precedence
@pytest.mark.parametrize(("formula", "expected"), [
    ("=1+2*3", 7), ("=(1+2)*3", 9), ("=-2^2", 4), ("=2^-1", 0.5), ("=2^3^2", 64), ("=7-2-1", 4),
    ("=50%", 0.5), ("=10%*200", 20), ("=1/4", 0.25), ("=+5", 5), ("=--3", 3), ("=3*-2", -6),
    ('="a"&"b"&1', "ab1"), ('=1&2.5', "12.5"), ("=1=1", True), ('="A"="a"', True), ('=1<"a"', True),
    ('=TRUE>"z"', True), ("=2<>2", False), ("=3>=3", True), ("=TRUE+1", 2), ('="5"*2', 10), ("=.5+.25", 0.75),
    ("=1e3+1", 1001), ('="He said ""hi"""', 'He said "hi"'), ("=SUM(1;2;3)", 6),
])
def test_arithmetic_precedence_and_operators(formula, expected):
    value = one(formula)
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        assert isinstance(value, float) and math.isclose(value, expected), (formula, value)
    else:
        assert value == expected, (formula, value)


# --------------------------------------------------------------------------- functions
DATA = {"A1": {"v": 10}, "A2": {"v": 20}, "A3": {"v": 30}, "A4": {"v": "text"}, "A5": {"v": True},
        "B1": {"v": "north"}, "B2": {"v": "south"}, "B3": {"v": "north"}, "C1": {"v": 2}, "C2": {"v": 4},
        "C3": {"v": 4}, "C4": {"v": 4}, "C5": {"v": 5}, "C6": {"v": 5}, "C7": {"v": 7}, "C8": {"v": 9}}


@pytest.mark.parametrize(("formula", "expected"), [
    ("=SUM(A1:A5)", 60), ("=SUM(A1,A2,5)", 35), ("=AVERAGE(A1:A3)", 20), ("=MIN(A1:A3)", 10), ("=MAX(A1:A3)", 30),
    ("=COUNT(A1:A5)", 3), ("=COUNTA(A1:A5)", 5), ("=COUNT(1,\"2\",\"x\",TRUE)", 3), ("=PRODUCT(A1:A2)", 200),
    ("=MEDIAN(1,3,2,4)", 2.5), ("=MEDIAN(C1:C8)", 4.5), ("=IF(A1>5,\"big\",\"small\")", "big"),
    ("=IF(A1>50,\"big\",\"small\")", "small"), ("=IF(0,1)", False), ("=IFERROR(1/0,\"oops\")", "oops"),
    ("=IFERROR(4,\"oops\")", 4), ("=ROUND(1.005,2)", 1.01), ("=ROUND(-2.5,0)", -3), ("=ROUND(1234.5678,-2)", 1200),
    ("=ROUNDUP(1.21,1)", 1.3), ("=ROUNDDOWN(1.29,1)", 1.2), ("=INT(-1.5)", -2), ("=MOD(-3,2)", 1), ("=MOD(7,3)", 1),
    ("=ABS(-4)", 4), ("=SQRT(16)", 4), ("=POWER(2,10)", 1024), ("=PI()", math.pi),
    ("=COUNTIF(A1:A3,\">15\")", 2), ("=COUNTIF(B1:B3,\"north\")", 2), ("=COUNTIF(B1:B3,\"n*\")", 2),
    ("=COUNTIF(B1:B3,\"<>north\")", 1), ("=SUMIF(B1:B3,\"north\",A1:A3)", 40), ("=SUMIF(A1:A3,\">10\")", 50),
    ("=AVERAGEIF(B1:B3,\"north\",A1:A3)", 20), ("=AND(TRUE,1)", True), ("=OR(FALSE,0)", False), ("=NOT(FALSE)", True),
    ("=CONCAT(\"a\",B1,1)", "anorth1"), ("=CONCATENATE(\"x\",\"y\")", "xy"), ("=LEN(\"hello\")", 5),
    ("=UPPER(\"abc\")", "ABC"), ("=LOWER(\"ABC\")", "abc"), ("=TRIM(\"  a   b  \")", "a b"),
    ("=LEFT(\"hello\",2)", "he"), ("=RIGHT(\"hello\",3)", "llo"), ("=LEFT(\"hello\")", "h"),
])
def test_functions(formula, expected):
    value = one(formula, DATA)
    if isinstance(expected, (str, bool)):
        assert value == expected, (formula, value)
    else:
        assert isinstance(value, float) and math.isclose(value, expected, rel_tol=1e-12), (formula, value)


def test_stdev_sample():
    value = one("=STDEV(C1:C8)", DATA)
    assert math.isclose(value, 2.1380899352993947, rel_tol=1e-12)


# --------------------------------------------------------------------------- references & recalculation
def test_ranges_cross_references_and_recalculation():
    cells = {"A1": {"v": 1}, "A2": {"v": 2}, "A3": {"v": "label"}, "B1": {"f": "=SUM(A1:A3)"},
             "C1": {"f": "=B1*10"}, "D1": {"f": "=C1+A2+E9"}, "E1": {"f": "=$A$1+A$2"}}
    values = ev(cells)
    assert values["B1"] == 3 and values["C1"] == 30 and values["D1"] == 32 and values["E1"] == 3
    cells["A1"] = {"v": 5}  # change -> recalculated everywhere it matters
    values = ev(cells)
    assert values["B1"] == 7 and values["C1"] == 70 and values["D1"] == 72
    assert ev({"A1": {"f": "=Q7"}})["A1"] == 0  # a reference to an empty cell is 0


def test_error_values():
    assert code(one("=1/0")) == "#DIV/0!"
    assert code(one("=FOO(1)")) == "#NAME?"
    assert code(one("=unknown_name+1")) == "#NAME?"
    assert code(one('="abc"+1')) == "#VALUE!"
    assert code(one("=SUM(")) == "#ERROR!"
    assert code(one("=1+")) == "#ERROR!"
    assert code(one("=A1:B2")) == "#VALUE!"
    assert code(one("=SQRT(-1)")) == "#NUM!"
    assert code(one("=#REF!+1")) == "#REF!"
    assert code(one("=AVERAGE(Q1:Q5)")) == "#DIV/0!"
    values = ev({"A1": {"f": "=1/0"}, "A2": {"f": "=A1+1"}, "A3": {"f": "=SUM(A1:A2)"}, "A4": {"f": "=IFERROR(A2,0)"}})
    assert code(values["A2"]) == "#DIV/0!" and code(values["A3"]) == "#DIV/0!" and values["A4"] == 0


def test_circular_references_are_detected():
    calc = fx.Calc({"A1": {"f": "=B1+1"}, "B1": {"f": "=A1+1"}, "C1": {"f": "=C1"}, "D1": {"f": "=A1*2"},
                    "E1": {"v": 5}, "F1": {"f": "=E1*2"}, "G1": {"f": "=SUM(G2:G3)"}, "G2": {"v": 1},
                    "G3": {"f": "=G1"}})
    values = calc.compute()
    assert code(values["A1"]) == code(values["B1"]) == code(values["C1"]) == "#CIRC!"
    assert code(values["D1"]) == "#CIRC!"  # downstream of a cycle gets the error value
    assert code(values["G1"]) == "#CIRC!" and code(values["G3"]) == "#CIRC!"  # a range that includes its own formula
    assert values["F1"] == 10
    assert calc.circular == {"A1", "B1", "C1", "G1", "G3"}


def test_long_dependency_chain_does_not_overflow():
    cells = {"A1": {"v": 1}}
    for r in range(2, 5001):
        cells[f"A{r}"] = {"f": f"=A{r - 1}+1"}
    assert ev(cells)["A5000"] == 5000


# --------------------------------------------------------------------------- insert / delete rewriting
@pytest.mark.parametrize(("formula", "axis", "at", "count", "expected"), [
    ("=SUM(A2:A5)", "row", 1, 1, "=SUM(A3:A6)"),      # insert at the range start: shifts
    ("=SUM(A2:A5)", "row", 2, 1, "=SUM(A2:A6)"),      # insert inside: grows
    ("=SUM(A2:A5)", "row", 5, 1, "=SUM(A2:A5)"),      # insert after: unchanged
    ("=A3+$B$4+B$5", "row", 0, 2, "=A5+$B$6+B$7"),    # absolute markers move too
    ("=SUM(A2:A5)+B3*$C$4", "row", 2, -1, "=SUM(A2:A4)+#REF!*$C$3"),  # deleted single ref -> #REF!
    ("=SUM(A2:A5)", "row", 1, -1, "=SUM(A2:A4)"),     # delete the first row of a range: shrinks
    ("=SUM(A2:A5)+B3", "row", 1, -4, "=SUM(#REF!)+#REF!"),  # range deleted entirely
    ("=A1+B1+C1", "col", 1, -1, "=A1+#REF!+B1"),
    ("=SUM(A1:D1)", "col", 1, 2, "=SUM(A1:F1)"),
    ("=SUM(B1:C1)", "col", 1, -2, "=SUM(#REF!)"),
    ('="A1"&A1', "row", 0, 1, '="A1"&A2'),            # text inside strings is never rewritten
])
def test_shift_formula(formula, axis, at, count, expected):
    assert fx.shift_formula(formula, axis, at, count) == expected


def test_shift_sheet_moves_cells_and_adjusts_charts_cf_widths_filter_freeze():
    sheet = {"id": "s1", "name": "S", "rows": 20, "cols": 6, "freeze": 1,
             "cells": {"A1": {"v": "Item", "b": True}, "B1": {"v": "Q1"}, "C1": {"v": "Q2"}, "A2": {"v": "x"},
                       "B2": {"v": 1}, "C2": {"v": 2}, "D2": {"f": "=B2+C2"}, "D3": {"f": "=SUM(C2:C2)"}},
             "colw": {"A": 120, "B": 90, "C": 80}, "filter": {"col": "C", "op": "gt", "q": "1"},
             "charts": [{"id": "c1", "type": "bar", "range": "A1:C2"}, {"id": "c2", "type": "pie", "range": "B1:B2"}],
             "cf": [{"range": "B2:C2", "type": "scale"}, {"range": "B2:B2", "type": "bars"}]}
    out = fx.shift_sheet(sheet, "col", 1, -1)  # delete column B
    assert out["cols"] == 5
    assert out["cells"]["B1"] == {"v": "Q2"} and out["cells"]["C2"]["f"] == "=#REF!+B2"
    assert out["cells"]["C3"]["f"] == "=SUM(B2:B2)"
    assert out["colw"] == {"A": 120, "B": 80} and out["filter"]["col"] == "B"
    assert [c["range"] for c in out["charts"]] == ["A1:B2"]  # the pie on column B is gone
    assert [c["range"] for c in out["cf"]] == ["B2:B2"]
    assert sheet["cells"]["B1"] == {"v": "Q1"}  # the input is not modified
    grown = fx.shift_sheet(sheet, "row", 0, 2)  # insert two rows at the top (inside the frozen header)
    assert grown["freeze"] == 3 and grown["rows"] == 22 and grown["cells"]["A3"]["v"] == "Item"
    assert grown["cells"]["D4"]["f"] == "=B4+C4" and grown["charts"][0]["range"] == "A3:C4"
    shrunk = fx.shift_sheet(sheet, "row", 1, -1)  # delete row 2
    assert "A2" not in shrunk["cells"] and shrunk["cells"]["D2"]["f"] == "=SUM(#REF!)"


@pytest.mark.parametrize(("formula", "dc", "dr", "expected"), [
    ("=A1+$B$1+B$2+$C3", 1, 3, "=B4+$B$1+C$2+$C6"),
    ("=SUM(A1:B2)", 0, 1, "=SUM(A2:B3)"),
    ("=A1", -1, 0, "=#REF!"),
    ("=SUM(A1:B2)", 0, -1, "=SUM(#REF!)"),
])
def test_translate_formula(formula, dc, dr, expected):
    assert fx.translate_formula(formula, dc, dr) == expected


def test_sort_rows_moves_formulas_with_their_rows():
    sheet = {"cells": {"A1": {"v": "Name"}, "B1": {"v": "Score"}, "C1": {"v": "Double"},
                       "A2": {"v": "ann"}, "B2": {"v": 3}, "C2": {"f": "=B2*2"},
                       "A3": {"v": "bob"}, "B3": {"v": 9}, "C3": {"f": "=B3*2"},
                       "A4": {"v": "cy"}, "B4": {"f": "=1+5"}, "C4": {"f": "=B4*2"}}}
    out = fx.sort_rows(sheet, 1, desc=True)
    values = fx.evaluate_cells(out["cells"])
    assert [values[f"A{r}"] for r in (2, 3, 4)] == ["bob", "cy", "ann"]
    assert [values[f"C{r}"] for r in (2, 3, 4)] == [18, 12, 6]
    assert out["cells"]["C2"]["f"] == "=B2*2" and out["cells"]["A1"] == {"v": "Name"}


# --------------------------------------------------------------------------- input & display
def test_parse_input_and_display_value():
    assert fx.parse_input("12%") == (0.12, "percent")
    assert fx.parse_input("$1,200.50") == (1200.5, "currency")
    value, fmt = fx.parse_input("2026-12-16")
    assert fmt == "date" and fx.display_value(value, "date") == "2026-12-16"
    assert fx.parse_input("TRUE") == (True, None)
    assert fx.parse_input("abc") == ("abc", None)
    assert fx.parse_input("  ") == (None, None)
    assert fx.parse_input("2026-02-30") == ("2026-02-30", None)
    assert fx.display_value(1234.5, "currency") == "$1,234.50"
    assert fx.display_value(-5, "currency") == "-$5.00"
    assert fx.display_value(0.125, "percent") == "12.50%"
    assert fx.display_value(2.5, "integer") == "3"
    assert fx.display_value(1234567.891, "number") == "1,234,567.89"
    assert fx.display_value(0.1 + 0.2) == "0.3"
    assert fx.display_value(Err("#N/A")) == "#N/A" and fx.display_value(True) == "TRUE" and fx.display_value(None) == ""


def test_refs_ranges_and_columns():
    assert fx.col_to_index("A") == 0 and fx.col_to_index("Z") == 25 and fx.col_to_index("AA") == 26
    assert fx.index_to_col(0) == "A" and fx.index_to_col(27) == "AB" and fx.index_to_col(16383) == "XFD"
    assert fx.parse_ref("$C$12") == (2, 11) and fx.parse_range("C3:A1") == (0, 0, 2, 2)
    with pytest.raises(ValueError):
        fx.parse_ref("A0")
    assert fx.referenced_functions("=SUM(A1)+if(1,2,3)") == {"SUM", "IF"}


# --------------------------------------------------------------------------- JavaScript twin parity
def _node() -> str | None:
    bundled = ROOT / ".venv" / "Lib" / "site-packages" / "playwright" / "driver" / "node.exe"
    if bundled.is_file():
        return str(bundled)
    return shutil.which("node")


PARITY_CELLS = {
    "A1": {"v": 10}, "A2": {"v": 20}, "A3": {"v": 30.5}, "A4": {"v": "text"}, "A5": {"v": True}, "A6": {"v": "1,200"},
    "B1": {"v": "north"}, "B2": {"v": "south"}, "B3": {"v": "north"},
    "C1": {"f": "=SUM(A1:A5)"}, "C2": {"f": "=AVERAGE(A1:A3)*2"}, "C3": {"f": "=-2^2+2^3^2"}, "C4": {"f": "=50%*A2"},
    "C5": {"f": '=A1&"x"&A3'}, "C6": {"f": "=ROUND(1.005,2)+ROUNDUP(1.21,1)+ROUNDDOWN(-1.29,1)"},
    "C7": {"f": '=COUNTIF(B1:B3,"north")+SUMIF(B1:B3,"n*",A1:A3)'}, "C8": {"f": "=AVERAGEIF(A1:A3,\">15\")"},
    "C9": {"f": "=MEDIAN(A1:A3)+STDEV(A1:A3)"}, "C10": {"f": "=IF(A1>5,\"big\",\"small\")"},
    "C11": {"f": "=IFERROR(1/0,-1)"}, "C12": {"f": "=1/0"}, "C13": {"f": "=FOO(1)"}, "C14": {"f": '="a"+1'},
    "C15": {"f": "=SUM("}, "C16": {"f": "=D1+1"}, "D1": {"f": "=C16+1"}, "C17": {"f": "=MOD(-7,3)+INT(-2.5)"},
    "C18": {"f": '=LEN(TRIM("  a  b "))&UPPER(LEFT("hey",2))&LOWER(RIGHT("ABC",1))'}, "C19": {"f": "=A6*2"},
    "C20": {"f": "=AND(A5,A1>1)+OR(FALSE,A1<0)*1"}, "C21": {"f": "=PRODUCT(A1:A2)/COUNT(A1:A6)+COUNTA(A1:B3)"},
    "C22": {"f": "=MAX(A1:A3)-MIN(A1:A3)+ABS(-3)+SQRT(81)+POWER(2,5)"}, "C23": {"f": "=TRUE+\"5\"*2"},
    "C24": {"f": '=CONCATENATE("x",1.5,TRUE)'}, "C25": {"f": "=1=1"}, "C26": {"f": '="A"<"b"'},
}
PARITY_SHIFTS = [["=SUM(A2:A5)+B3*$C$4", "row", 2, -1], ["=SUM(A2:A5)", "row", 2, 3], ["=A1+B1+C1", "col", 1, -1],
                 ["=SUM(B1:C1)", "col", 1, -2], ['="A1"&A1', "row", 0, 1]]
PARITY_TRANSLATES = [["=A1+$B$1+B$2+$C3", 1, 3], ["=SUM(A1:B2)", 0, -1], ["=A1", -1, 0]]
PARITY_FORMATS = [[1234.5, "currency"], [-5, "currency"], [0.125, "percent"], [2.5, "integer"],
                  [1234567.891, "number"], [0.30000000000000004, "general"], [46372, "date"], [12, "text"],
                  [1234.5678, "general"]]


def test_js_engine_matches_python(tmp_path):
    node = _node()
    if node is None:
        pytest.skip("no node.js runtime available")
    harness = tmp_path / "parity.mjs"
    harness.write_text(
        f'import {{ evaluateCells, shiftFormula, translateFormula, formatValue, isErr }} from "{JS_ENGINE.as_uri()}";\n'
        'import { readFileSync } from "node:fs";\n'
        "const input = JSON.parse(readFileSync(process.argv[2], 'utf8'));\n"
        "const values = {};\n"
        "for (const [k, v] of Object.entries(evaluateCells(input.cells))) values[k] = isErr(v) ? { err: v.code } : v;\n"
        "const shifts = input.shifts.map(([f, a, at, n]) => shiftFormula(f, a, at, n));\n"
        "const translates = input.translates.map(([f, dc, dr]) => translateFormula(f, dc, dr));\n"
        "const formats = input.formats.map(([v, fmt]) => formatValue(v, fmt));\n"
        "console.log(JSON.stringify({ values, shifts, translates, formats }));\n", encoding="utf-8")
    data = tmp_path / "input.json"
    data.write_text(json.dumps({"cells": PARITY_CELLS, "shifts": PARITY_SHIFTS, "translates": PARITY_TRANSLATES,
                                "formats": PARITY_FORMATS}), encoding="utf-8")
    proc = subprocess.run([node, str(harness), str(data)], capture_output=True, text=True,  # noqa: S603
                          timeout=120, check=False)
    assert proc.returncode == 0, proc.stderr
    js = json.loads(proc.stdout)
    py = fx.evaluate_cells(PARITY_CELLS)
    for ref, value in py.items():
        other = js["values"][ref]
        if isinstance(value, Err):
            assert other == {"err": value.code}, ref
        elif isinstance(value, (bool, str)) or value is None:
            assert other == value, (ref, value, other)
        else:
            assert isinstance(other, (int, float)) and math.isclose(value, other, rel_tol=1e-12, abs_tol=1e-12), (
                ref, value, other)
    assert js["shifts"] == [fx.shift_formula(f, a, at, n) for f, a, at, n in PARITY_SHIFTS]
    assert js["translates"] == [fx.translate_formula(f, dc, dr) for f, dc, dr in PARITY_TRANSLATES]
    assert js["formats"] == [fx.display_value(v, fmt) for v, fmt in PARITY_FORMATS]
