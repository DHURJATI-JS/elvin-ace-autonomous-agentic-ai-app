"""Values of the user's data tables (app/services/data_tables.py): the column types; numbers, money, dates and periods
the way people write them; the type of a column found from its values; and tables read out of plain text ("rent 500,
food 300", a pasted CSV or Markdown table). Pure functions: nothing here touches the database."""

from __future__ import annotations

import calendar
import csv
import io
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import regex as re

TEXT, NUMBER, DATE, CURRENCY, YES_NO = "text", "number", "date", "currency", "yes/no"
TYPES = (TEXT, NUMBER, DATE, CURRENCY, YES_NO)
_TYPE_WORDS = {
    TEXT: ("string", "str", "varchar", "char", "category", "name", "note", "notes", "url", "email", "phone", "id"),
    NUMBER: ("int", "integer", "float", "decimal", "double", "numeric", "percent", "percentage", "quantity", "real"),
    DATE: ("datetime", "timestamp", "day", "time"),
    CURRENCY: ("money", "price", "amount", "cost"),
    YES_NO: ("bool", "boolean", "yesno", "yes-no", "yes_no", "checkbox", "flag", "true/false"),
}
_TYPE_OF = {word: kind for kind, words in _TYPE_WORDS.items() for word in words} | {kind: kind for kind in TYPES}
#: Cells that mean "nothing here" in files and pasted tables.
EMPTY_WORDS = frozenset({"", "-", "–", "—", "n/a", "na", "nan", "nat", "none", "null", "#n/a", "?"})
CELL_CHARS = 500
NAME_CHARS = 80
MAX_NUMBER = 1e15
#: The longest period ("from 1 March to 15 April 2026") and the longest "label amount" part that are read: the rules
#: look at every message, so long prose must be put aside at once.
PHRASE_CHARS = 60
ITEM_CHARS = 160


class CellError(ValueError):
    """A value that does not fit its column. The message is written for the user."""


def one_line(value: Any, limit: int = CELL_CHARS) -> str:
    return " ".join(str(value if value is not None else "").split())[:limit]


def column_type(value: Any) -> str:
    """The column type a word means ("money" -> currency, "bool" -> yes/no)."""
    word = one_line(value, 40).lower()
    kind = _TYPE_OF.get(word) or _TYPE_OF.get(word.split("(")[0].strip())
    if kind is None:
        raise CellError(f"“{word}” is not a column type. Use one of: {', '.join(TYPES)}.")
    return kind


# =========================================================================== numbers and money
_NUM = re.compile(r"(?P<sign>[-+])?\s*(?P<body>\d(?:[\d., ']*\d)?)\s*(?P<suffix>k|%)?", re.I)
#: A sign or word of money -> the currencies it can stand for (the first one is meant when nothing else tells).
_DOLLARS = ("USD", "AUD", "CAD", "NZD", "SGD", "HKD", "TWD", "MXN", "BRL", "ARS", "CLP", "COP", "JMD", "TTD", "FJD")
_RUPEES = ("INR", "LKR", "PKR", "NPR", "MUR", "SCR")
_KRONOR = ("SEK", "NOK", "DKK", "ISK")
_SIGNS: dict[str, tuple[str, ...]] = {
    "$": _DOLLARS, "dollar": _DOLLARS, "dollars": _DOLLARS, "bucks": _DOLLARS, "€": ("EUR",), "euro": ("EUR",),
    "euros": ("EUR",), "£": ("GBP",), "quid": ("GBP",), "¥": ("JPY", "CNY"), "yen": ("JPY",), "yuan": ("CNY",),
    "₹": ("INR",), "rs": _RUPEES, "rupee": _RUPEES, "rupees": _RUPEES, "₩": ("KRW",), "₽": ("RUB",), "₺": ("TRY",),
    "₫": ("VND",), "₦": ("NGN",), "₱": ("PHP",), "฿": ("THB",), "₪": ("ILS",), "₴": ("UAH",), "zł": ("PLN",),
    "kr": _KRONOR, "chf": ("CHF",),
}
_CODES = ("USD|EUR|GBP|JPY|CNY|INR|LKR|PKR|NPR|AUD|CAD|NZD|SGD|HKD|CHF|SEK|NOK|DKK|ISK|PLN|CZK|HUF|RON|BGN|TRY|RUB|UAH|"
          "ILS|AED|SAR|QAR|KWD|BHD|OMR|EGP|ZAR|NGN|KES|GHS|TZS|UGX|MAD|TND|MXN|BRL|ARS|CLP|COP|PEN|KRW|TWD|THB|VND|IDR|"
          "MYR|PHP|BDT|MMK|MVR|MUR|SCR|JMD|TTD|FJD")
