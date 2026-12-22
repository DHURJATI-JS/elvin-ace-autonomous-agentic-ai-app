"""Spreadsheet formula engine - the Python twin of ``static/js/office/formula.js`` (same grammar & semantics).

* Grammar (Excel-like): numbers, "strings", TRUE/FALSE, cell refs (A1, $B$2), ranges (A1:C9), references to other
  sheets (``Sheet2!A1``, ``Sheet2!B2:B9``, ``'My sheet'!A1``; quotes inside a quoted name are doubled), functions,
  ``+ - * / ^ & % = <> < > <= >=`` and parentheses. Precedence: comparison < ``&`` < ``+ -`` < ``* /`` < ``^``
  < ``%`` < unary minus (so ``-2^2 = 4`` like Excel).
* Recalculation: one dependency graph over the formula cells of every sheet of a workbook (:class:`Book`),
  strongly connected components (iterative Tarjan) give the evaluation order; every member of a cycle evaluates to
  ``#CIRC!`` (circular reference, also across sheets). No recursion over chains, so long dependency chains never
  overflow the stack. A reference to a sheet that does not exist is ``#REF!``.
* Errors are values (``Err``) that propagate: ``#DIV/0! #REF! #NAME? #VALUE! #CIRC! #N/A #NUM! #ERROR!``.
* Lookups: VLOOKUP / HLOOKUP (exact or approximate), INDEX and MATCH (1 / 0 / -1), with Excel's wildcards for exact
  text matches.
* :func:`shift_formula` rewrites references when rows/columns are inserted or deleted (deleted refs -> ``#REF!``,
  ranges grow/shrink) - only references that point at the changed sheet move, on every sheet (:func:`shift_book`);
  :func:`translate_formula` moves relative references (copy, fill, sort); :func:`rename_sheet_refs` /
  :func:`drop_sheet_refs` follow a renamed / deleted sheet.
"""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation
from typing import Any

MAX_ROWS = 1_048_576
MAX_COLS = 16_384


@dataclass(frozen=True)
class Err:
    code: str

    def __str__(self) -> str:
        return self.code


E_DIV0 = Err("#DIV/0!")
E_REF = Err("#REF!")
E_NAME = Err("#NAME?")
E_VALUE = Err("#VALUE!")
E_CIRC = Err("#CIRC!")
E_NA = Err("#N/A")
E_NUM = Err("#NUM!")
E_ERROR = Err("#ERROR!")
ERRORS = {e.code: e for e in (E_DIV0, E_REF, E_NAME, E_VALUE, E_CIRC, E_NA, E_NUM, E_ERROR, Err("#NULL!"))}


class FormulaSyntaxError(ValueError):
    pass


