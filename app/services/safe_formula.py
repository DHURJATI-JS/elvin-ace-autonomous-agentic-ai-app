"""Safe arithmetic formulas for limits written in ``.env``: ``MEDIA_VIDEO_MAX_MINUTES="clamp(vram_gb * 2, 2, 60)"``.

The text is parsed with :mod:`ast` and walked against a strict whitelist - it is never given to ``eval``:

* numbers (int / float literals; no booleans, strings or complex numbers);
* the names the caller passes in (the device variables: ``ram_gb``, ``vram_gb``, ``cpu_cores``, ``cpu_threads``,
  ``disk_free_gb``, ``gpu``);
* the functions ``min``, ``max``, ``clamp(x, lo, hi)``, ``round(x[, digits])``, ``floor``, ``ceil``;
* ``+ - * / // % **`` and parentheses.

Everything else - attribute access, subscripts, lambdas, comprehensions, keyword arguments, unknown names or
functions - raises :class:`FormulaError`. Exponents are capped and every intermediate result must stay finite and
below :data:`MAX_MAGNITUDE`, so a formula can never hang or exhaust memory. A plain number is a valid formula too.
"""

from __future__ import annotations

import ast
import math
from collections.abc import Callable, Mapping
from typing import Any

#: Device variables a limit formula may use (see app/services/device_profile.py).
DEVICE_VARIABLES = ("ram_gb", "vram_gb", "cpu_cores", "cpu_threads", "disk_free_gb", "gpu")
MAX_CHARS = 300
MAX_NODES = 120
MAX_EXPONENT = 64.0
MAX_MAGNITUDE = 1e12


class FormulaError(ValueError):
    """The formula is not valid or uses something outside the whitelist."""


def _clamp(value: float, low: float, high: float) -> float:
    if low > high:
        raise FormulaError("clamp(x, lo, hi) needs lo <= hi")
    return min(max(value, low), high)


def _round(value: float, digits: float = 0) -> float:
    if digits != int(digits) or not 0 <= digits <= 6:
        raise FormulaError("round(x, digits) takes 0 to 6 digits")
    return float(round(value, int(digits)))


#: name -> (function, smallest arg count, largest arg count)
FUNCTIONS: dict[str, tuple[Callable[..., float], int, int]] = {
    "min": (min, 2, 16),
    "max": (max, 2, 16),
    "clamp": (_clamp, 3, 3),
    "round": (_round, 1, 2),
    "floor": (lambda x: float(math.floor(x)), 1, 1),
    "ceil": (lambda x: float(math.ceil(x)), 1, 1),
}

_BINOPS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: float(a // b),
    ast.Mod: lambda a, b: a % b,
    ast.Pow: lambda a, b: a**b,
}


def _checked(value: Any) -> float:
    if isinstance(value, complex) or not isinstance(value, (int, float)) or isinstance(value, bool):
        raise FormulaError("the result is not a real number")
    value = float(value)
    if not math.isfinite(value) or abs(value) > MAX_MAGNITUDE:
        raise FormulaError("a value in the formula is too large")
    return value


def _eval(node: ast.AST, names: Mapping[str, float]) -> float:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise FormulaError(f"only numbers are allowed, not {type(node.value).__name__}")
        return _checked(node.value)
    if isinstance(node, ast.Name):
        if node.id not in names:
            raise FormulaError(f"unknown name '{node.id}' (allowed: {', '.join(sorted(names))})")
        return _checked(names[node.id])
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _eval(node.operand, names)
        return value if isinstance(node.op, ast.UAdd) else -value
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        left, right = _eval(node.left, names), _eval(node.right, names)
        if isinstance(node.op, ast.Pow) and (abs(right) > MAX_EXPONENT or (left == 0 and right < 0)):
            raise FormulaError(f"exponents are limited to ±{MAX_EXPONENT:g}")
        if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and right == 0:
            raise FormulaError("division by zero")
        try:
            return _checked(_BINOPS[type(node.op)](left, right))
        except (OverflowError, ValueError, ZeroDivisionError) as exc:
            raise FormulaError(f"arithmetic error: {exc}") from exc
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS:
            raise FormulaError(f"only these functions are allowed: {', '.join(FUNCTIONS)}")
        if node.keywords:
            raise FormulaError("keyword arguments are not allowed")
        fn, low, high = FUNCTIONS[node.func.id]
        if not low <= len(node.args) <= high or any(isinstance(a, ast.Starred) for a in node.args):
            raise FormulaError(f"{node.func.id}() takes {low}" + (f" to {high}" if high != low else "")
                               + " arguments")
        args = [_eval(a, names) for a in node.args]
        return _checked(fn(*args))
    raise FormulaError(f"{type(node).__name__} is not allowed in a formula")


def parse(text: str) -> ast.Expression:
    """Parse and size-check a formula (no evaluation)."""
    text = str(text).strip().strip('"').strip("'").strip()
    if not text:
        raise FormulaError("the formula is empty")
    if len(text) > MAX_CHARS:
        raise FormulaError(f"the formula is longer than {MAX_CHARS} characters")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise FormulaError(f"syntax error: {exc.msg}") from exc
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise FormulaError("the formula is too long")
    return tree


def evaluate(formula: str | float, variables: Mapping[str, float] | None = None) -> float:
    """The value of ``formula`` with ``variables`` (names -> numbers). Raises :class:`FormulaError`."""
    if isinstance(formula, (int, float)) and not isinstance(formula, bool):
        return _checked(formula)
    names = {k: float(v) for k, v in (variables or {}).items()}
    return _eval(parse(str(formula)).body, names)


def evaluate_or(formula: str | None, default: str, variables: Mapping[str, float]) -> tuple[float, str, str]:
    """``(value, formula used, error)``: ``formula`` when it is valid, else ``default`` (``error`` says why)."""
    if formula is not None and str(formula).strip():
        try:
            return evaluate(formula, variables), str(formula).strip(), ""
        except FormulaError as exc:
            error = str(exc)
        return evaluate(default, variables), default, error
    return evaluate(default, variables), default, ""