_MARK = re.compile(r"(?P<sign>[$€£¥₹₩₽₺₫₦₱฿₪₴])|\b(?P<code>" + _CODES + r")\b|"
                   r"(?<![\p{L}])(?P<word>dollars?|bucks|euros?|quid|yen|yuan|rupees?|rs|zł|kr)(?![\p{L}])\.?", re.I)


def _tidy(value: float) -> int | float:
    if abs(value) >= MAX_NUMBER:
        raise CellError(f"{value:g} is too big a number to store.")
    return int(value) if value == int(value) else round(value, 10)


def parse_number(raw: Any) -> int | float | None:
    """ "1,234.50", "1.234,50", "1 234", "(50)", "5k", "15%" -> a number; None when it is not one."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float, Decimal)):
        return _tidy(float(raw)) if math.isfinite(float(raw)) else None
    text = str(raw).replace("\u00a0", " ").replace("\u202f", " ").replace("−", "-").strip()
    negative = text.startswith("(") and text.endswith(")")
    m = _NUM.fullmatch(text[1:-1].strip() if negative else text)
    if m is None:
        return None
    body = m.group("body").replace(" ", "").replace("'", "")
    if "," in body and "." in body:  # the last of the two is the decimal mark
        cut = max(body.rfind(","), body.rfind("."))
        body = body[:cut].replace(",", "").replace(".", "") + "." + body[cut + 1:]
    elif "," in body or body.count(".") > 1:
        groups = re.split(r"[.,]", body)
        if all(len(g) == 3 for g in groups[1:]) and 1 <= len(groups[0]) <= 3:
            body = "".join(groups)  # 1,234 = one thousand two hundred thirty-four
        elif "," in body and len(groups) == 2:
            body = ".".join(groups)  # 4,50
        else:
            return None
    try:
        value = float(body)
    except ValueError:
        return None
    if (m.group("suffix") or "").lower() == "k":
        value *= 1000
    return _tidy(-value if negative or m.group("sign") == "-" else value)


def read_money(raw: Any) -> tuple[int | float | None, tuple[str, ...]]:
    """(the amount, the currencies its sign or code can stand for - empty when it has none): "$4.50", "500 LKR"."""
    if not isinstance(raw, str):
        return parse_number(raw), ()
    found = _MARK.search(raw)
    if found is None:
        return parse_number(raw), ()
    if found.group("code"):
        codes: tuple[str, ...] = (found.group("code").upper(),)
    else:
        codes = _SIGNS[(found.group("sign") or found.group("word")).lower()]
    rest = (raw[:found.start()] + " " + raw[found.end():]).strip()
    rest = re.sub(r"^([-+(])\s+", r"\1", re.sub(r"\s+\)$", ")", rest))
    return parse_number(rest), codes


def money(amount: float | int, code: str) -> str:
    from app.services.currency import ZERO_DECIMAL

    return f"{code} {amount:,.{0 if code in ZERO_DECIMAL else 2}f}"


# =========================================================================== dates and periods
_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTHS |= {name.lower(): i for i, name in enumerate(calendar.month_abbr) if name} | {"sept": 9}
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|"
          r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_DAYS = {name.lower(): i for i, name in enumerate(calendar.day_name)}
_DAY = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
_CLOCK = r"(?:[T ,]+(?P<h>\d{1,2}):(?P<min>\d{2})(?::\d{2}(?:\.\d+)?)?\s*(?P<ap>am|pm)?(?:Z|[+-]\d{2}:?\d{2})?)?"
_ORD = r"(?:st|nd|rd|th)?"
_DATE_FORMS = [re.compile(rx, re.I) for rx in (
    r"(?P<y>\d{4})[-/.](?P<m>\d{1,2})[-/.](?P<d>\d{1,2})" + _CLOCK,
    r"(?P<a>\d{1,2})[-/.](?P<b>\d{1,2})[-/.](?P<y>\d{4}|\d{2})" + _CLOCK,
    rf"(?P<d>\d{{1,2}}){_ORD}[-\s]+(?:of\s+)?(?P<mon>{_MONTH})\.?(?:,?[-\s]+(?P<y>\d{{4}}))?" + _CLOCK,
    rf"(?P<mon>{_MONTH})\.?[-\s]+(?P<d>\d{{1,2}}){_ORD}(?:,?\s+(?P<y>\d{{4}}))?" + _CLOCK,
    rf"(?P<mon>{_MONTH})\.?[-\s,]+(?P<y>\d{{4}})",
    r"(?P<y>\d{4})-(?P<m>\d{1,2})",
    rf"(?P<mon>{_MONTH})\.?",
)]
#: A date inside a longer sentence: "coffee 4.50 on 3 March", "taxi 12 yesterday".
DATE_PHRASE = re.compile(
    r"(?<![\w.])(?:on\s+|from\s+|dated\s+)?(?P<when>today|yesterday|(?:last\s+|this\s+)?" + _DAY
    + r"|\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/.]\d{1,2}[/.]\d{2,4}|\d{1,2}" + _ORD + r"\s+(?:of\s+)?" + _MONTH
    + r"(?:\s+\d{4})?|" + _MONTH + r"\s+\d{1,2}" + _ORD + r"(?:,?\s+\d{4})?)(?![\w/])", re.I)


def _with_year(month: int, day: int, year: str | None, today: date) -> date:
    if year:
        y = int(year)
        return date(y + 2000 if y < 70 else y + 1900 if y < 100 else y, month, day)
    found = date(today.year, month, min(day, calendar.monthrange(today.year, month)[1]))
    # "28 December" said in January means the one that just passed
    return found if found <= today + timedelta(days=183) else found.replace(year=today.year - 1, day=min(
        day, calendar.monthrange(today.year - 1, month)[1]))


def parse_date(raw: Any, today: date, *, dayfirst: bool = True) -> str | None:
    """An ISO date ("2026-03-05", or with the time "2026-03-05T14:30") for a date as people write it, else None."""
    if isinstance(raw, datetime):
        return raw.date().isoformat() if (raw.hour, raw.minute) == (0, 0) else raw.isoformat()[:16]
    if isinstance(raw, date):
        return raw.isoformat()
    if not isinstance(raw, str):
        return None
    text = re.sub(r"^(?:on|the)\s+", "", " ".join(raw.lower().split()).strip(" ,."))
    words = {"today": 0, "yesterday": 1, "tomorrow": -1, "day before yesterday": 2}
    if text in words:
        return (today - timedelta(days=words[text])).isoformat()
    if m := re.fullmatch(r"(\d{1,3})\s+days?\s+ago", text):
        return (today - timedelta(days=int(m.group(1)))).isoformat()
    if m := re.fullmatch(rf"(?:(last|this|next)\s+)?({_DAY})", text):
        back = (today.weekday() - _DAYS[m.group(2)]) % 7
        if m.group(1) == "next":
            return (today + timedelta(days=7 - back)).isoformat()
        return (today - timedelta(days=back or (7 if m.group(1) == "last" else 0))).isoformat()
    text = re.sub(rf"^(?:{_DAY}|mon|tue|wed|thu|fri|sat|sun)[,.]?\s+(?=\S*\d|{_MONTH})", "", text)
    for form in _DATE_FORMS:
        m = form.fullmatch(text)
        if m is None:
            continue
        g = m.groupdict()
        try:
            if g.get("a"):
                a, b = int(g["a"]), int(g["b"])
                day, month = (a, b) if a > 12 or (dayfirst and b <= 12) else (b, a)
            else:
                month = _MONTHS[g["mon"]] if g.get("mon") else int(g["m"])
                day = int(g.get("d") or 1)
            found = _with_year(month, day, g.get("y"), today)
            if not g.get("h"):
                return found.isoformat()
            hour = int(g["h"]) % 12 + (12 if g["ap"] == "pm" else 0) if g.get("ap") else int(g["h"])
            if hour == 0 and int(g["min"]) == 0:
                return found.isoformat()
            return f"{found.isoformat()}T{datetime(2000, 1, 1, hour, int(g['min'])):%H:%M}"
        except (ValueError, KeyError):
            return None
    return None


def month_label(year: int, month: int) -> str:
    return f"{calendar.month_name[month]} {year}"


def _month(year: int, month: int) -> tuple[date, date, str]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1]), month_label(year, month)


def parse_period(raw: Any, today: date, *, dayfirst: bool = True) -> tuple[date, date, str] | None:
    """(first day, last day, label) of "March", "this month", "last 30 days", "2026", "Q1 2026", "since May" ..."""
    text = " ".join(str(raw or "")[:200].lower().split()).strip(" ,.?!")
    if len(text) > PHRASE_CHARS:
        return None
    text = re.sub(r"^(?:(?:in|during|for|over|within|on|of|from)\s+)?(?:the\s+)?", "", text)
    if text in ("today", "yesterday"):
        day = today - timedelta(days=text == "yesterday")
        return day, day, day.isoformat()
    if m := re.fullmatch(r"(this|last|previous|current)\s+(week|month|quarter|year)", text):
        back = m.group(1) in ("last", "previous")
        if m.group(2) == "week":
            start = today - timedelta(days=today.weekday() + (7 if back else 0))
            return start, start + timedelta(days=6), f"the week from {start.isoformat()}"
        if m.group(2) == "month":
            month = today.replace(day=1) - timedelta(days=1) if back else today
            return _month(month.year, month.month)
        if m.group(2) == "year":
            year = today.year - back
            return date(year, 1, 1), date(year, 12, 31), str(year)
        quarter = (today.year * 4 + (today.month - 1) // 3) - back
        return _quarter(quarter // 4, quarter % 4 + 1)
    if m := re.fullmatch(r"(?:last|past|previous)\s+(\d{1,3})\s+(day|week|month|year)s?", text):
        n, unit = int(m.group(1)), m.group(2)
        days = {"day": 1, "week": 7, "month": 30, "year": 365}[unit] * n
        return today - timedelta(days=max(days - 1, 0)), today, f"the last {n} {unit}{'s' if n != 1 else ''}"
    if m := re.fullmatch(r"(?:q([1-4])|(first|second|third|fourth|last)\s+quarter)(?:\s+(?:of\s+)?(\d{4}))?", text):
        number = int(m.group(1)) if m.group(1) else {"first": 1, "second": 2, "third": 3}.get(m.group(2), 4)
        return _quarter(int(m.group(3) or today.year), number)
    if m := re.fullmatch(rf"(?:(this|last)\s+)?({_MONTH})\.?(?:,?\s+(\d{{4}}))?", text):
        month = _MONTHS[m.group(2)]
        past = month > today.month or (month == today.month and m.group(1) == "last")
        return _month(int(m.group(3)) if m.group(3) else today.year - past, month)
    if m := re.fullmatch(r"(\d{4})-(\d{1,2})", text):
        return _month(int(m.group(1)), int(m.group(2))) if 1 <= int(m.group(2)) <= 12 else None
    if re.fullmatch(r"(?:19|20)\d{2}", text):
        return date(int(text), 1, 1), date(int(text), 12, 31), text
    if m := re.fullmatch(r"since\s+(.+)", text):
        start = parse_date(m.group(1), today, dayfirst=dayfirst)
        return (date.fromisoformat(start[:10]), today, f"since {start[:10]}") if start else None
    if m := re.fullmatch(r"(?:between\s+)?(.+?)\s+(?:and|to|until|till|-|–)\s+(.+)", text):
        first, last = (parse_period(p, today, dayfirst=dayfirst) for p in m.groups())
        if first and last and first[0] <= last[1]:
            return first[0], last[1], f"{first[0].isoformat()} to {last[1].isoformat()}"
        return None
    day_text = parse_date(text, today, dayfirst=dayfirst)
    if day_text is None:
        return None
    day = date.fromisoformat(day_text[:10])
    return day, day, day.isoformat()


def _quarter(year: int, number: int) -> tuple[date, date, str]:
    last = number * 3
    return date(year, last - 2, 1), date(year, last, calendar.monthrange(year, last)[1]), f"Q{number} {year}"


def bucket(day: str, unit: str) -> str:
    """The group a day belongs to: "2026-03-05" by month -> "2026-03", by week -> its Monday."""
    if unit == "year":
        return day[:4]
    if unit == "month":
        return day[:7]
    if unit == "week":
        d = date.fromisoformat(day[:10])
        return (d - timedelta(days=d.weekday())).isoformat()
    return day[:10]


# =========================================================================== one cell
_YES = frozenset({"yes", "y", "true", "1", "on", "done", "paid", "x", "✓", "✔", "✅"})
_NO = frozenset({"no", "n", "false", "0", "off", "not yet", "open", "unpaid", "✗", "✘", "❌"})


def coerce(value: Any, column: dict[str, Any], *, today: date, dayfirst: bool = True) -> Any:
    """``value`` as the column stores it (None = empty); :class:`CellError` when it does not fit the type."""
    if value is None or (isinstance(value, str) and not value.strip()) or (isinstance(value, float)
                                                                          and math.isnan(value)):
        return None
    if isinstance(value, (list, dict)):
        raise CellError(f"“{column['name']}” takes one value, not a list.")
    kind, where = column["type"], f"(column “{column['name']}”)"
    if kind == TEXT:
        if isinstance(value, bool):
            return "yes" if value else "no"
        if isinstance(value, float):
            value = _tidy(value)
        text = str(value).strip()
        if len(text) > CELL_CHARS:
            raise CellError(f"That text is too long {where}: {len(text)} characters, at most {CELL_CHARS}.")
        return text
    shown = f"“{one_line(value, 60)}”"
    if kind == YES_NO:
        if isinstance(value, bool):
            return value
        word = one_line(value, 20).lower()
        if word not in _YES | _NO:
            raise CellError(f"{shown} is not yes or no {where}.")
        return word in _YES
    if kind == DATE:
        found = parse_date(value, today, dayfirst=dayfirst)
        if found is None:
            raise CellError(f"{shown} is not a date {where}. Write it like 2026-03-31.")
        return found
    if kind == NUMBER:
        number = parse_number(value)
        if number is None:
            raise CellError(f"{shown} is not a number {where}.")
        return number
    amount, codes = read_money(value)
    if amount is None:
        raise CellError(f"{shown} is not an amount of money {where}.")
    if codes and column.get("currency") not in codes:
        raise CellError(f"{shown} is in {codes[0]}, but the column “{column['name']}” is in {column.get('currency')}.")
    return amount


def shown(value: Any, column: dict[str, Any]) -> str:
    """The value as text for people ("EUR 300.00", "yes", "2026-03-05 14:30")."""
    if value is None:
        return ""
    if column["type"] == YES_NO:
        return "yes" if value else "no"
    if column["type"] == CURRENCY and isinstance(value, (int, float)):
        return money(value, column.get("currency") or "USD")
    if column["type"] == DATE:
        return str(value).replace("T", " ")
    if isinstance(value, (int, float)):
        return plain_number(value)
    return str(value)


def plain_number(value: float | int) -> str:
    return str(value) if isinstance(value, int) else f"{value:.6f}".rstrip("0").rstrip(".")


# =========================================================================== the type of a column
_MONEY_NAME = re.compile(r"\b(?:amount|price|cost|costs|spend|spent|spending|budget|salary|income|expenses?|paid|fees?|"
                         r"revenue|sales|profit|balance|wage|payment|rent|bill|money|value)\b", re.I)
_CODE_NAME = re.compile(r"\b(?:id|code|sku|zip|postcode|postal|phone|tel|mobile|account|iban|ref|reference|serial)\b",
                        re.I)
_DATE_LIKE = re.compile(r"\d.*[-/.\s:].*\d|\d.*" + _MONTH + "|" + _MONTH + r".*\d", re.I)


def is_empty(value: Any) -> bool:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return True
    return isinstance(value, str) and value.strip().lower() in EMPTY_WORDS


def day_first(values: Sequence[Any], default: bool = True) -> bool:
    """Is 03/04 the 3rd of April? Told by a value like 25/04 or 04/25 in the same column, else ``default``."""
    for value in values:
        m = re.match(r"\s*(\d{1,2})[-/.](\d{1,2})[-/.]\d{2,4}\b", value) if isinstance(value, str) else None
        if m and (int(m.group(1)) > 12) != (int(m.group(2)) > 12):
            return int(m.group(1)) > 12
    return default


def infer_column(name: str, values: Sequence[Any], *, today: date, currency: str,
                 dayfirst: bool = True) -> tuple[dict[str, Any], str | None]:
    """(``{"name", "type", "currency"?}``, why it became text although it looked like something else - or None). A type
    is chosen only when EVERY filled cell fits it, so nothing is lost."""
    column: dict[str, Any] = {"name": name, "type": TEXT}
    filled = [v for v in values if not is_empty(v)]
    if not filled:
        if _MONEY_NAME.search(name):
            return {**column, "type": CURRENCY, "currency": currency}, None
        return {**column, "type": DATE} if re.search(r"\b(?:date|day|when)\b", name, re.I) else column, None
    if all(isinstance(v, bool) or (isinstance(v, str) and v.strip().lower() in ("yes", "no", "true", "false"))
           for v in filled):
        return {**column, "type": YES_NO}, None
    coded = _CODE_NAME.search(name) or any(isinstance(v, str) and re.match(r"\s*(?:0\d|\+\d)", v)
                                           and "." not in v for v in filled)
    if not coded:
        amounts = [read_money(v) for v in filled]
        bad = next((i for i, (n, _) in enumerate(amounts) if n is None), None)
        if bad is None:
            marks = [codes for _, codes in amounts if codes]
            if marks:
                common = set(marks[0]).intersection(*map(set, marks[1:]))
                if not common:
                    return column, f"“{name}” mixes currencies, so it is kept as text"
                code = currency if currency in common else next(c for c in marks[0] if c in common)
                return {**column, "type": CURRENCY, "currency": code}, None
            if _MONEY_NAME.search(name) and not any(isinstance(v, str) and "%" in v for v in filled):
                return {**column, "type": CURRENCY, "currency": currency}, None
            return {**column, "type": NUMBER}, None
        if len(filled) >= 5 and sum(n is None for n, _ in amounts) <= len(filled) * 0.1:
            return column, f"“{name}” has “{one_line(filled[bad], 30)}” between its numbers, so it is kept as text"
    order = day_first(filled, dayfirst)
    if all(isinstance(v, (date, datetime)) or (isinstance(v, str) and _DATE_LIKE.search(v)
                                               and parse_date(v, today, dayfirst=order)) for v in filled):
        return {**column, "type": DATE}, None
    return column, None


# =========================================================================== tables in plain text
@dataclass(frozen=True)
class Item:
    """One thing with an amount: "coffee 4.50 on Monday"."""

    label: str
    amount: str
    when: str | None = None


_AMOUNT = (r"[-+]?(?:(?:[$€£¥₹₩₽₺₫₦₱฿₪₴]|\b(?:" + _CODES + r"|rs\.?)\b\.?)\s*)?\d[\d.,]*(?:\s?k\b)?(?:\s*(?:"
           r"[$€£¥₹₩₽₺₫₦₱฿₪₴]|(?:" + _CODES + r"|dollars?|bucks|euros?|rupees?|rs|quid|yen|kr)\b))?")
_LABEL_FIRST = re.compile(r"(?P<label>[^\d\n]*\p{L}[^\d\n]*?)\s*(?:[:=–—-]|→|\b(?:is|was|for|at|costs?|of|to))?\s*"
                          rf"(?P<amount>{_AMOUNT})", re.I)
_AMOUNT_FIRST = re.compile(rf"(?P<amount>{_AMOUNT})\s*(?:(?:for|on|to|as|[:=-])\s+)?(?:(?:the|a|an|my)\s+)?"
                           r"(?P<label>[^\d\n]*\p{L}[^\d\n]*)", re.I)
_BULLET = re.compile(r"^\s*(?:[-*•·]\s+|\d+[.)]\s+)")


def parse_item(part: str) -> Item | None:
    """ "coffee 4.50", "rent: $500", "20 for lunch yesterday" -> an item, else None."""
    if len(part) > ITEM_CHARS:
        return None
    text, when = _BULLET.sub("", part).strip(" .;,"), None
    text = re.sub(r"(?<=\d)\s*(?:(?:a|per|each|every|/)\s*(?:day|week|month|year)|monthly|weekly|yearly)$", "", text,
                  flags=re.I)
    if found := DATE_PHRASE.search(text):
        rest = " ".join((text[:found.start()] + " " + text[found.end():]).split()).strip(" ,.-")
        if re.search(r"\d", rest) and re.search(r"\p{L}{2}", rest):  # (in "Monday 30" the day is the label)
            text, when = rest, found.group("when")
    m = _LABEL_FIRST.fullmatch(text) or _AMOUNT_FIRST.fullmatch(text)
    if m is None or read_money(m.group("amount").rstrip(".,"))[0] is None:
        return None
    label = re.sub(r"^(?:and|then|plus|also|my|the|a|an)\s+", "", m.group("label").strip(" :=-–—,."), flags=re.I)
    return Item(label[:CELL_CHARS], m.group("amount").strip(" .,"), when) if re.search(r"\p{L}", label) else None


def parse_items(text: str) -> list[Item] | None:
    """Every part of "rent 500, food 300 and transport 80" as an item; None when a part is not one."""
    out: list[Item] = []
    for part in re.split(r"\s*(?:[;\n]|,(?!\d{3}(?!\d))(?=\s|\D))\s*", text.strip()):
        if not part.strip(" .,"):
            continue
        item = parse_item(part)
        if item is not None:
            out.append(item)
            continue
        halves = re.split(r"\s+(?:and|plus|&)\s+", part, flags=re.I)
        if len(halves) < 2:
            return None
        for half in halves:
            item = parse_item(half)
            if item is None:
                return None
            out.append(item)
    return out or None


def _markdown(lines: list[str]) -> list[list[str]] | None:
    rows = [[c.strip(" *`") for c in line.strip().strip("|").split("|")] for line in lines if "|" in line]
    rule = next((i for i, r in enumerate(rows) if all(re.fullmatch(r":?-{2,}:?", c) for c in r)), None)
    if rule != 1 or len(rows) < 3:
        return None
    return [rows[0], *rows[2:]]


def parse_grid(text: str) -> tuple[list[str], list[list[str]]] | None:
    """(header, rows) of a pasted Markdown, CSV or tab-separated table (at least two lines of equal width)."""
    lines = [line for line in text.strip().splitlines() if line.strip()]
    grid = _markdown(lines)
    if grid is None:
        for mark in ("\t", ";", "|", ","):
            rows = [[c.strip() for c in row] for row in csv.reader(io.StringIO("\n".join(lines)), delimiter=mark)]
            if len(rows) >= 2 and len(rows[0]) >= 2 and all(len(r) == len(rows[0]) for r in rows):
                grid = rows
                break
    if grid is None:
        return None
    if any(read_money(c)[0] is not None for c in grid[0]):  # no header line: the first line is data already
        return None
    width = len(grid[0])
    return [one_line(c, NAME_CHARS) for c in grid[0]], [(r + [""] * width)[:width] for r in grid[1:]]