# --------------------------------------------------------------------------- references
def col_to_index(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        if not "A" <= ch <= "Z":
            raise ValueError(f"bad column {letters!r}")
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def index_to_col(index: int) -> str:
    if index < 0:
        raise ValueError("negative column")
    out = ""
    n = index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


_REF_FULL = re.compile(r"^\$?([A-Za-z]{1,3})\$?([0-9]{1,7})$")


def parse_ref(text: str) -> tuple[int, int]:
    """``"B3"`` -> ``(1, 2)`` (0-based column, row)."""
    m = _REF_FULL.match(text.strip())
    if not m or int(m.group(2)) < 1:
        raise ValueError(f"bad reference {text!r}")
    return col_to_index(m.group(1)), int(m.group(2)) - 1


def ref_str(col: int, row: int) -> str:
    return f"{index_to_col(col)}{row + 1}"


def parse_range(text: str) -> tuple[int, int, int, int]:
    """``"A1:C9"`` (or a single ref) -> normalised ``(c1, r1, c2, r2)``."""
    parts = text.split(":")
    if len(parts) == 1:
        c, r = parse_ref(parts[0])
        return c, r, c, r
    if len(parts) != 2:
        raise ValueError(f"bad range {text!r}")
    c1, r1 = parse_ref(parts[0])
    c2, r2 = parse_ref(parts[1])
    return min(c1, c2), min(r1, r2), max(c1, c2), max(r1, r2)


def range_str(c1: int, r1: int, c2: int, r2: int) -> str:
    a = ref_str(c1, r1)
    return a if (c1, r1) == (c2, r2) else f"{a}:{ref_str(c2, r2)}"


_BARE_SHEET = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_REF_LIKE = re.compile(r"^[A-Za-z]{1,3}[0-9]+$")


def quote_sheet(name: str) -> str:
    """A sheet name as it is written in a formula: ``Sheet2`` or ``'My sheet'`` (quotes doubled)."""
    if _BARE_SHEET.match(name) and not _REF_LIKE.match(name):
        return name
    return "'" + name.replace("'", "''") + "'"


def same_sheet(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and a.strip().lower() == b.strip().lower()


# --------------------------------------------------------------------------- tokenizer
@dataclass
class Tok:
    kind: str  # num str bool ref err func name op lp rp sep colon
    value: Any  # ref: (col, row, abs_col, abs_row, sheet | None, prefix text such as "Sheet2!" or "")
    start: int
    end: int


_T_REF = re.compile(r"(\$?)([A-Za-z]{1,3})(\$?)([0-9]{1,7})(?![A-Za-z0-9_.(])")
_T_SHEET = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*!")
_T_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
_T_NUM = re.compile(r"(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_T_ERR = re.compile(r"#(?:DIV/0!|REF!|NAME\?|VALUE!|N/A|NUM!|CIRC!|ERROR!|NULL!)")


def _sheet_ref(s: str, start: int, pos: int, sheet: str) -> Tok:
    """The cell reference after ``Sheet!`` (``pos`` = index after the ``!``)."""
    m = _T_REF.match(s, pos)
    if not m or int(m.group(4)) < 1:
        raise FormulaSyntaxError(f"expected a cell reference after the sheet name at {pos}")
    if not sheet.strip():
        raise FormulaSyntaxError("empty sheet name")
    value = (col_to_index(m.group(2)), int(m.group(4)) - 1, bool(m.group(1)), bool(m.group(3)), sheet, s[start:pos])
    return Tok("ref", value, start, m.end())


def tokenize(formula: str) -> list[Tok]:
    """Tokens of a formula (with or without the leading ``=``). Raises FormulaSyntaxError."""
    s = formula
    i = 1 if s.startswith("=") else 0
    out: list[Tok] = []
    n = len(s)
    while i < n:
        ch = s[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "'":  # 'Sheet name'!A1
            j = i + 1
            buf = []
            while True:
                if j >= n:
                    raise FormulaSyntaxError("unterminated sheet name")
                if s[j] == "'":
                    if j + 1 < n and s[j + 1] == "'":
                        buf.append("'")
                        j += 2
                        continue
                    break
                buf.append(s[j])
                j += 1
            if j + 1 >= n or s[j + 1] != "!":
                raise FormulaSyntaxError(f"expected '!' after the sheet name at {j + 1}")
            tok = _sheet_ref(s, i, j + 2, "".join(buf))
            out.append(tok)
            i = tok.end
            continue
        if ch == '"':
            j = i + 1
            buf = []
            while True:
                if j >= n:
                    raise FormulaSyntaxError("unterminated string")
                if s[j] == '"':
                    if j + 1 < n and s[j + 1] == '"':
                        buf.append('"')
                        j += 2
                        continue
                    break
                buf.append(s[j])
                j += 1
            out.append(Tok("str", "".join(buf), i, j + 1))
            i = j + 1
            continue
        if ch == "#":
            m = _T_ERR.match(s, i)
            if not m:
                raise FormulaSyntaxError(f"unexpected '#' at {i}")
            out.append(Tok("err", m.group(0), i, m.end()))
            i = m.end()
            continue
        if ch.isdigit() or (ch == "." and i + 1 < n and s[i + 1].isdigit()):
            m = _T_NUM.match(s, i)
            assert m is not None
            out.append(Tok("num", float(m.group(0)), i, m.end()))
            i = m.end()
            continue
        if ch == "$" or ch.isalpha() or ch == "_":
            sm = _T_SHEET.match(s, i) if ch != "$" else None
            if sm:  # Sheet2!A1
                tok = _sheet_ref(s, i, sm.end(), sm.group(0)[:-1])
                out.append(tok)
                i = tok.end
                continue
            m = _T_REF.match(s, i)
            if m:
                col = col_to_index(m.group(2))
                row = int(m.group(4)) - 1
                if row >= 0:
                    out.append(Tok("ref", (col, row, bool(m.group(1)), bool(m.group(3)), None, ""), i, m.end()))
                    i = m.end()
                    continue
            m = _T_IDENT.match(s, i)
            if not m:
                raise FormulaSyntaxError(f"unexpected '{ch}' at {i}")
            word = m.group(0)
            j = m.end()
            k = j
            while k < n and s[k] in " \t":
                k += 1
            if k < n and s[k] == "(":
                out.append(Tok("func", word.upper(), i, j))
            elif word.upper() in ("TRUE", "FALSE"):
                out.append(Tok("bool", word.upper() == "TRUE", i, j))
            else:
                out.append(Tok("name", word, i, j))
            i = j
            continue
        two = s[i:i + 2]
        if two in ("<>", "<=", ">="):
            out.append(Tok("op", two, i, i + 2))
            i += 2
            continue
        if ch in "+-*/^&=<>%":
            out.append(Tok("op", ch, i, i + 1))
            i += 1
            continue
        if ch == "(":
            out.append(Tok("lp", ch, i, i + 1))
        elif ch == ")":
            out.append(Tok("rp", ch, i, i + 1))
        elif ch in ",;":
            out.append(Tok("sep", ch, i, i + 1))
        elif ch == ":":
            out.append(Tok("colon", ch, i, i + 1))
        else:
            raise FormulaSyntaxError(f"unexpected '{ch}' at {i}")
        i += 1
    return out


# --------------------------------------------------------------------------- parser
class _Parser:
    def __init__(self, tokens: list[Tok]) -> None:
        self.t = tokens
        self.i = 0

    def peek(self) -> Tok | None:
        return self.t[self.i] if self.i < len(self.t) else None

    def take(self) -> Tok:
        tok = self.peek()
        if tok is None:
            raise FormulaSyntaxError("unexpected end of formula")
        self.i += 1
        return tok

    def is_op(self, *ops: str) -> bool:
        tok = self.peek()
        return tok is not None and tok.kind == "op" and tok.value in ops

    def parse(self) -> tuple:
        if not self.t:
            raise FormulaSyntaxError("empty formula")
        node = self.comparison()
        if self.peek() is not None:
            raise FormulaSyntaxError(f"unexpected '{self.peek().value}'")  # type: ignore[union-attr]
        return node

    def comparison(self) -> tuple:
        node = self.concat()
        while self.is_op("=", "<>", "<", ">", "<=", ">="):
            op = self.take().value
            node = ("bin", op, node, self.concat())
        return node

    def concat(self) -> tuple:
        node = self.additive()
        while self.is_op("&"):
            self.take()
            node = ("bin", "&", node, self.additive())
        return node

    def additive(self) -> tuple:
        node = self.term()
        while self.is_op("+", "-"):
            op = self.take().value
            node = ("bin", op, node, self.term())
        return node

    def term(self) -> tuple:
        node = self.power()
        while self.is_op("*", "/"):
            op = self.take().value
            node = ("bin", op, node, self.power())
        return node

    def power(self) -> tuple:
        node = self.unary()
        while self.is_op("^"):
            self.take()
            node = ("bin", "^", node, self.unary())
        return node

    def unary(self) -> tuple:
        if self.is_op("-"):
            self.take()
            return ("neg", self.unary())
        if self.is_op("+"):
            self.take()
            return self.unary()
        return self.postfix()

    def postfix(self) -> tuple:
        node = self.primary()
        while self.is_op("%"):
            self.take()
            node = ("pct", node)
        return node

    def primary(self) -> tuple:
        tok = self.take()
        if tok.kind == "num":
            return ("num", tok.value)
        if tok.kind == "str":
            return ("str", tok.value)
        if tok.kind == "bool":
            return ("bool", tok.value)
        if tok.kind == "err":
            return ("err", tok.value)
        if tok.kind == "name":
            return ("name", tok.value)
        if tok.kind == "ref":
            sheet = tok.value[4]
            nxt = self.peek()
            if nxt is not None and nxt.kind == "colon":
                self.take()
                end = self.take()
                if end.kind != "ref":
                    raise FormulaSyntaxError("bad range")
                if end.value[4] is not None and not same_sheet(end.value[4], sheet):
                    raise FormulaSyntaxError("a range must stay on one sheet")
                c1, r1 = tok.value[0], tok.value[1]
                c2, r2 = end.value[0], end.value[1]
                return ("range", min(c1, c2), min(r1, r2), max(c1, c2), max(r1, r2), sheet)
            return ("ref", tok.value[0], tok.value[1], sheet)
        if tok.kind == "func":
            lp = self.take()
            if lp.kind != "lp":
                raise FormulaSyntaxError("expected '('")
            args: list[tuple] = []
            nxt = self.peek()
            if nxt is not None and nxt.kind == "rp":
                self.take()
                return ("func", tok.value, args)
            while True:
                nxt = self.peek()
                if nxt is not None and nxt.kind in ("sep", "rp"):
                    args.append(("blank",))  # empty argument, e.g. IF(A1,,2)
                else:
                    args.append(self.comparison())
                sep = self.take()
                if sep.kind == "rp":
                    break
                if sep.kind != "sep":
                    raise FormulaSyntaxError("expected ',' or ')'")
            return ("func", tok.value, args)
        if tok.kind == "lp":
            node = self.comparison()
            rp = self.take()
            if rp.kind != "rp":
                raise FormulaSyntaxError("expected ')'")
            return node
        raise FormulaSyntaxError(f"unexpected '{tok.value}'")


def parse(formula: str) -> tuple:
    return _Parser(tokenize(formula)).parse()


def referenced_functions(formula: str) -> set[str]:
    try:
        return {t.value for t in tokenize(formula) if t.kind == "func"}
    except FormulaSyntaxError:
        return set()


def referenced_sheets(formula: str) -> set[str]:
    """Names of the other sheets a formula refers to (as written, e.g. ``{"Sales"}``)."""
    try:
        return {t.value[4] for t in tokenize(formula) if t.kind == "ref" and t.value[4] is not None}
    except FormulaSyntaxError:
        return set()


def _deps_of(node: tuple, out: list[tuple]) -> None:
    kind = node[0]
    if kind in ("ref", "range"):
        out.append(node)
    elif kind == "func":
        for a in node[2]:
            _deps_of(a, out)
    elif kind == "bin":
        _deps_of(node[2], out)
        _deps_of(node[3], out)
    elif kind in ("neg", "pct"):
        _deps_of(node[1], out)


# --------------------------------------------------------------------------- coercion helpers
_NUMERIC_TEXT = re.compile(r"^\s*([+-]?)\$?((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)"
                           r"(%?)\s*$")


def text_to_number(s: str) -> float | None:
    m = _NUMERIC_TEXT.match(s)
    if not m or not re.search(r"[0-9]", m.group(2)):
        return None
    try:
        v = float(m.group(2).replace(",", ""))
    except ValueError:
        return None
    if m.group(1) == "-":
        v = -v
    if m.group(3):
        v /= 100
    return v if math.isfinite(v) else None


def to_number(v: Any) -> float | Err:
    if isinstance(v, Err):
        return v
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    n = text_to_number(str(v))
    return E_VALUE if n is None else n


def number_text(v: float) -> str:
    """Number -> text the way the JS twin prints it (integers without '.0', shortest repr otherwise)."""
    if v == int(v) and abs(v) < 1e21:
        return str(int(v))
    out = repr(float(f"{v:.15g}"))
    return out.replace("e-0", "e-").replace("e+0", "e+")


def to_text(v: Any) -> str | Err:
    if isinstance(v, Err):
        return v
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return number_text(float(v))
    return str(v)


def to_bool(v: Any) -> bool | Err:
    if isinstance(v, Err):
        return v
    if v is None:
        return False
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    s = str(v).strip().upper()
    if s == "TRUE":
        return True
    if s == "FALSE":
        return False
    return E_VALUE


def _rank(v: Any) -> int:
    if isinstance(v, bool):
        return 2
    if isinstance(v, (int, float)):
        return 0
    return 1


def compare(a: Any, b: Any) -> int | Err:
    """Excel ordering: numbers < text < booleans; text compares case-insensitively; blank adapts."""
    if isinstance(a, Err):
        return a
    if isinstance(b, Err):
        return b
    if a is None and b is None:
        return 0
    if a is None:
        a = False if isinstance(b, bool) else (0.0 if isinstance(b, (int, float)) else "")
    if b is None:
        b = False if isinstance(a, bool) else (0.0 if isinstance(a, (int, float)) else "")
    ra, rb = _rank(a), _rank(b)
    if ra != rb:
        return -1 if ra < rb else 1
    if ra == 1:
        x, y = str(a).lower(), str(b).lower()
    else:
        x, y = float(a), float(b)
    return 0 if x == y else (-1 if x < y else 1)


def _finite(v: float) -> float | Err:
    return v if math.isfinite(v) else E_NUM


def _round(x: float, digits: float, mode: str) -> float | Err:
    d = int(digits)
    try:
        q = Decimal(1).scaleb(-d)
        rounding = {"half": ROUND_HALF_UP, "up": ROUND_UP, "down": ROUND_DOWN}[mode]
        return float(Decimal(repr(x)).quantize(q, rounding=rounding))
    except (InvalidOperation, ValueError, OverflowError):
        return E_NUM


# --------------------------------------------------------------------------- criteria (COUNTIF/SUMIF)
_CRIT_OPS = ("<>", "<=", ">=", "<", ">", "=")


def make_criteria(crit: Any) -> Callable[[Any], bool]:
    if isinstance(crit, bool):
        return lambda v: isinstance(v, bool) and v == crit
    if isinstance(crit, (int, float)):
        target = float(crit)
        return lambda v: (isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) == target) or (
            isinstance(v, str) and text_to_number(v) == target)
    s = "" if crit is None else str(crit)
    op = "="
    for candidate in _CRIT_OPS:
        if s.startswith(candidate):
            op, s = candidate, s[len(candidate):]
            break
    num = text_to_number(s) if s.strip() else None
    if num is not None:
        def num_match(v: Any) -> bool:
            if isinstance(v, bool) or v is None:
                return op == "<>"
            x = float(v) if isinstance(v, (int, float)) else text_to_number(str(v))
            if x is None:
                return op == "<>"
            return {"=": x == num, "<>": x != num, "<": x < num, ">": x > num, "<=": x <= num,
                    ">=": x >= num}[op]
        return num_match
    if s == "":
        if op == "<>":
            return lambda v: v is not None and v != ""
        return lambda v: v is None or v == ""
    pattern = re.compile("^" + "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in s) + "$",
                         re.I | re.S)

    def text_match(v: Any) -> bool:
        if v is None:
            t = ""
        elif isinstance(v, bool):
            t = "TRUE" if v else "FALSE"
        elif isinstance(v, (int, float)):
            if op in ("<", ">", "<=", ">="):
                return False
            t = number_text(float(v))
        else:
            t = str(v)
        if op == "=":
            return bool(pattern.match(t))
        if op == "<>":
            return not pattern.match(t)
        a, b = t.lower(), s.lower()
        return {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]
    return text_match


# --------------------------------------------------------------------------- evaluation
SUPPORTED_FUNCTIONS = frozenset({
    "SUM", "AVERAGE", "MIN", "MAX", "COUNT", "COUNTA", "COUNTIF", "SUMIF", "AVERAGEIF", "IF", "IFERROR", "AND",
    "OR", "NOT", "ROUND", "ROUNDUP", "ROUNDDOWN", "INT", "MOD", "ABS", "SQRT", "POWER", "PRODUCT", "MEDIAN",
    "STDEV", "CONCAT", "CONCATENATE", "LEN", "UPPER", "LOWER", "TRIM", "LEFT", "RIGHT", "PI",
    "VLOOKUP", "HLOOKUP", "INDEX", "MATCH"})


def _literal(cell: dict[str, Any] | None) -> Any:
    if not cell:
        return None
    v = cell.get("v")
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v)
    if s in ERRORS:
        return ERRORS[s]
    return s


class Calc:
    """Evaluates every formula of one sheet (``cells`` = ``{"A1": {"v"|"f": ...}}``). Inside a :class:`Book` the
    references to other sheets resolve; a lone Calc treats them as ``#REF!``."""

    def __init__(self, cells: dict[str, dict[str, Any]], *, book: Book | None = None, index: int = 0,
                 name: str = "") -> None:
        self.cells = cells
        self.book = book
        self.index = index
        self.name = name
        self.values: dict[str, Any] = {}
        self._pos: dict[str, tuple[int, int]] = {}
        self.by_col: dict[int, list[int]] = {}
        self._formula_by_col: dict[int, list[int]] = {}
        self._asts: dict[str, tuple | Err] = {}
        self.circular: set[str] = set()
        for ref, cell in cells.items():
            try:
                c, r = parse_ref(ref)
            except ValueError:
                continue
            self._pos[ref] = (c, r)
            self.by_col.setdefault(c, []).append(r)
            if isinstance(cell, dict) and cell.get("f"):
                self._formula_by_col.setdefault(c, []).append(r)
        for rows in self.by_col.values():
            rows.sort()
        for rows in self._formula_by_col.values():
            rows.sort()

    # ---- graph
    def _ast(self, ref: str) -> tuple | Err:
        if ref not in self._asts:
            formula = str(self.cells[ref].get("f", ""))
            try:
                self._asts[ref] = parse(formula)
            except FormulaSyntaxError:
                self._asts[ref] = E_ERROR
            except RecursionError:
                self._asts[ref] = E_ERROR
        return self._asts[ref]

    def formula_cells_in(self, c1: int, r1: int, c2: int, r2: int) -> Iterable[str]:
        for c, rows in self._formula_by_col.items():
            if c1 <= c <= c2:
                lo = bisect.bisect_left(rows, r1)
                hi = bisect.bisect_right(rows, r2)
                for r in rows[lo:hi]:
                    yield ref_str(c, r)

    def target(self, sheet: str | None) -> Calc | None:
        """The sheet a reference points at (None = this one); None when that sheet does not exist."""
        if sheet is None:
            return self
        if self.book is not None:
            return self.book.sheet(sheet)
        return self if same_sheet(sheet, self.name) else None

    def formula_refs(self) -> list[str]:
        return [ref for ref, cell in self.cells.items()
                if isinstance(cell, dict) and cell.get("f") and ref in self._pos]

    def deps(self, ref: str) -> list[tuple[int, str]]:
        ast = self._ast(ref)
        if isinstance(ast, Err):
            return []
        nodes: list[tuple] = []
        _deps_of(ast, nodes)
        out: list[tuple[int, str]] = []
        for n in nodes:
            tgt = self.target(n[3] if n[0] == "ref" else n[5])
            if tgt is None:
                continue
            if n[0] == "ref":
                key = ref_str(n[1], n[2])
                cell = tgt.cells.get(key)
                if isinstance(cell, dict) and cell.get("f"):
                    out.append((tgt.index, key))
            else:
                out.extend((tgt.index, key) for key in tgt.formula_cells_in(n[1], n[2], n[3], n[4]))
        return out

    def compute(self) -> dict[str, Any]:
        """Evaluate (with the whole book when this sheet belongs to one) and return this sheet's values."""
        (self.book or Book.of([self])).compute()
        return self.values

    def fill_literals(self) -> None:
        for ref, cell in self.cells.items():
            if ref not in self.values:
                self.values[ref] = _literal(cell)

    def evaluate(self, ref: str) -> Any:
        ast = self._ast(ref)
        if isinstance(ast, Err):
            return ast
        try:
            v = self.ev(ast)
        except RecursionError:
            return E_ERROR
        except (ArithmeticError, ValueError):
            return E_NUM
        if v is None:
            return 0.0
        if isinstance(v, float):
            return _finite(v)
        return v

    # ---- values
    def get(self, col: int, row: int) -> Any:
        key = ref_str(col, row)
        cell = self.cells.get(key)
        if not cell:
            return None
        if cell.get("f"):
            return self.values.get(key, E_CIRC)
        return _literal(cell)

    def range_values(self, c1: int, r1: int, c2: int, r2: int) -> list[tuple[int, int, Any]]:
        out = []
        for c, rows in self.by_col.items():
            if c1 <= c <= c2:
                lo = bisect.bisect_left(rows, r1)
                hi = bisect.bisect_right(rows, r2)
                for r in rows[lo:hi]:
                    out.append((c, r, self.get(c, r)))
        out.sort(key=lambda t: (t[1], t[0]))
        return out

    def area(self, node: tuple) -> tuple[Calc, int, int, int, int] | Err:
        """(sheet, c1, r1, c2, r2) of a ref / range node; #REF! for an unknown sheet, #VALUE! for other nodes."""
        if node[0] == "ref":
            tgt = self.target(node[3])
            return E_REF if tgt is None else (tgt, node[1], node[2], node[1], node[2])
        if node[0] == "range":
            tgt = self.target(node[5])
            return E_REF if tgt is None else (tgt, node[1], node[2], node[3], node[4])
        return E_VALUE

    def ref_values(self, node: tuple) -> list[Any] | Err:
        area = self.area(node)
        if isinstance(area, Err):
            return area
        tgt, c1, r1, c2, r2 = area
        if node[0] == "ref":
            return [tgt.get(c1, r1)]
        return [v for _, _, v in tgt.range_values(c1, r1, c2, r2)]

    def ev(self, node: tuple) -> Any:
        kind = node[0]
        if kind == "num":
            return node[1]
        if kind in ("str", "bool"):
            return node[1]
        if kind == "err":
            return ERRORS.get(node[1], E_ERROR)
        if kind == "name":
            return E_NAME
        if kind == "blank":
            return None
        if kind == "ref":
            tgt = self.target(node[3])
            return E_REF if tgt is None else tgt.get(node[1], node[2])
        if kind == "range":
            return E_VALUE  # a range used where one value is needed
        if kind == "neg":
            x = to_number(self.ev(node[1]))
            return x if isinstance(x, Err) else -x
        if kind == "pct":
            x = to_number(self.ev(node[1]))
            return x if isinstance(x, Err) else x / 100
        if kind == "bin":
            return self.binary(node[1], self.ev(node[2]), self.ev(node[3]))
        if kind == "func":
            fn = _FUNCS.get(node[1])
            if fn is None:
                return E_NAME
            return fn(self, node[2])
        return E_ERROR

    def binary(self, op: str, a: Any, b: Any) -> Any:
        if op == "&":
            x, y = to_text(a), to_text(b)
            if isinstance(x, Err):
                return x
            if isinstance(y, Err):
                return y
            return x + y
        if op in ("=", "<>", "<", ">", "<=", ">="):
            c = compare(a, b)
            if isinstance(c, Err):
                return c
            return {"=": c == 0, "<>": c != 0, "<": c < 0, ">": c > 0, "<=": c <= 0, ">=": c >= 0}[op]
        x, y = to_number(a), to_number(b)
        if isinstance(x, Err):
            return x
        if isinstance(y, Err):
            return y
        if op == "+":
            return _finite(x + y)
        if op == "-":
            return _finite(x - y)
        if op == "*":
            return _finite(x * y)
        if op == "/":
            return E_DIV0 if y == 0 else _finite(x / y)
        if op == "^":
            if x == 0 and y < 0:
                return E_DIV0
            if x < 0 and y != int(y):
                return E_NUM
            try:
                return _finite(math.pow(x, y))
            except (OverflowError, ValueError):
                return E_NUM
        return E_ERROR

    # ---- argument helpers
    def numbers(self, args: list[tuple]) -> list[float] | Err:
        out: list[float] = []
        for a in args:
            if a[0] in ("ref", "range"):
                vals = self.ref_values(a)
                if isinstance(vals, Err):
                    return vals
                for v in vals:
                    if isinstance(v, Err):
                        return v
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        out.append(float(v))
                continue
            v = self.ev(a)
            if isinstance(v, Err):
                return v
            if v is None:
                continue
            n = to_number(v)
            if isinstance(n, Err):
                return n
            out.append(n)
        return out

    def scalars(self, args: list[tuple]) -> list[Any]:
        """Every value of every argument (ranges flattened, blanks kept as None for single refs)."""
        out: list[Any] = []
        for a in args:
            if a[0] in ("ref", "range"):
                vals = self.ref_values(a)
                if isinstance(vals, Err):
                    out.append(vals)
                else:
                    out.extend(vals)
            else:
                out.append(self.ev(a))
        return out


class Book:
    """A workbook: one dependency graph over the formulas of every sheet (references across sheets, cycles across
    sheets -> #CIRC!). ``sheets`` = ``[(name, cells), ...]``; :meth:`compute` returns the values per sheet."""

    def __init__(self, sheets: Iterable[tuple[str, dict[str, dict[str, Any]]]] = ()) -> None:
        self.calcs: list[Calc] = []
        self._by_name: dict[str, Calc] = {}
        for name, cells in sheets:
            self._add(Calc(cells or {}, book=self, name=str(name or "")))

    @classmethod
    def of(cls, calcs: list[Calc]) -> Book:
        book = cls()
        for calc in calcs:
            calc.book = book
            book._add(calc)
        return book

    def _add(self, calc: Calc) -> None:
        calc.index = len(self.calcs)
        self.calcs.append(calc)
        key = calc.name.strip().lower()
        if key and key not in self._by_name:
            self._by_name[key] = calc

    def sheet(self, name: str) -> Calc | None:
        return self._by_name.get(str(name).strip().lower())

    def compute(self) -> list[dict[str, Any]]:
        nodes = [(calc.index, ref) for calc in self.calcs for ref in calc.formula_refs()]
        deps = {node: self.calcs[node[0]].deps(node[1]) for node in nodes}
        for comp in _tarjan(nodes, deps):
            if len(comp) > 1 or comp[0] in deps[comp[0]]:
                for index, ref in comp:
                    calc = self.calcs[index]
                    calc.values[ref] = E_CIRC
                    calc.circular.add(ref)
                continue
            index, ref = comp[0]
            self.calcs[index].values[ref] = self.calcs[index].evaluate(ref)
        for calc in self.calcs:
            calc.fill_literals()
        return [calc.values for calc in self.calcs]


def _tarjan(nodes: list[Any], deps: dict[Any, list[Any]]) -> list[list[Any]]:
    """Strongly connected components in dependency-first order (iterative Tarjan)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    order: list[list[str]] = []
    counter = 0
    for root in nodes:
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work: list[tuple[str, Any]] = [(root, iter(deps.get(root, ())))]
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in deps:
                    continue
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(deps.get(w, ()))))
                    advanced = True
                    break
                if w in on_stack:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[v])
            if low[v] == index[v]:
                comp: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                order.append(comp)
    return order


# --------------------------------------------------------------------------- functions
def _argc(args: list[tuple], lo: int, hi: int) -> bool:
    return lo <= len(args) <= hi


def _f_sum(c: Calc, args: list[tuple]) -> Any:
    nums = c.numbers(args)
    return nums if isinstance(nums, Err) else _finite(math.fsum(nums))


def _f_average(c: Calc, args: list[tuple]) -> Any:
    nums = c.numbers(args)
    if isinstance(nums, Err):
        return nums
    return E_DIV0 if not nums else _finite(math.fsum(nums) / len(nums))


def _f_min(c: Calc, args: list[tuple]) -> Any:
    nums = c.numbers(args)
    return nums if isinstance(nums, Err) else (min(nums) if nums else 0.0)


def _f_max(c: Calc, args: list[tuple]) -> Any:
    nums = c.numbers(args)
    return nums if isinstance(nums, Err) else (max(nums) if nums else 0.0)


def _f_count(c: Calc, args: list[tuple]) -> Any:
    n = 0
    for a in args:
        if a[0] in ("ref", "range"):
            vals = c.ref_values(a)
            if isinstance(vals, Err):
                return vals
            n += sum(1 for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool))
            continue
        v = c.ev(a)
        if isinstance(v, (int, float)) or (isinstance(v, str) and text_to_number(v) is not None):
            n += 1
    return float(n)


def _f_counta(c: Calc, args: list[tuple]) -> Any:
    n = 0
    for a in args:
        if a[0] in ("ref", "range"):
            vals = c.ref_values(a)
            if isinstance(vals, Err):
                return vals
            n += sum(1 for v in vals if v is not None)
            continue
        if a[0] != "blank":
            n += 1
    return float(n)


def _f_product(c: Calc, args: list[tuple]) -> Any:
    nums = c.numbers(args)
    if isinstance(nums, Err):
        return nums
    out = 1.0
    for x in nums:
        out *= x
    return _finite(out) if nums else 0.0


def _f_median(c: Calc, args: list[tuple]) -> Any:
    nums = c.numbers(args)
    if isinstance(nums, Err):
        return nums
    if not nums:
        return E_NUM
    s = sorted(nums)
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def _f_stdev(c: Calc, args: list[tuple]) -> Any:
    nums = c.numbers(args)
    if isinstance(nums, Err):
        return nums
    if len(nums) < 2:
        return E_DIV0
    mean = math.fsum(nums) / len(nums)
    return math.sqrt(math.fsum((x - mean) ** 2 for x in nums) / (len(nums) - 1))


def _f_if(c: Calc, args: list[tuple]) -> Any:
    if not _argc(args, 1, 3):
        return E_VALUE
    cond = to_bool(c.ev(args[0]))
    if isinstance(cond, Err):
        return cond
    if cond:
        return c.ev(args[1]) if len(args) > 1 else True
    return c.ev(args[2]) if len(args) > 2 else False


def _f_iferror(c: Calc, args: list[tuple]) -> Any:
    if len(args) != 2:
        return E_VALUE
    v = c.ev(args[0])
    return c.ev(args[1]) if isinstance(v, Err) else v


def _logic(c: Calc, args: list[tuple], combine: Callable[[list[bool]], bool]) -> Any:
    vals: list[bool] = []
    for a in args:
        if a[0] in ("ref", "range"):
            values = c.ref_values(a)
            if isinstance(values, Err):
                return values
            for v in values:
                if isinstance(v, Err):
                    return v
                if isinstance(v, bool):
                    vals.append(v)
                elif isinstance(v, (int, float)):
                    vals.append(v != 0)
            continue
        b = to_bool(c.ev(a))
        if isinstance(b, Err):
            return b
        vals.append(b)
    return E_VALUE if not vals else combine(vals)


def _f_not(c: Calc, args: list[tuple]) -> Any:
    if len(args) != 1:
        return E_VALUE
    b = to_bool(c.ev(args[0]))
    return b if isinstance(b, Err) else (not b)


def _num_args(c: Calc, args: list[tuple], lo: int, hi: int, defaults: list[float]) -> list[float] | Err:
    if not _argc(args, lo, hi):
        return E_VALUE
    out: list[float] = []
    for i in range(hi):
        if i < len(args) and args[i][0] != "blank":
            v = c.ev(args[i])
            if isinstance(v, Err):
                return v
            n = to_number(v)
            if isinstance(n, Err):
                return n
            out.append(n)
        elif i < lo:
            out.append(0.0)
        else:
            out.append(defaults[i - lo] if i - lo < len(defaults) else 0.0)
    return out


def _rounder(mode: str) -> Callable[[Calc, list[tuple]], Any]:
    def fn(c: Calc, args: list[tuple]) -> Any:
        nums = _num_args(c, args, 1, 2, [0.0])
        if isinstance(nums, Err):
            return nums
        return _round(nums[0], nums[1], mode)
    return fn


def _unary_math(op: Callable[[float], float | Err]) -> Callable[[Calc, list[tuple]], Any]:
    def fn(c: Calc, args: list[tuple]) -> Any:
        nums = _num_args(c, args, 1, 1, [])
        if isinstance(nums, Err):
            return nums
        try:
            r = op(nums[0])
        except (ValueError, OverflowError):
            return E_NUM
        return r if isinstance(r, Err) else _finite(r)
    return fn


def _f_mod(c: Calc, args: list[tuple]) -> Any:
    nums = _num_args(c, args, 2, 2, [])
    if isinstance(nums, Err):
        return nums
    a, b = nums
    if b == 0:
        return E_DIV0
    return _finite(a - b * math.floor(a / b))


def _f_power(c: Calc, args: list[tuple]) -> Any:
    nums = _num_args(c, args, 2, 2, [])
    if isinstance(nums, Err):
        return nums
    return c.binary("^", nums[0], nums[1])


def _f_pi(c: Calc, args: list[tuple]) -> Any:
    return math.pi if not args else E_VALUE


def _text_arg(c: Calc, node: tuple) -> str | Err:
    return to_text(c.ev(node))


def _f_concat(c: Calc, args: list[tuple]) -> Any:
    parts: list[str] = []
    for v in c.scalars(args):
        t = to_text(v)
        if isinstance(t, Err):
            return t
        parts.append(t)
    return "".join(parts)


def _text_fn(op: Callable[[str], Any]) -> Callable[[Calc, list[tuple]], Any]:
    def fn(c: Calc, args: list[tuple]) -> Any:
        if len(args) != 1:
            return E_VALUE
        t = _text_arg(c, args[0])
        return t if isinstance(t, Err) else op(t)
    return fn


def _side(left: bool) -> Callable[[Calc, list[tuple]], Any]:
    def fn(c: Calc, args: list[tuple]) -> Any:
        if not _argc(args, 1, 2):
            return E_VALUE
        t = _text_arg(c, args[0])
        if isinstance(t, Err):
            return t
        n = 1.0
        if len(args) == 2:
            v = to_number(c.ev(args[1]))
            if isinstance(v, Err):
                return v
            n = v
        if n < 0:
            return E_VALUE
        k = int(n)
        return t[:k] if left else (t[-k:] if k else "")
    return fn


def _crit_pairs(c: Calc, rng: tuple, crit: Any, target: tuple | None) -> list[tuple[Any, Any]] | Err:
    """(criteria cell value, value to aggregate) pairs; blanks inside the criteria range included."""
    if rng[0] not in ("ref", "range"):
        return E_VALUE
    if isinstance(crit, Err):
        return crit
    area = c.area(rng)
    if isinstance(area, Err):
        return area
    src, c1, r1, c2, r2 = area
    out_calc, tc, tr = src, c1, r1
    if target is not None:
        if target[0] not in ("ref", "range"):
            return E_VALUE
        t_area = c.area(target)
        if isinstance(t_area, Err):
            return t_area
        out_calc, tc, tr = t_area[0], t_area[1], t_area[2]
    match = make_criteria(crit)
    existing = {(cc, rr): v for cc, rr, v in src.range_values(c1, r1, c2, r2)}
    pairs = []
    area = (c2 - c1 + 1) * (r2 - r1 + 1)
    blank_matches = match(None)
    if area > 200_000:
        blank_matches = False  # do not walk huge empty areas
    if blank_matches:
        positions: Iterable[tuple[int, int]] = ((cc, rr) for rr in range(r1, r2 + 1) for cc in range(c1, c2 + 1))
    else:
        positions = sorted(existing, key=lambda p: (p[1], p[0]))
    for cc, rr in positions:
        v = existing.get((cc, rr))
        if match(v):
            pairs.append((v, out_calc.get(tc + (cc - c1), tr + (rr - r1))))
    return pairs


def _f_countif(c: Calc, args: list[tuple]) -> Any:
    if len(args) != 2:
        return E_VALUE
    pairs = _crit_pairs(c, args[0], c.ev(args[1]), None)
    return pairs if isinstance(pairs, Err) else float(len(pairs))


def _f_sumif(c: Calc, args: list[tuple]) -> Any:
    if not _argc(args, 2, 3):
        return E_VALUE
    pairs = _crit_pairs(c, args[0], c.ev(args[1]), args[2] if len(args) == 3 else None)
    if isinstance(pairs, Err):
        return pairs
    total = []
    for _, v in pairs:
        if isinstance(v, Err):
            return v
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            total.append(float(v))
    return _finite(math.fsum(total))


def _f_averageif(c: Calc, args: list[tuple]) -> Any:
    if not _argc(args, 2, 3):
        return E_VALUE
    pairs = _crit_pairs(c, args[0], c.ev(args[1]), args[2] if len(args) == 3 else None)
    if isinstance(pairs, Err):
        return pairs
    nums = []
    for _, v in pairs:
        if isinstance(v, Err):
            return v
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            nums.append(float(v))
    return E_DIV0 if not nums else _finite(math.fsum(nums) / len(nums))


def _sqrt(x: float) -> float | Err:
    return E_NUM if x < 0 else math.sqrt(x)


# ---- lookups (VLOOKUP / HLOOKUP / INDEX / MATCH)
def _wildcard(text: str) -> re.Pattern[str]:
    """Excel wildcards for exact text lookups: * any run, ? one character, ~* ~? ~~ literal."""
    parts: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "~" and i + 1 < len(text) and text[i + 1] in "*?~":
            parts.append(re.escape(text[i + 1]))
            i += 2
            continue
        parts.append(".*" if ch == "*" else "." if ch == "?" else re.escape(ch))
        i += 1
    return re.compile("^" + "".join(parts) + "$", re.I | re.S)


def _exact_pos(line: list[tuple[int, Any]], lookup: Any) -> int | None:
    if isinstance(lookup, bool):
        hit = lambda v: isinstance(v, bool) and v == lookup  # noqa: E731
    elif isinstance(lookup, (int, float)):
        x = float(lookup)
        hit = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) == x  # noqa: E731
    else:
        pattern = _wildcard(str(lookup))
        hit = lambda v: isinstance(v, str) and bool(pattern.match(v))  # noqa: E731
    return next((pos for pos, v in line if hit(v)), None)


def _approx_pos(line: list[tuple[int, Any]], lookup: Any, descending: bool = False) -> int | None:
    """Sorted lookup: the last value <= lookup (ascending) or >= lookup (descending); other types are skipped."""
    best = None
    for pos, v in line:
        if v is None or isinstance(v, Err) or _rank(v) != _rank(lookup):
            continue
        cmp = compare(v, lookup)
        if isinstance(cmp, Err):
            continue
        if (cmp <= 0) if not descending else (cmp >= 0):
            best = pos
        else:
            break
    return best


def _line_values(calc: Calc, c1: int, r1: int, c2: int, r2: int, vertical: bool) -> list[tuple[int, Any]]:
    """(row, value) of the filled cells of the first column (vertical) or (col, value) of the first row."""
    if vertical:
        rows = calc.by_col.get(c1, [])
        lo, hi = bisect.bisect_left(rows, r1), bisect.bisect_right(rows, r2)
        return [(r, calc.get(c1, r)) for r in rows[lo:hi]]
    return [(c, calc.get(c, r1)) for c in sorted(calc.by_col)
            if c1 <= c <= c2 and ref_str(c, r1) in calc.cells]


def _xlookup(c: Calc, args: list[tuple], vertical: bool) -> Any:
    if not _argc(args, 3, 4):
        return E_VALUE
    lookup = c.ev(args[0])
    if isinstance(lookup, Err):
        return lookup
    area = c.area(args[1])
    if isinstance(area, Err):
        return area
    tgt, c1, r1, c2, r2 = area
    k = to_number(c.ev(args[2]))
    if isinstance(k, Err):
        return k
    index = int(k)
    if index < 1:
        return E_VALUE
    if index > ((c2 - c1 + 1) if vertical else (r2 - r1 + 1)):
        return E_REF
    approx = True
    if len(args) == 4 and args[3][0] != "blank":
        flag = to_bool(c.ev(args[3]))
        if isinstance(flag, Err):
            return flag
        approx = flag
    if lookup is None:
        return E_NA
    line = _line_values(tgt, c1, r1, c2, r2, vertical)
    pos = _approx_pos(line, lookup) if approx else _exact_pos(line, lookup)
    if pos is None:
        return E_NA
    v = tgt.get(c1 + index - 1, pos) if vertical else tgt.get(pos, r1 + index - 1)
    return 0.0 if v is None else v


def _f_index(c: Calc, args: list[tuple]) -> Any:
    if not _argc(args, 2, 3):
        return E_VALUE
    area = c.area(args[0])
    if isinstance(area, Err):
        return area
    tgt, c1, r1, c2, r2 = area
    nums: list[float] = []
    for a in args[1:]:
        if a[0] == "blank":
            nums.append(0.0)
            continue
        v = to_number(c.ev(a))
        if isinstance(v, Err):
            return v
        nums.append(v)
    rows, cols = r2 - r1 + 1, c2 - c1 + 1
    r = int(nums[0])
    k = int(nums[1]) if len(nums) > 1 else None
    if k is None:
        if rows == 1 and cols > 1:
            r, k = 1, r  # one-row range: the number picks the column
        else:
            k = 1
    if r == 0 and rows == 1:
        r = 1
    if k == 0 and cols == 1:
        k = 1
    if r < 1 or k < 1:
        return E_VALUE
    if r > rows or k > cols:
        return E_REF
    v = tgt.get(c1 + k - 1, r1 + r - 1)
    return 0.0 if v is None else v


def _f_match(c: Calc, args: list[tuple]) -> Any:
    if not _argc(args, 2, 3):
        return E_VALUE
    lookup = c.ev(args[0])
    if isinstance(lookup, Err):
        return lookup
    area = c.area(args[1])
    if isinstance(area, Err):
        return area
    tgt, c1, r1, c2, r2 = area
    mode = 1
    if len(args) == 3 and args[2][0] != "blank":
        m = to_number(c.ev(args[2]))
        if isinstance(m, Err):
            return m
        mode = 1 if m > 0 else (-1 if m < 0 else 0)
    if c1 != c2 and r1 != r2:
        return E_NA  # MATCH needs one row or one column
    if lookup is None:
        return E_NA
    vertical = c1 == c2
    line = _line_values(tgt, c1, r1, c2, r2, vertical)
    pos = _exact_pos(line, lookup) if mode == 0 else _approx_pos(line, lookup, descending=mode < 0)
    if pos is None:
        return E_NA
    return float(pos - (r1 if vertical else c1) + 1)


_FUNCS: dict[str, Callable[[Calc, list[tuple]], Any]] = {
    "SUM": _f_sum, "AVERAGE": _f_average, "MIN": _f_min, "MAX": _f_max, "COUNT": _f_count, "COUNTA": _f_counta,
    "COUNTIF": _f_countif, "SUMIF": _f_sumif, "AVERAGEIF": _f_averageif, "IF": _f_if, "IFERROR": _f_iferror,
    "AND": lambda c, a: _logic(c, a, all), "OR": lambda c, a: _logic(c, a, any), "NOT": _f_not,
    "ROUND": _rounder("half"), "ROUNDUP": _rounder("up"), "ROUNDDOWN": _rounder("down"),
    "INT": _unary_math(lambda x: float(math.floor(x))), "MOD": _f_mod, "ABS": _unary_math(abs),
    "SQRT": _unary_math(_sqrt), "POWER": _f_power, "PRODUCT": _f_product, "MEDIAN": _f_median,
    "STDEV": _f_stdev, "CONCAT": _f_concat, "CONCATENATE": _f_concat, "LEN": _text_fn(lambda t: float(len(t))),
    "UPPER": _text_fn(str.upper), "LOWER": _text_fn(str.lower),
    "TRIM": _text_fn(lambda t: re.sub(r" +", " ", t).strip()),
    "LEFT": _side(True), "RIGHT": _side(False), "PI": _f_pi,
    "VLOOKUP": lambda c, a: _xlookup(c, a, True), "HLOOKUP": lambda c, a: _xlookup(c, a, False),
    "INDEX": _f_index, "MATCH": _f_match,
}
assert set(_FUNCS) == SUPPORTED_FUNCTIONS


def evaluate_cells(cells: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """``{"A1": value}`` for every cell of one sheet (formulas computed, literals normalised). References to other
    sheets are #REF! here - use :func:`evaluate_book` for a workbook."""
    return Calc(cells).compute()


def evaluate_book(book: dict[str, Any]) -> list[dict[str, Any]]:
    """Values of every sheet of an ``esheet`` workbook (references across sheets resolved)."""
    sheets = book.get("sheets") or []
    return Book((str(sh.get("name") or ""), sh.get("cells") or {}) for sh in sheets).compute()


def evaluate_sheet(sheet: dict[str, Any], book: dict[str, Any] | None = None) -> dict[str, Any]:
    """Values of one sheet; with its workbook, references to other sheets are resolved."""
    if book is not None:
        for sh, values in zip(book.get("sheets") or [], evaluate_book(book), strict=False):
            if sh is sheet or sh.get("id") == sheet.get("id"):
                return values
    return evaluate_cells(sheet.get("cells") or {})


# --------------------------------------------------------------------------- reference rewriting
def _render_ref(col: int, row: int, abs_c: bool, abs_r: bool) -> str:
    return f"{'$' if abs_c else ''}{index_to_col(col)}{'$' if abs_r else ''}{row + 1}"


def _rewrite(formula: str, on_ref: Callable[[tuple], str | None],
             on_range: Callable[[tuple, tuple], str | None]) -> str:
    """Replace references: the callbacks get token values ``(col, row, abs_col, abs_row, sheet, prefix)`` and
    return the new text, or None to keep the original."""
    try:
        toks = tokenize(formula)
    except FormulaSyntaxError:
        return formula
    out: list[str] = []
    pos = 0
    i = 0
    while i < len(toks):
        t = toks[i]
        if t.kind == "ref":
            if i + 2 < len(toks) and toks[i + 1].kind == "colon" and toks[i + 2].kind == "ref":
                b = toks[i + 2]
                new = on_range(t.value, b.value)
                if new is not None:
                    out.append(formula[pos:t.start])
                    out.append(new)
                    pos = b.end
                i += 3
                continue
            new = on_ref(t.value)
            if new is not None:
                out.append(formula[pos:t.start])
                out.append(new)
                pos = t.end
        i += 1
    out.append(formula[pos:])
    return "".join(out)


def _points_at(sheet: str | None, home: str | None, target: str | None) -> bool:
    """Does a reference (qualified with ``sheet`` or not) in a formula on sheet ``home`` point at ``target``?
    target None = the formula's own sheet changes (unqualified references, and ones naming ``home``)."""
    if target is None:
        return sheet is None or same_sheet(sheet, home)
    return same_sheet(sheet if sheet is not None else home, target)


def _shift_index(v: int, at: int, count: int) -> int | None:
    """New index after inserting ``count`` (>0) or deleting ``-count`` lines at ``at``; None = deleted."""
    if count > 0:
        return v + count if v >= at else v
    n = -count
    if v < at:
        return v
    if v < at + n:
        return None
    return v - n


def _shift_span(lo: int, hi: int, at: int, count: int) -> tuple[int, int] | None:
    if count > 0:
        return (lo + count if lo >= at else lo), (hi + count if hi >= at else hi)
    n = -count
    new_lo = lo if lo < at else (at if lo < at + n else lo - n)
    new_hi = hi if hi < at else (at - 1 if hi < at + n else hi - n)
    return None if new_lo > new_hi else (new_lo, new_hi)


def shift_formula(formula: str, axis: str, at: int, count: int, *, limit: int | None = None,
                  target: str | None = None, home: str | None = None) -> str:
    """Rewrite references after inserting (count > 0) or deleting (count < 0) rows/columns at 0-based ``at`` of
    sheet ``target``; ``home`` is the sheet holding the formula (both None: the formula's own sheet changes and
    only its unqualified references move). References to other sheets are left alone."""
    if not count:
        return formula
    is_row = axis == "row"
    bound = limit if limit is not None else (MAX_ROWS if is_row else MAX_COLS)

    def on_ref(v: tuple) -> str | None:
        col, row, ac, ar, sheet, prefix = v
        if not _points_at(sheet, home, target):
            return None
        idx = _shift_index(row if is_row else col, at, count)
        if idx is None or idx >= bound:
            return "#REF!"
        return prefix + (_render_ref(col, idx, ac, ar) if is_row else _render_ref(idx, row, ac, ar))

    def on_range(a: tuple, b: tuple) -> str | None:
        if not _points_at(a[4], home, target):
            return None
        c1, r1, c2, r2 = min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])
        span = _shift_span(r1, r2, at, count) if is_row else _shift_span(c1, c2, at, count)
        if span is None or span[1] >= bound:
            return "#REF!"
        if is_row:
            r1, r2 = span
        else:
            c1, c2 = span
        return f"{a[5]}{_render_ref(c1, r1, a[2], a[3])}:{b[5]}{_render_ref(c2, r2, b[2], b[3])}"

    return _rewrite(formula, on_ref, on_range)


