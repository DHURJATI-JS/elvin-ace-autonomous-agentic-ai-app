"""Exact answers to small sums, unit conversions and counting: no language model is involved.

"What's 23*17?" was answered "406" three times in a row, "Count the r's in 'strawberry'" with 6 (training, 2026-12-20).
A language model guesses such things; these functions work them out:

* :func:`calculate` - "17 times 23", "15% of 240", "(3 + 4) * 5 / 2", "square root of 144", "2^10", "240 + 19%", "round
  3.14159 to two decimals";
* :func:`convert` - "5 miles" to "km", "100 F" to "C", "3 cups" to "ml", "2 GB" to "MB";
* :func:`count` - how often a letter or word is in a text, and how many words, letters or characters it has;
* :func:`facts` - "is 97 a prime number?" ("No, 97 is a prime number", said the model), "is 84 divisible by 7?", "prime
  factors of 84", "lcm of 4 and 6", "if today is Wednesday, what day is it in 10 days?", "25% off $40", "a 20% tip on
  $45".

Every function raises :class:`NotExact` with a plain reason when it cannot answer. Numbers are ``Decimal`` with 50
digits; the text of a sum is parsed by Python's own parser, and only numbers and the functions listed here count."""

from __future__ import annotations

import ast
import math
from decimal import ROUND_HALF_UP, Decimal, DivisionByZero, InvalidOperation, localcontext
from typing import Any

import regex as re

__all__ = ["NotExact", "calculate", "convert", "count", "facts", "pretty"]

MAX_CHARS = 300
MAX_DIGITS = 60  # of a power or factorial: more is no answer anybody reads
PRECISION = 50


class NotExact(ValueError):
    """This is not something that can be worked out here."""


# =========================================================================== sums
#: Words of a sum -> signs. Longer ones first.
_WORDS: tuple[tuple[Any, str], ...] = tuple((re.compile(p, re.I), r) for p, r in (
    (r"(?<=\d),(?=\d{3}(?!\d))", ""), (r"[×✕·]", "*"), (r"(?<=[\d)])\s*[xX]\s*(?=[\d(])", "*"), (r"[÷∶]", "/"),
    (r"[−–—]", "-"), (r"\^", "**"), (r"²", "**2"), (r"³", "**3"), (r"√\s*(\d+(?:\.\d+)?)", r"sqrt(\1)"), (r"√", "sqrt"),
    (r"\bpercent(?:age)?\b|\bper\s+cent\b", "%"), (r"\bmultiplied\s+(?:by|with)\b|\btimes\b", "*"),
    (r"\bdivided\s+by\b|\bover\b", "/"), (r"\bplus\b|\badded\s+to\b", "+"), (r"\bminus\b|\bless\b", "-"),
    (r"\bto\s+the\s+power\s+(?:of\s+)?|\braised\s+to\s+(?:the\s+)?(?:power\s+(?:of\s+)?)?", "**"),
    (r"\bsquared\b", "**2"), (r"\bcubed\b", "**3"),
    (r"\b(?:the\s+)?square\s+root\s+of\s+(\d+(?:\.\d+)?)", r"sqrt(\1)"), (r"\b(?:the\s+)?square\s+root\s+of\b", "sqrt"),
    (r"\b(?:the\s+)?cube\s+root\s+of\s+(\d+(?:\.\d+)?)", r"cbrt(\1)"), (r"\b(?:the\s+)?cube\s+root\s+of\b", "cbrt"),
    (r"\b(?:a\s+)?half\s+of\b", "0.5*"), (r"\b(?:a\s+)?third\s+of\b", "(1/3)*"),
    (r"\b(?:a\s+)?quarter\s+of\b", "0.25*"),
    (r"\btwice\b|\bdouble\b", "2*"), (r"(\d+)\s*!", r"factorial(\1)"), (r"\bmod(?:ulo)?\b", "@"), (r"\bpi\b|π", "pi"),
    (r"[$€£₹¥]\s*(?=\d)", ""), (r"=+\s*\??\s*$", "")))