def translate_formula(formula: str, dcol: int, drow: int) -> str:
    """Move relative references by (dcol, drow) - copy/paste, fill and sort semantics (also on other sheets)."""
    if not dcol and not drow:
        return formula

    def move(v: tuple) -> tuple[int, int] | None:
        col, row, ac, ar = v[0], v[1], v[2], v[3]
        nc = col if ac else col + dcol
        nr = row if ar else row + drow
        if nc < 0 or nr < 0 or nc >= MAX_COLS or nr >= MAX_ROWS:
            return None
        return nc, nr

    def on_ref(v: tuple) -> str:
        m = move(v)
        return "#REF!" if m is None else v[5] + _render_ref(m[0], m[1], v[2], v[3])

    def on_range(a: tuple, b: tuple) -> str:
        ma, mb = move(a), move(b)
        if ma is None or mb is None:
            return "#REF!"
        return f"{a[5]}{_render_ref(ma[0], ma[1], a[2], a[3])}:{b[5]}{_render_ref(mb[0], mb[1], b[2], b[3])}"

    return _rewrite(formula, on_ref, on_range)


def map_sheet_refs(formula: str, mapping: Callable[[str], str | None]) -> str:
    """Rewrite every sheet qualifier: ``mapping(name)`` gives the new name (unchanged when equal) or None for a
    sheet that no longer exists (the reference becomes #REF!)."""

    def prefix_for(sheet: str) -> str | None:
        new = mapping(sheet)
        return None if new is None else quote_sheet(new) + "!"

    def on_ref(v: tuple) -> str | None:
        if v[4] is None:
            return None
        new = mapping(v[4])
        if new == v[4]:
            return None
        pre = prefix_for(v[4])
        return "#REF!" if pre is None else pre + _render_ref(v[0], v[1], v[2], v[3])

    def on_range(a: tuple, b: tuple) -> str | None:
        if a[4] is None:
            return None
        new = mapping(a[4])
        if new == a[4] and (b[4] is None or mapping(b[4]) == b[4]):
            return None
        pre = prefix_for(a[4])
        if pre is None:
            return "#REF!"
        return f"{pre}{_render_ref(a[0], a[1], a[2], a[3])}:{pre if b[4] is not None else ''}" \
               f"{_render_ref(b[0], b[1], b[2], b[3])}"

    return _rewrite(formula, on_ref, on_range)


def rename_sheet_refs(formula: str, old: str, new: str) -> str:
    """References to sheet ``old`` now name ``new`` (quoted when needed)."""
    return map_sheet_refs(formula, lambda name: new if same_sheet(name, old) else name)


def drop_sheet_refs(formula: str, name: str) -> str:
    """References to a deleted sheet become #REF!."""
    return map_sheet_refs(formula, lambda sheet: None if same_sheet(sheet, name) else sheet)


def _each_formula(book: dict[str, Any], fn: Callable[[str, dict[str, Any]], str]) -> None:
    for sh in book.get("sheets") or []:
        for cell in (sh.get("cells") or {}).values():
            if isinstance(cell, dict) and cell.get("f") and "!" in str(cell["f"]):
                cell["f"] = fn(str(cell["f"]), sh)


def rename_sheet_in_book(book: dict[str, Any], old: str, new: str) -> None:
    """In place: every formula of the workbook follows a renamed sheet."""
    _each_formula(book, lambda f, _sh: rename_sheet_refs(f, old, new))


def drop_sheet_in_book(book: dict[str, Any], name: str) -> None:
    """In place: every formula that referred to a deleted sheet shows #REF! there."""
    _each_formula(book, lambda f, _sh: drop_sheet_refs(f, name))


def shift_range_text(text: str, axis: str, at: int, count: int) -> str | None:
    """A range like ``"A1:D7"`` after an insert/delete; None when it was deleted entirely."""
    out = shift_formula("=" + text, axis, at, count)
    body = out[1:]
    return None if "#REF!" in body else body.replace("$", "")