#: "What is 17 x 23?", "please calculate ...": the question around the sum
_ASK = re.compile(r"^\W*(?:(?:please|hey|ok(?:ay)?|so|and|now)\W+)?(?:(?:can|could)\s+you\s+(?:please\s+)?)?"
                  r"(?:what(?:['’]?s|\s+is|\s+are|\s+does)?|how\s+much\s+(?:is|are)|calculate|compute|work\s+out|solve|"
                  r"evaluate|tell\s+me|give\s+me)\s+"
                  r"(?=[\d(√$€£₹-]|the\b|a\b|half|square|cube|sqrt|round|twice|double)", re.I)
_PLACES = {"zero": 0, "no": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
_ROUND = re.compile(r"^round(?:ed)?\s+(?P<n>-?\d[\d.,]*)\s+to\s+"
                    r"(?:(?P<p>\d|zero|no|one|two|three|four|five|six)\s+(?:decimals?|digits?|places?)\b.*|"
                    r"the\s+nearest\s+(?P<near>whole|integer|number|ten|hundred|thousand|tenth|hundredth|thousandth)\b.*|"
                    r"(?:a|an?)\s+(?:whole\s+number|integer))$", re.I)
_NEAREST = {"tenth": 1, "hundredth": 2, "thousandth": 3, "ten": -1, "hundred": -2, "thousand": -3}
_PERCENT_OF = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*(?:of|from|\*)\s*", re.I)
_PERCENT_MORE = re.compile(r"^(?P<base>.+?)\s*(?P<sign>[+-])\s*(?P<p>\d+(?:\.\d+)?)\s*%$")
_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_SAFE = re.compile(r"^(?:[\d\s.+\-*/()@,]|sqrt|cbrt|factorial|round|abs|pi|e|log10|log|ln|sin|cos|tan)+$")


def _number(value: float) -> Decimal:
    return Decimal(repr(value))


def _root(x: Decimal, n: int) -> Decimal:
    if n == 2:
        if x < 0:
            raise NotExact("the square root of a negative number is not a real number")
        return x.sqrt()
    sign, size = (-1 if x < 0 else 1), abs(x)
    near = Decimal(round(float(size) ** (1 / n)))
    return sign * (near if near ** n == size else _number(float(size) ** (1 / n)))


def _factorial(x: Decimal) -> Decimal:
    if x != int(x) or not 0 <= x <= 40:
        raise NotExact("a factorial needs a whole number from 0 to 40")
    return Decimal(math.factorial(int(x)))


_FUNCTIONS: dict[str, Any] = {
    "sqrt": lambda x: _root(x, 2), "cbrt": lambda x: _root(x, 3), "factorial": _factorial, "abs": abs,
    "log10": lambda x: x.log10(), "log": lambda x: x.log10(), "ln": lambda x: x.ln(),
    "sin": lambda x: _number(round(math.sin(math.radians(float(x))), 15)),
    "cos": lambda x: _number(round(math.cos(math.radians(float(x))), 15)),
    "tan": lambda x: _number(round(math.tan(math.radians(float(x))), 15))}
_CONSTANTS = {"pi": Decimal("3.14159265358979323846264338327950288419716939937510"),
              "e": Decimal("2.71828182845904523536028747135266249775724709369995")}


def _power(a: Decimal, b: Decimal) -> Decimal:
    if a and abs(float(b) * math.log10(abs(float(a)) or 1)) > MAX_DIGITS:
        raise NotExact("the result has too many digits")
    if b != int(b) and a < 0:
        raise NotExact("that power is not a real number")
    return a ** b


def _value(node: ast.AST) -> Decimal:
    if isinstance(node, ast.Expression):
        return _value(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, int | float) and not isinstance(node.value, bool):
        return Decimal(str(node.value))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
        return -_value(node.operand) if isinstance(node.op, ast.USub) else _value(node.operand)
    if isinstance(node, ast.Name) and node.id in _CONSTANTS:
        return _CONSTANTS[node.id]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        args = [_value(a) for a in node.args]
        if node.func.id == "round" and len(args) in (1, 2):
            places = int(args[1]) if len(args) == 2 else 0
            return args[0].quantize(Decimal(1).scaleb(-min(max(places, 0), 20)), ROUND_HALF_UP)
        if node.func.id in _FUNCTIONS and len(args) == 1:
            return _FUNCTIONS[node.func.id](args[0])
    if isinstance(node, ast.BinOp):
        a, b = _value(node.left), _value(node.right)
        if isinstance(node.op, ast.Add):
            return a + b
        if isinstance(node.op, ast.Sub):
            return a - b
        if isinstance(node.op, ast.Mult):
            return a * b
        if isinstance(node.op, ast.Div | ast.MatMult) and b == 0:
            raise NotExact("dividing by zero has no result")
        if isinstance(node.op, ast.Div):
            return a / b
        if isinstance(node.op, ast.MatMult):  # "17 mod 5"
            return a - b * (a / b).to_integral_value("ROUND_FLOOR")
        if isinstance(node.op, ast.Pow):
            return _power(a, b)
    raise NotExact("this is not a plain sum")


def _signs(text: str) -> str:
    out = " ".join((text or "").split())
    for pattern, sign in _WORDS:
        out = pattern.sub(sign, out)
    out = out.strip(" .?!=:")
    more = _PERCENT_MORE.match(out)
    if more and "%" not in more.group("base"):
        out = f"({more.group('base')})*(1{more.group('sign')}{more.group('p')}/100)"
    out = _PERCENT_OF.sub(r"(\1/100)*", out)
    return _PERCENT.sub(r"(\1/100)", out)


def calculate(expression: str) -> dict[str, Any]:
    """Work out a sum. ``{"value", "text", "message"}``, e.g. "17 × 23 = 391"."""
    raw = _ASK.sub("", " ".join((expression or "").split()))
    if not raw or len(raw) > MAX_CHARS:
        raise NotExact("give one sum of at most 300 characters")
    if m := _ROUND.match(raw.strip(" .?!")):
        return _rounding(m)
    signs = _signs(raw)
    if not _SAFE.match(signs) or not re.search(r"\d", signs):
        raise NotExact("this is not a plain sum")
    try:
        with localcontext() as ctx:
            ctx.prec = PRECISION
            value = _value(ast.parse(signs.strip(), mode="eval"))
    except NotExact:
        raise
    except (DivisionByZero, ZeroDivisionError):
        raise NotExact("dividing by zero has no result") from None
    except (SyntaxError, InvalidOperation, OverflowError, ValueError, RecursionError, MemoryError):
        raise NotExact("this sum could not be read") from None
    shown = _readable(raw)
    return {"value": format(value, "f") if abs(value) < Decimal(10) ** 30 else str(value), "text": pretty(value),
            "message": f"{shown} {'≈' if _rounded(value) else '='} {pretty(value)}"}


def _rounding(m: Any) -> dict[str, Any]:
    number = Decimal(m.group("n").replace(",", "").rstrip("."))
    said = (m.group("p") or "").lower()
    places = int(said) if said.isdigit() else _PLACES.get(said, _NEAREST.get((m.group("near") or "").lower(), 0))
    step = Decimal(1).scaleb(-places)
    value = (number / step).quantize(Decimal(1), ROUND_HALF_UP) * step
    shown = f"{value:,.{max(places, 0)}f}"
    return {"value": format(value, "f"), "text": shown, "message": f"{m.group('n').rstrip('.')} rounded is {shown}"}


def _readable(text: str) -> str:
    out = re.sub(r"[\s.?=:]+$|(?<!\d)!+$", "", text.strip())
    for pattern, sign in ((r"\s*(?:\*|\btimes\b|\bmultiplied\s+(?:by|with)\b|(?<=\d)\s*[xX]\s*(?=\d))\s*", " × "),
                          (r"\s*(?:/|\bdivided\s+by\b)\s*", " ÷ "), (r"\s*\bplus\b\s*|\s*\+\s*", " + "),
                          (r"\s*\bminus\b\s*|(?<=[\d)])\s*-\s*", " − "), (r"\s*(?:\bpercent\b|\bper\s+cent\b)", "%")):
        out = re.sub(pattern, sign, out, flags=re.I)
    out = " ".join(out.split())
    return out[0].upper() + out[1:] if out else out


def _rounded(value: Decimal) -> bool:
    return value != value.quantize(Decimal(1).scaleb(-_places(value)), ROUND_HALF_UP)


def _places(value: Decimal) -> int:
    """Enough digits for a person: 2/3 -> 0.6667, 0.000123 -> 0.000123."""
    if value == 0 or abs(value) >= 1:
        return 4
    return min(20, 3 - value.adjusted())


def pretty(value: Decimal) -> str:
    """1234567.5 -> "1,234,567.5"."""
    if abs(value) >= Decimal(10) ** 30:
        return f"{value:.6E}".replace("E+", " × 10^")
    out = f"{value.quantize(Decimal(1).scaleb(-_places(value)), ROUND_HALF_UP):,f}"
    return (out.rstrip("0").rstrip(".") if "." in out else out).replace("-0", "0") if value == 0 else \
        (out.rstrip("0").rstrip(".") if "." in out else out)


# =========================================================================== units
def _units() -> dict[str, tuple[str, Decimal, str]]:
    """name -> (what it measures, size in the base unit, how it is written)"""
    table: dict[str, dict[str, tuple[str, str]]] = {
        "length": {"mm": ("0.001", "mm millimeter millimeters millimetre millimetres"),
                   "cm": ("0.01", "cm centimeter centimeters centimetre centimetres"),
                   "m": ("1", "m meter meters metre metres"),
                   "km": ("1000", "km kms kilometer kilometers kilometre kilometres"),
                   "in": ("0.0254", "in inch inches \" ″"), "ft": ("0.3048", "ft foot feet ' ′"),
                   "yd": ("0.9144", "yd yard yards"), "mi": ("1609.344", "mi mile miles"),
                   "nmi": ("1852", "nmi nauticalmile nauticalmiles")},
        "weight": {"mg": ("0.000001", "mg milligram milligrams"), "g": ("0.001", "g gram grams gramme grammes"),
                   "kg": ("1", "kg kgs kilo kilos kilogram kilograms"), "t": ("1000", "t tonne tonnes"),
                   "oz": ("0.028349523125", "oz ounce ounces"), "lb": ("0.45359237", "lb lbs pound pounds"),
                   "st": ("6.35029318", "st stone stones")},
        "volume": {"ml": ("0.001", "ml milliliter milliliters millilitre millilitres"),
                   "cl": ("0.01", "cl centiliter centilitre"), "l": ("1", "l liter liters litre litres"),
                   "m³": ("1000", "m3 m³"), "tsp": ("0.00492892159375", "tsp teaspoon teaspoons"),
                   "tbsp": ("0.01478676478125", "tbsp tablespoon tablespoons"), "cup": ("0.2365882365", "cup cups"),
                   "fl oz": ("0.0295735295625", "floz fluidounce fluidounces"), "pt": ("0.473176473", "pt pint pints"),
                   "qt": ("0.946352946", "qt quart quarts"), "gal": ("3.785411784", "gal gallon gallons")},
        "area": {"m²": ("1", "m2 m² sqm squaremeter squaremeters squaremetre squaremetres"),
                 "km²": ("1000000", "km2 km² sqkm squarekilometer squarekilometers squarekilometres"),
                 "ha": ("10000", "ha hectare hectares"), "acre": ("4046.8564224", "acre acres"),
                 "ft²": ("0.09290304", "ft2 ft² sqft squarefoot squarefeet"),
                 "mi²": ("2589988.110336", "mi2 mi² sqmi squaremile squaremiles")},
        "time": {"s": ("1", "s sec secs second seconds"), "min": ("60", "min mins minute minutes"),
                 "h": ("3600", "h hr hrs hour hours"), "day": ("86400", "day days"), "week": ("604800", "week weeks")},
        "speed": {"km/h": ("1", "km/h kmh kph kilometersperhour"), "mph": ("1.609344", "mph mi/h milesperhour"),
                  "m/s": ("3.6", "m/s mps meterspersecond"), "knot": ("1.852", "kn knot knots")},
        "data": {"B": ("1", "b byte bytes"), "KB": ("1000", "kb kilobyte kilobytes"),
                 "MB": ("1000000", "mb megabyte megabytes"), "GB": ("1000000000", "gb gigabyte gigabytes"),
                 "TB": ("1000000000000", "tb terabyte terabytes"), "KiB": ("1024", "kib"), "MiB": ("1048576", "mib"),
                 "GiB": ("1073741824", "gib"), "TiB": ("1099511627776", "tib")},
        "energy": {"J": ("1", "j joule joules"), "kJ": ("1000", "kj kilojoule kilojoules"),
                   "cal": ("4.184", "cal smallcalorie"),
                   "kcal": ("4184", "kcal calorie calories kilocalorie kilocalories"),
                   "kWh": ("3600000", "kwh kilowatthour kilowatthours")},
        "temperature": {"°C": ("1", "c °c celsius degreescelsius degreesc centigrade"),
                        "°F": ("1", "f °f fahrenheit degreesfahrenheit degreesf"), "K": ("1", "k kelvin kelvins")}}
    return {name: (kind, Decimal(size), unit) for kind, units in table.items() for unit, (size, names) in units.items()
            for name in names.split()}


UNITS = _units()


def _unit(name: str) -> tuple[str, Decimal, str]:
    key = re.sub(r"[\s.]+", "", (name or "").strip().lower())
    found = UNITS.get(key) or UNITS.get(key.removeprefix("degrees").removeprefix("degree"))
    if found is None:
        raise NotExact(f"I don't know the unit “{(name or '').strip()[:30]}”")
    return found


def _kelvin(value: Decimal, unit: str) -> Decimal:
    if unit == "K":
        return value
    return value + Decimal("273.15") if unit == "°C" else (value - 32) * 5 / 9 + Decimal("273.15")


def _from_kelvin(value: Decimal, unit: str) -> Decimal:
    if unit == "K":
        return value
    return value - Decimal("273.15") if unit == "°C" else (value - Decimal("273.15")) * 9 / 5 + 32


def convert(value: Any, unit: str, to: str) -> dict[str, Any]:
    """``convert(5, "miles", "km")`` -> "5 mi = 8.0467 km"."""
    try:
        number = Decimal(str(value).replace(",", "").strip())
    except InvalidOperation:
        raise NotExact("the amount is not a number") from None
    if not number.is_finite() or abs(number) > Decimal(10) ** 18:
        raise NotExact("the amount is too large")
    (kind, size, short), (to_kind, to_size, to_short) = _unit(unit), _unit(to)
    if kind != to_kind:
        raise NotExact(f"{short} is a unit of {kind} and {to_short} one of {to_kind}: they cannot be converted")
    with localcontext() as ctx:
        ctx.prec = PRECISION
        exact = _from_kelvin(_kelvin(number, short), to_short) if kind == "temperature" else number * size / to_size
        out = exact.quantize(Decimal("0.01"), ROUND_HALF_UP) if kind == "temperature" else exact
        near = "≈" if out != exact or _rounded(out) else "="
        return {"value": format(exact, "f"), "unit": to_short, "text": _amount(out, to_short),
                "message": f"{_amount(number, short)} {near} {_amount(out, to_short)}"}


def _amount(number: Decimal, unit: str) -> str:
    plural = "s" if unit in ("cup", "day", "week", "acre", "knot") and number != 1 else ""
    return f"{pretty(number)} {unit}{plural}"


# =========================================================================== counting
_WORD = re.compile(r"[\p{L}\p{N}]+(?:['’\-][\p{L}\p{N}]+)*")


def count(text: str, what: str = "") -> dict[str, Any]:
    """How often ``what`` (a letter or a word) is in ``text``; without it the words, letters and characters."""
    given = (text or "").strip()
    if not given or len(given) > 200_000:
        raise NotExact("give a text to count in")
    shown = given if len(given) <= 60 else given[:57] + "…"
    sought = (what or "").strip()
    if not sought:
        words, letters = len(_WORD.findall(given)), sum(c.isalpha() for c in given)
        return {"words": words, "letters": letters, "characters": len(given),
                "message": f"“{shown}” has {words:,} {'word' if words == 1 else 'words'}, {letters:,} letters and "
                           f"{len(given):,} characters with spaces."}
    if len(sought) == 1:
        n = given.lower().count(sought.lower())
        name = f"the letter “{sought}”" if sought.isalpha() else f"“{sought}”"
    else:
        n = len(re.findall(rf"(?<![\p{{L}}\p{{N}}]){re.escape(sought)}(?![\p{{L}}\p{{N}}])", given, re.I))
        name = f"“{sought}”"
    times = {0: "not at all", 1: "once", 2: "twice"}.get(n, f"{n:,} times")
    return {"count": n, "message": f"{name[0].upper() + name[1:]} appears {times} in “{shown}”." if n else
            f"{name[0].upper() + name[1:]} is not in “{shown}”."}


# =========================================================================== whole numbers and weekdays
MAX_FACTOR = 10 ** 12  # larger numbers take too long to take apart
MAX_LISTED = 1000
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_DAY = "(?P<day>" + "|".join(_DAYS) + ")"
_SMALL = {w: n for n, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve".split())}  # noqa: SIM905
_N = r"(?P<n>\d{1,30})"


def _primes(n: int) -> list[tuple[int, int]]:
    """``[(prime, how often), ...]`` of a whole number above 1."""
    if n > MAX_FACTOR:
        raise NotExact("That number is too large to take apart here.")
    out: list[tuple[int, int]] = []
    d = 2
    while d * d <= n:
        times = 0
        while n % d == 0:
            n //= d
            times += 1
        if times:
            out.append((d, times))
        d += 1 if d == 2 else 2
    return [*out, (n, 1)] if n > 1 else out


def _product(parts: list[tuple[int, int]]) -> str:
    small = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
    return " × ".join(f"{p:,}" + (str(k).translate(small) if k > 1 else "") for p, k in parts)


def _listed(numbers: list[int]) -> str:
    said = [f"{n:,}" for n in numbers]
    return said[0] if len(said) == 1 else ", ".join(said[:-1]) + " and " + said[-1]


def _is_prime(m: Any) -> str:
    n, composite = int(m["n"]), m["what"].lower() == "composite"
    if n < 2:
        return f"No, {n} is neither prime nor composite." if composite or n else "No, 0 is not a prime number."
    parts = _primes(n)
    if parts == [(n, 1)]:
        why = f"{n:,} is a prime number: only 1 and {n:,} divide it."
        return ("No, " if composite else "Yes, ") + why
    return ("Yes, " if composite else "No, ") + f"{n:,} is {'a composite' if composite else 'not a prime'} number: " \
        f"{n:,} = {_product(parts)}."


def _parity(m: Any) -> str:
    n, asked = int(m["n"]), m["what"].lower()
    is_ = "even" if n % 2 == 0 else "odd"
    return f"{'Yes' if asked == is_ else 'No'}, {n:,} is {is_}."


def _divisible(m: Any) -> str:
    n, by = int(m["n"]), int(m["by"])
    if by == 0:
        raise NotExact("Nothing can be divided by zero.")
    whole, rest = divmod(n, by)
    if rest == 0:
        return f"Yes, {n:,} is divisible by {by:,}: {n:,} ÷ {by:,} = {whole:,}."
    return f"No, {n:,} is not divisible by {by:,}: {n:,} ÷ {by:,} = {whole:,} with a remainder of {rest:,}."


def _square(m: Any) -> str:
    n = int(m["n"])
    root = math.isqrt(n)
    if root * root == n:
        return f"Yes, {n:,} is a perfect square: {root:,} × {root:,}."
    return f"No, {n:,} is not a perfect square: it lies between {root:,}² = {root * root:,} and {root + 1:,}² = " \
        f"{(root + 1) ** 2:,}."


def _factors(m: Any) -> str:
    n = int(m["n"])
    if n < 1:
        raise NotExact("Only whole numbers from 1 have factors.")
    parts = _primes(n)
    if m["prime"]:
        if len(parts) == 1 and parts[0][1] == 1:
            return f"{n:,} is a prime number, so it is its only prime factor."
        return f"{n:,} = {_product(parts)}" if parts else "1 has no prime factors."
    found = [1]
    for prime, times in parts:
        found = [f * prime ** k for f in found for k in range(times + 1)]
    if len(found) > 200:
        raise NotExact("That number has too many factors to list.")
    return f"The factors of {n:,} are {_listed(sorted(found))}."


def _common(m: Any) -> str:
    numbers = [int(x) for x in re.findall(r"\d+", m["list"])]
    if len(numbers) < 2 or min(numbers) < 1 or max(numbers) > 10 ** 15:
        raise NotExact("Give two or more whole numbers above zero.")
    least = m["what"].lower().startswith(("lcm", "least", "lowest", "smallest"))
    value = math.lcm(*numbers) if least else math.gcd(*numbers)
    return f"The {'least common multiple' if least else 'greatest common divisor'} of {_listed(numbers)} is {value:,}."


def _prime_list(m: Any) -> str:
    last = int(m["n"]) - (0 if m["upto"] else 1)
    if not 2 <= last <= MAX_LISTED:
        raise NotExact(f"I list the prime numbers up to {MAX_LISTED:,}.")
    found = [n for n in range(2, last + 1) if all(n % d for d in range(2, math.isqrt(n) + 1))]
    return f"The prime numbers {'up to' if m['upto'] else 'below'} {int(m['n']):,} are {_listed(found)}."


def _weekday(m: Any) -> str:
    start = next(i for i, d in enumerate(_DAYS) if d.lower() == m["day"].lower())
    word = m["many"].lower()
    many = _SMALL[word] if word in _SMALL else int(word)
    days = many * (7 if m["unit"].lower().startswith("week") else 1)
    back = bool(re.search(r"\b(?:ago|before|was\s+it|earlier)\b", m.string, re.I))
    weeks, rest = divmod(days, 7)
    name = _DAYS[(start - days if back else start + days) % 7]
    part = f"{weeks} week{'s' if weeks != 1 else ''}" + (f" and {rest} day{'s' if rest != 1 else ''}" if rest else "")
    why = f" ({days} days are {part})" if weeks and m["unit"].lower().startswith("day") else ""
    return f"**{name}**: {m['many']} {m['unit']} {'before' if back else 'after'} {_DAYS[start]}{why}."


def _money(value: Decimal, sign: str, word: str) -> str:
    """An amount the way the user wrote it: "$30", "30 euros", "37.50"."""
    cents = value.quantize(Decimal("0.01"), ROUND_HALF_UP)
    number = f"{cents:,.0f}" if cents == cents.to_integral_value() else f"{cents:,.2f}"
    return f"{sign}{number}" + (f" {word}" if word else "")


def _off(m: Any) -> str:
    """"A shirt costs $40 and is 25% off": "The final price is ₹2,000", said the model three times (2026-12-20)."""
    price, percent = Decimal(m["price"]), Decimal(m["percent"])
    if percent > 100:
        raise NotExact("More than 100% cannot be taken off.")
    sign, word = m["sign"] or "", (m["word"] or "").strip()
    less = price * percent / 100
    return (f"**{_money(price - less, sign, word)}**: {m['percent']}% of {_money(price, sign, word)} is "
            f"{_money(less, sign, word)}, and that comes off the price.")


def _tip(m: Any) -> str:
    bill, percent = Decimal(m["price"]), Decimal(m["percent"])
    sign, word = m["sign"] or "", (m["word"] or "").strip()
    tip = bill * percent / 100
    return (f"The tip is **{_money(tip, sign, word)}** ({m['percent']}% of {_money(bill, sign, word)}), together "
            f"{_money(bill + tip, sign, word)}.")


_PRICE = (r"(?P<sign>[$€£₹¥]?)\s*(?P<price>\d{1,12}(?:\.\d{1,4})?)\s*"
          r"(?P<word>dollars?|euros?|pounds?|rupees?|usd|eur|gbp|inr)?")
_RATE = r"(?P<percent>\d{1,3}(?:\.\d{1,3})?)\s*(?:%|percent|per\s+cent)"
_HOW_MUCH = (r"(?:what(?:['’]?s|\s+is|\s+will|\s+do)|how\s+much)\b[^?\d%]{0,60}\b"
             r"(?:price|cost|costs|pay|be|is\s+it|now|total)\b[^?\d%]{0,30}")
_MANY = r"(?P<many>\d{1,6}|" + "|".join(_SMALL) + r")\s+(?P<unit>days?|weeks?)"
_WHICH_DAY = r"(?:what|which)\s+(?:day(?:\s+of\s+the\s+week)?|weekday)\b"
_FACTS: tuple[tuple[Any, Any], ...] = tuple((re.compile(p, re.I), f) for p, f in (
    (rf"^(?:is|if|whether)\s+{_N}\s+(?:is\s+)?(?:a\s+)?(?P<what>prime|composite)(?:\s+number)?$", _is_prime),
    (rf"^(?:is|if|whether)\s+{_N}\s+(?:is\s+)?(?:an?\s+)?(?P<what>even|odd)(?:\s+number)?$", _parity),
    (rf"^(?:is|if|whether)\s+{_N}\s+(?:is\s+)?(?:divisible\s+by|a\s+multiple\s+of)\s+(?P<by>\d{{1,30}})$", _divisible),
    (rf"^(?:is|if|whether)\s+{_N}\s+(?:is\s+)?a\s+(?:perfect\s+square|square\s+number)$", _square),
    (rf"^(?:what\s+are\s+)?(?:all\s+)?(?:the\s+)?(?P<prime>prime\s+)?(?:factors?|divisors?|factori[sz]ation)\s+of\s+"
     rf"{_N}$", _factors),
    (r"^(?:what\s+is\s+)?(?:the\s+)?(?P<what>gcd|hcf|lcm|greatest\s+common\s+(?:divisor|factor|denominator)|highest\s+"
     r"common\s+(?:factor|divisor)|(?:least|lowest|smallest)\s+common\s+multiple)\s+(?:of|for)\s+"
     r"(?P<list>\d{1,16}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s+)\d{1,16}){1,9})$", _common),
    (rf"^(?:what\s+are\s+)?(?:all\s+)?(?:the\s+)?primes?(?:\s+numbers?)?\s+"
     rf"(?:(?P<upto>up\s+to)|below|under|less\s+than)\s+{_N}$", _prime_list),
    (rf"^(?:if\s+)?(?:today\s+is|today['’]?s|it['’]?s|it\s+is)\s+(?:a\s+)?{_DAY}\b(?:\s+today)?[\s,.;:]*"
     rf"(?:and\s+|so\s+|then\s+)?{_WHICH_DAY}[^\d]{{0,60}}?\b{_MANY}\b(?:\s+(?:from\s+(?:now|today)|later|after(?:\s+that)?|ago|before|earlier))?$",
     _weekday),
    (rf"^{_WHICH_DAY}[^\d]{{0,40}}?\b{_MANY}\s+(?:from|after|before)\s+(?:a\s+)?{_DAY}$", _weekday),
    (rf"^[^\d%$€£₹¥]{{2,60}}?\b(?:costs?|is|was|for|at)\s+{_PRICE}\b[\s,;.]*(?:and|but|with|now)?\s*(?:it\s+)?"
     rf"(?:is|has|gets?|comes\s+with)?\s*(?:now\s+)?(?:an?\s+)?{_RATE}\s*(?:off|discount|cheaper)[\s,;.!]*{_HOW_MUCH}$",
     _off),
    (rf"^(?:what(?:['’]?s|\s+is)\s+|how\s+much\s+is\s+)?(?:an?\s+)?{_RATE}\s*(?:off|discount)\s+(?:of|on|from)?\s*"
     rf"{_PRICE}$", _off),
    (rf"^(?:what(?:['’]?s|\s+is)\s+|how\s+much\s+is\s+)?(?:an?\s+)?{_RATE}\s*tip\s+(?:of|on|for)\s+(?:an?\s+)?"
     rf"{_PRICE}(?:\s+bill)?$", _tip)))
_FACT_LEAD = re.compile(r"^(?:(?:please|hey|so|and|ok(?:ay)?|quick\s+question)\W+)*(?:(?:can|could)\s+you\s+)?"
                        r"(?:(?:please\s+)?(?:tell\s+me|check|list|show\s+me|give\s+me|find|name)\s+)?", re.I)


def facts(question: str) -> dict[str, Any]:
    """The answer to a question about whole numbers or weekdays, as a sentence."""
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", " ".join((question or "").split()))[:MAX_CHARS].strip(" ?!.")
    text = _FACT_LEAD.sub("", text)
    for pattern, work in _FACTS:
        m = pattern.match(text)
        if m is not None:
            return {"message": work(m)}
    raise NotExact("I can only answer questions about whole numbers, weekdays, discounts and tips here.")