#: Grid geometry of the sheet editor (static/js/pages/office-sheet.js ROW_H / DEF_W): floating elements are placed
#: in px from the top-left corner of cell A1 and move with inserted / deleted rows and columns.
SHEET_ROW_PX = 26
SHEET_COL_PX = 104


def col_left(sheet: dict[str, Any], col: int) -> float:
    colw = sheet.get("colw") or {}
    total = 0.0
    for c in range(max(0, col)):
        w = colw.get(index_to_col(c))
        total += float(w) if isinstance(w, (int, float)) and not isinstance(w, bool) else SHEET_COL_PX
    return total


def _shift_elements(before: dict[str, Any], elements: list[dict[str, Any]], axis: str, at: int, count: int) -> None:
    """Floating shapes / pictures below (right of) the inserted / deleted lines move with them (in place)."""
    if not elements:
        return
    key = "y" if axis == "row" else "x"
    if axis == "row":
        start, end = at * SHEET_ROW_PX, (at - count) * SHEET_ROW_PX if count < 0 else 0.0
        grow = count * SHEET_ROW_PX
    else:
        start = col_left(before, at)
        end = col_left(before, at - count) if count < 0 else 0.0
        grow = count * SHEET_COL_PX
    for e in elements:
        pos = float(e.get(key) or 0)
        if count > 0:
            if pos >= start:
                e[key] = round(pos + grow, 1)
        elif pos >= end:
            e[key] = round(pos - (end - start), 1)
        elif pos >= start:
            e[key] = round(start, 1)


def shift_sheet(sheet: dict[str, Any], axis: str, at: int, count: int) -> dict[str, Any]:
    """Insert (count > 0) or delete (count < 0) rows/columns of a sheet dict; returns a new sheet. Its formulas'
    references to itself move; references to other sheets stay (see :func:`shift_book` for the whole workbook)."""
    import copy

    sh = copy.deepcopy(sheet)
    is_row = axis == "row"
    limit_key = "rows" if is_row else "cols"
    if count < 0:
        count = -min(-count, max(0, sh[limit_key] - at))
        if count == 0:
            return sh
    name = sh.get("name") or None
    cells: dict[str, dict[str, Any]] = {}
    for ref, cell in sh.get("cells", {}).items():
        try:
            c, r = parse_ref(ref)
        except ValueError:
            continue
        idx = _shift_index(r if is_row else c, at, count)
        if idx is None:
            continue
        new_ref = ref_str(c, idx) if is_row else ref_str(idx, r)
        new_cell = dict(cell)
        if new_cell.get("f"):
            new_cell["f"] = shift_formula(new_cell["f"], axis, at, count, target=name, home=name)
        cells[new_ref] = new_cell
    sh["cells"] = cells
    if sh.get("elements"):
        _shift_elements(sheet, sh["elements"], axis, at, count)
    from app.services.office.model import MAX_SHEET_COLS, MAX_SHEET_ROWS

    cap = MAX_SHEET_ROWS if is_row else MAX_SHEET_COLS
    sh[limit_key] = max(1, min(cap, sh[limit_key] + count))
    # drop cells pushed beyond the sheet size
    if count > 0:
        for ref in list(sh["cells"]):
            c, r = parse_ref(ref)
            if (r if is_row else c) >= sh[limit_key]:
                del sh["cells"][ref]
    if not is_row:
        colw = {}
        for letters, width in (sh.get("colw") or {}).items():
            idx = _shift_index(col_to_index(letters), at, count)
            if idx is not None:
                colw[index_to_col(idx)] = width
        sh["colw"] = colw
        flt = sh.get("filter")
        if flt and flt.get("col"):
            idx = _shift_index(col_to_index(flt["col"]), at, count)
            sh["filter"] = None if idx is None else {**flt, "col": index_to_col(idx)}
    else:
        freeze = int(sh.get("freeze") or 0)
        if freeze and at < freeze:
            sh["freeze"] = max(0, min(50, freeze + count if count > 0 else freeze - min(-count, freeze - at)))
    charts = []
    for ch in sh.get("charts") or []:
        new_range = shift_range_text(ch.get("range", ""), axis, at, count)
        if new_range:
            charts.append({**ch, "range": new_range})
    sh["charts"] = charts
    cfs = []
    for cf in sh.get("cf") or []:
        new_range = shift_range_text(cf.get("range", ""), axis, at, count)
        if new_range:
            cfs.append({**cf, "range": new_range})
    sh["cf"] = cfs
    return sh


def shift_book(book: dict[str, Any], index: int, axis: str, at: int, count: int) -> dict[str, Any]:
    """Insert / delete rows or columns of sheet ``index`` of a workbook; formulas on EVERY sheet that refer to that
    sheet follow (``=SUM(Sheet1!B2:B9)`` on another sheet grows to ``B2:B10`` too). Returns a new workbook."""
    import copy

    out = copy.deepcopy(book)
    sheets = out.get("sheets") or []
    sh = sheets[index]
    limit_key = "rows" if axis == "row" else "cols"
    if count < 0:
        count = -min(-count, max(0, int(sh[limit_key]) - at))
        if count == 0:
            return out
    target = sh.get("name") or None
    sheets[index] = shift_sheet(sh, axis, at, count)
    if target is None:
        return out
    for j, other in enumerate(sheets):
        if j == index:
            continue
        for cell in (other.get("cells") or {}).values():
            f = cell.get("f") if isinstance(cell, dict) else None
            if f and "!" in f:
                cell["f"] = shift_formula(f, axis, at, count, target=target, home=other.get("name") or None)
    return out


def used_bounds(cells: dict[str, Any]) -> tuple[int, int]:
    """(number of used columns, number of used rows) - 0 when empty."""
    max_c = max_r = 0
    for ref in cells:
        try:
            c, r = parse_ref(ref)
        except ValueError:
            continue
        max_c = max(max_c, c + 1)
        max_r = max(max_r, r + 1)
    return max_c, max_r


def sort_rows(sheet: dict[str, Any], col: int, *, desc: bool = False, header_rows: int = 1,
              values: dict[str, Any] | None = None) -> dict[str, Any]:
    """Sort the data rows (below ``header_rows``) by column ``col`` using computed values (``values`` = the sheet's
    values computed with its workbook, else computed here). Formulas move with their rows (relative references
    translated)."""
    import copy

    sh = copy.deepcopy(sheet)
    cells = sh.get("cells") or {}
    _, used_rows = used_bounds(cells)
    if used_rows <= header_rows + 1:
        return sh
    if values is None:
        values = evaluate_cells(cells)
    rows = list(range(header_rows, used_rows))

    def key(r: int) -> tuple:
        v = values.get(ref_str(col, r))
        if v is None or v == "":
            return (2, 0, "")  # blanks last
        if isinstance(v, Err):
            return (1, 0, v.code)
        if isinstance(v, bool):
            return (0, 2, float(v))
        if isinstance(v, (int, float)):
            return (0, 0, float(v))
        return (0, 1, str(v).lower())

    filled = [r for r in rows if key(r)[0] != 2]
    blanks = [r for r in rows if key(r)[0] == 2]
    ordered = sorted(filled, key=key, reverse=desc) + blanks
    by_row: dict[int, dict[str, dict[str, Any]]] = {}
    for ref, cell in cells.items():
        c, r = parse_ref(ref)
        by_row.setdefault(r, {})[index_to_col(c)] = cell
    new_cells = {ref: cell for ref, cell in cells.items() if parse_ref(ref)[1] < header_rows
                 or parse_ref(ref)[1] >= used_rows}
    for new_r, old_r in zip(rows, ordered, strict=True):
        for letters, cell in by_row.get(old_r, {}).items():
            moved = dict(cell)
            if moved.get("f"):
                moved["f"] = translate_formula(moved["f"], 0, new_r - old_r)
            new_cells[f"{letters}{new_r + 1}"] = moved
    sh["cells"] = new_cells
    return sh


# --------------------------------------------------------------------------- input parsing & display
_ISO_DATE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
EPOCH = date(1899, 12, 30)


def date_to_serial(d: date) -> float:
    return float((d - EPOCH).days)


def serial_to_date(n: float) -> date | None:
    try:
        return EPOCH + timedelta(days=math.floor(n))
    except (OverflowError, ValueError):
        return None


def parse_input(text: str) -> tuple[Any, str | None]:
    """What the user typed -> (value, suggested number format). Formulas are left to the caller."""
    s = text.strip()
    if s == "":
        return None, None
    up = s.upper()
    if up in ("TRUE", "FALSE"):
        return up == "TRUE", None
    m = _ISO_DATE.match(s)
    if m:
        try:
            return date_to_serial(date(int(m.group(1)), int(m.group(2)), int(m.group(3)))), "date"
        except ValueError:
            return s, None
    num = text_to_number(s)
    if num is not None:
        if s.endswith("%"):
            return num, "percent"
        if "$" in s:
            return num, "currency"
        return num, None
    return s, None


def display_value(v: Any, fmt: str | None = None) -> str:
    """Value -> text the way the grid shows it (used for CSV / text exports)."""
    if v is None:
        return ""
    if isinstance(v, Err):
        return v.code
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        x = float(v)
        fmt = fmt or "general"
        if fmt == "number":
            return f"{x:,.2f}"
        if fmt == "integer":
            return f"{int(Decimal(repr(x)).quantize(Decimal(1), rounding=ROUND_HALF_UP)):,}"
        if fmt == "currency":
            return f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}"
        if fmt == "percent":
            return f"{x * 100:.2f}%"
        if fmt == "date":
            d = serial_to_date(x)
            return d.isoformat() if d else number_text(x)
        if fmt == "text":
            return number_text(x)
        return number_text(float(f"{x:.10g}")) if x != 0 else "0"
    return str(v)
