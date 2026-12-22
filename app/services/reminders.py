"""Reminders: natural-language times, repeat rules, snooze and the scheduler that delivers due reminders.

* ``parse_when("tomorrow at 9am", tz="Europe/Berlin")`` understands relative times ("in 20 minutes",
  "in an hour and a half", "2 days from now"), days ("tomorrow evening", "next friday", "this weekend"), dates
  ("24 december at 10:30", "2026-12-24 18:00", "on the 5th"), times ("9am", "17:30", "half past 3", "noon") and
  repeat rules ("every monday 8:00", "daily at 7", "every weekday", "every 2 hours", "monthly on the 15th").
  Everything is regex based (no network, no LLM) and timezone aware: wall-clock times are interpreted in the
  user's timezone (sent by the browser, stored as the ``user.timezone`` setting), stored in UTC.
* Repeat rules are stored in ``Reminder.repeat``: none | hourly | daily | weekdays | weekends | weekly | monthly
  | monthly:<day> | yearly | every:<n><m|h|d|w>. Repeats advance on the user's wall clock (DST safe).
* The scheduler (``@on_startup`` + ``spawn``) checks every 20 s and delivers each due occurrence exactly once:
  the reminder row is claimed with an atomic UPDATE before the notification is written, so several processes
  (or a restart in the middle) never deliver twice. Delivery = a notification on every device (urgent ones
  stay on screen and raise a desktop notification) + a live ``sync`` event.
* ``upcoming(db, hours)`` is what the planner/memory use to cross-reference reminders that are approaching.
"""

from __future__ import annotations

import asyncio
import calendar
import difflib
import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import regex as re
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import env
from app.core.limits import enforce_count
from app.db.session import get_sessionmaker
from app.models.productivity import Reminder
from app.services.notifications import notify
from app.services.realtime import sync
from app.services.startup import on_startup, spawn

logger = logging.getLogger(__name__)

__all__ = [
    "REPEATS",
    "When",
    "WhenError",
    "clean_reminder_text",
    "complete_reminder",
    "create_reminder",
    "deliver_due",
    "describe",
    "get_zone",
    "next_occurrence",
    "normalize_repeat",
    "parse_reminder_sentence",
    "parse_when",
    "reminder_dict",
    "repeat_label",
    "set_user_timezone",
    "snooze_reminder",
    "upcoming",
    "update_reminder",
    "user_zone",
    "zone_of",
]

SCHEDULER_INTERVAL_S = 20
DEFAULT_HOUR = 9
MIN_INTERVAL_MINUTES = 5          # "every 2 minutes" would only be spam
LATE_NOTE_AFTER_S = 120           # a reminder delivered this late says when it was due
TEXT_MAX = 1000
TZ_SETTING = "user.timezone"
REPEATS = ("none", "hourly", "daily", "weekdays", "weekends", "weekly", "monthly", "yearly")
_REPEAT_RE = re.compile(r"^(?:none|hourly|daily|weekdays|weekends|weekly|yearly|monthly(?::(?:[1-9]|[12]\d|3[01]))?|"
                        r"every:(?P<n>\d{1,4})(?P<u>[mhdw]))$")
URGENT_RE = re.compile(r"(?:^\s*!|!!|\b(?:urgent|asap|important|critical|emergency|immediately|deadline|medication|"
                       r"medicine|meds|pills?|insulin|inhaler)\b)", re.I)

WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
               "November", "December")


class WhenError(ValueError):
    """The time phrase could not be understood (or lies in the past)."""


# =============================================================================== timezones
_tz_name: str | None = None


def get_zone(name: str | None) -> tzinfo | None:
    """A ZoneInfo for an IANA name ("Europe/Berlin"), or None when the name is unknown/invalid."""
    if not name or not isinstance(name, str):
        return None
    name = name.strip()
    if name.upper() == "UTC":
        return UTC
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z0-9_+\-]+){0,3}", name) or len(name) > 64:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def system_zone() -> tzinfo:
    """TIMEZONE / TZ from the environment, else the machine's local zone (the server is the user's own PC)."""
    for key in ("TIMEZONE", "TZ"):
        zone = get_zone(env(key, ""))
        if zone is not None:
            return zone
    local = datetime.now().astimezone().tzinfo
    return local or UTC


async def user_zone(db: AsyncSession | None = None) -> tzinfo:
    """The user's timezone: the last one reported by a browser (``user.timezone`` setting) or the system zone."""
    global _tz_name
    if _tz_name is None:
        try:
            from app.services.settings_store import get_setting

            if db is None:
                async with get_sessionmaker()() as session:
                    _tz_name = str(await get_setting(session, TZ_SETTING, "") or "")
            else:
                _tz_name = str(await get_setting(db, TZ_SETTING, "") or "")
        except Exception:  # settings table missing / DB down: fall back quietly
            logger.debug("could not read the user timezone", exc_info=True)
            return system_zone()
    return get_zone(_tz_name) or system_zone()


async def set_user_timezone(db: AsyncSession, name: str | None) -> tzinfo | None:
    """Remember the browser's timezone (IANA name). Returns the zone, or None when the name is invalid."""
    global _tz_name
    zone = get_zone(name)
    if zone is None or not name:
        return None
    name = name.strip()
    if name != _tz_name:
        from app.services.settings_store import set_setting

        await set_setting(db, TZ_SETTING, name)
        _tz_name = name
    return zone


def zone_of(tz: Any) -> tzinfo:
    """A tzinfo for an IANA name / tzinfo, falling back to the system zone."""
    if isinstance(tz, tzinfo):
        return tz
    return get_zone(tz) or system_zone()


_zone = zone_of


def aware(dt: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes: they are UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def iso(dt: datetime | None) -> str | None:
    dt = aware(dt)
    return dt.isoformat() if dt else None


# =============================================================================== parsing
_NUMWORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
             "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40,
             "forty-five": 45, "fifty": 50, "sixty": 60, "ninety": 90, "few": 3, "several": 3, "couple": 2,
             "other": 2, "second": 2, "third": 3}
_NUM = (r"(?:\d+(?:[.,]\d+)?|a\s+couple(?:\s+of)?|couple\s+of|a\s+few|few|several|an?|one|two|three|four|five|six|"
        r"seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty(?:-five)?|fifty|sixty|ninety)")
_UNIT = r"(?:seconds?|secs?|minutes?|mins?|months?|mos?|hours?|hrs?|days?|weeks?|wks?|years?|yrs?|[smhdwy])"
_DUR_ONE = (r"(?:half\s+an?\s+hour|an?\s+hour\s+and\s+a\s+half|(?:a\s+)?quarter\s+(?:of\s+)?an?\s+hour|"
            r"\d{1,2}\s*h\s*\d{1,2}(?![\d:]|\s*[ap]\.?\s?m\b|\s*(?:mins?|minutes?|m\b))|"
            rf"{_NUM}\s*{_UNIT}(?![a-z]))")
_DUR = rf"{_DUR_ONE}(?:\s*(?:,|and|&)?\s*{_DUR_ONE})*"
_DUR_ONE_RE = re.compile(_DUR_ONE, re.I)
_REL_RE = re.compile(rf"\b(?:in|after|within)\s+(?P<dur>{_DUR})|\b(?P<dur2>{_DUR})\s+(?:from\s+now|later|hence)\b",
                     re.I)

_WD = (r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tues?|wed|thurs?|thu|fri|sat|sun)")
_EVERY_RE = re.compile(
    r"\b(?:every|each)\s+(?:(?P<n>\d{1,4}|other|second|third|two|three|four|five|six|ten|fifteen|twenty|thirty)\s+)?"
    rf"(?P<unit>minutes?|mins?|hours?|hrs?|days?|weeks?|months?|years?|weekdays?|weekends?|work\s*days?|"
    rf"mornings?|afternoons?|evenings?|nights?|{_WD}s?)\b"
    r"|\b(?P<adv>daily|weekly|monthly|yearly|annually|hourly|fortnightly|biweekly|nightly)\b"
    r"|\bon\s+(?P<wk>weekdays|weekends|workdays)\b"
    rf"|\b(?P<wdplural>mondays|tuesdays|wednesdays|thursdays|fridays|saturdays|sundays)\b", re.I)

_MON = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
        r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_D_ISO = re.compile(r"\b(?P<y>\d{4})-(?P<mo>\d{1,2})-(?P<d>\d{1,2})(?:[t ](?P<H>\d{1,2}):(?P<M>\d{2})"
                    r"(?::(?P<S>\d{2})(?:\.\d+)?)?(?P<z>z|[+-]\d{2}:?\d{2})?)?(?![\d:])", re.I)
_D_DMY = re.compile(rf"\b(?:on\s+)?(?:the\s+)?(?P<d>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<mon>{_MON})\b\.?"
                    r"(?:,?\s+(?P<y>\d{4})\b)?", re.I)
_D_MDY = re.compile(rf"\b(?:on\s+)?(?P<mon>{_MON})\b\.?\s+(?:the\s+)?(?P<d>\d{{1,2}})(?:st|nd|rd|th)?\b"
                    r"(?![:.]\d)(?:,?\s+(?P<y>\d{4})\b)?", re.I)
_D_NUM = re.compile(r"\b(?:on\s+)?(?P<a>\d{1,2})/(?P<b>\d{1,2})(?:/(?P<y>\d{4}|\d{2}))?\b"
                    r"|\b(?:on\s+)?(?P<a2>\d{1,2})\.(?P<b2>\d{1,2})\.(?P<y2>\d{4})\b")
_D_DOM = re.compile(r"\bon\s+the\s+(?P<d>\d{1,2})(?:st|nd|rd|th)\b", re.I)
_RELDAY_RE = re.compile(
    r"\b(?P<w>today|tonight|tomorrow|tmrw|tmr|tomorow|(?:the\s+)?day\s+after\s+tomorrow|next\s+week|next\s+month|"
    r"next\s+year|this\s+weekend|next\s+weekend|over\s+the\s+weekend|end\s+of\s+(?:the\s+)?(?:day|week|month)|eod|eow)\b",
    re.I)
_WEEKDAY_RE = re.compile(
    r"\b(?:(?P<mod>next|this|coming|on|upcoming|this\s+coming)\s+)?"
    r"(?P<wd>monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
    r"|\b(?P<mod2>next|this|on|coming)\s+(?P<wd2>mon|tues?|wed|thurs?|thu|fri|sat|sun)\b", re.I)
_AMPM = r"(?P<ap>[ap])\.?\s?m\b\.?"
_T_AMPM = re.compile(rf"\b(?:at\s+|@\s*|by\s+|around\s+|from\s+)?(?P<h>\d{{1,2}})(?:[:.](?P<m>\d{{2}}))?\s*{_AMPM}",
                     re.I)
_T_24 = re.compile(r"\b(?:at\s+|@\s*|by\s+|around\s+|from\s+)?(?P<h>\d{1,2}):(?P<m>\d{2})(?![\d:])", re.I)
_T_PAST = re.compile(r"\b(?:at\s+)?(?P<q>half|quarter|\d{1,2})\s+(?P<dir>past|to|after|before)\s+(?P<h>\d{1,2})\b",
                     re.I)
_T_OCLOCK = re.compile(r"\b(?:at\s+|by\s+|around\s+)?(?P<h>\d{1,2})\s*o'?clock\b", re.I)
_T_BARE = re.compile(r"\b(?:at|@|around|by)\s+(?P<h>\d{1,2})(?:\.(?P<m>\d{2}))?"
                     r"(?![\d:/]|\.\d|\s*(?:%|st\b|nd\b|rd\b|th\b|minutes?\b|mins?\b|hours?\b|hrs?\b|days?\b|"
                     r"weeks?\b|months?\b|years?\b|[ap]\.?\s?m\b))", re.I)
_T_WORD = re.compile(r"\b(?:at\s+|by\s+|around\s+)?(?P<w>noon|midday|midnight)\b", re.I)
_PART_RE = re.compile(r"\b(?:(?:in|during)\s+the\s+|this\s+)?(?P<p>morning|afternoon|evening|night|"
                      r"lunch(?:time)?|breakfast|dinner(?:time)?|supper)\b", re.I)
_NOW_RE = re.compile(r"^\s*(?:now|right\s+now|immediately)\s*$", re.I)
_PAST_RE = re.compile(r"\b(?:yesterday|ago|(?:last|previous|past)\s+(?:monday|tuesday|wednesday|thursday|friday|"
                      r"saturday|sunday|week|weekend|month|year|night))\b", re.I)

PART_TIMES = {"morning": (9, 0), "afternoon": (15, 0), "evening": (19, 0), "night": (21, 0), "tonight": (20, 0),
              "lunch": (12, 30), "lunchtime": (12, 30), "breakfast": (8, 0), "dinner": (19, 0), "dinnertime": (19, 0),
              "supper": (19, 0)}
PM_PARTS = {"afternoon", "evening", "night", "tonight", "dinner", "dinnertime", "supper"}


@dataclass
class When:
    """A parsed reminder time. ``at`` is UTC; ``local`` is the same instant in the user's zone."""

    at: datetime
    repeat: str = "none"
    matched: list[str] = field(default_factory=list)
    zone: tzinfo = UTC

    @property
    def local(self) -> datetime:
        return self.at.astimezone(self.zone)

    def describe(self) -> str:
        return describe(self.at, self.repeat, self.zone)

    def as_dict(self) -> dict[str, Any]:
        return {"at": self.at.isoformat(), "local": self.local.isoformat(), "repeat": self.repeat,
                "description": self.describe(), "repeat_label": repeat_label(self.repeat, self.local),
                "matched": self.matched}


@dataclass
class _Scan:
    spans: list[tuple[int, int]] = field(default_factory=list)
    matched: list[str] = field(default_factory=list)
    iso: tuple[date, tuple[int, int] | None, tzinfo | None] | None = None
    repeat: str | None = None
    repeat_weekday: int | None = None
    repeat_part: str | None = None
    rel: timedelta | None = None
    rel_months: int = 0
    date_parts: tuple[int, int, int | None] | None = None
    dom: int | None = None
    relday: str | None = None
    weekday: int | None = None
    weekday_mod: str | None = None
    time: tuple[int, int] | None = None
    time_kind: str | None = None
    part: str | None = None

    def free(self, start: int, end: int) -> bool:
        return all(end <= s or start >= e for s, e in self.spans)

    def take(self, m: Any, text: str) -> None:
        self.spans.append((m.start(), m.end()))
        self.matched.append(text[m.start():m.end()].strip())

    @property
    def found(self) -> bool:
        return bool(self.spans)


def _num(word: str) -> float:
    word = re.sub(r"\s+", " ", word.strip().lower())
    word = re.sub(r"^(?:a )?couple(?: of)?$", "couple", word)
    word = re.sub(r"^a few$", "few", word)
    if word in _NUMWORDS:
        return float(_NUMWORDS[word])
    return float(word.replace(",", "."))


def _unit(u: str) -> str:
    u = u.lower()
    if u.startswith("mo"):
        return "months"
    if u in ("m", "min", "mins", "minute", "minutes"):
        return "minutes"
    if u.startswith("s"):
        return "seconds"
    if u.startswith("h"):
        return "hours"
    if u.startswith("d"):
        return "days"
    if u.startswith("w"):
        return "weeks"
    if u.startswith("y"):
        return "years"
    return "minutes"


def _duration(text: str) -> tuple[timedelta, int]:
    """'1 hour and 30 minutes' -> (timedelta, months)."""
    total = timedelta()
    months = 0
    for m in _DUR_ONE_RE.finditer(text):
        part = re.sub(r"\s+", " ", m.group(0).lower().strip())
        if re.match(r"half an? hour", part):
            total += timedelta(minutes=30)
            continue
        if re.match(r"an? hour and a half", part):
            total += timedelta(minutes=90)
            continue
        if "quarter" in part:
            total += timedelta(minutes=15)
            continue
        hm = re.fullmatch(r"(\d{1,2})\s*h\s*(\d{1,2})", part)
        if hm:
            total += timedelta(hours=int(hm.group(1)), minutes=int(hm.group(2)))
            continue
        nm = re.fullmatch(rf"({_NUM})\s*({_UNIT})", part, re.I)
        if not nm:
            continue
        amount = _num(nm.group(1))
        unit = _unit(nm.group(2))
        if unit == "months":
            months += round(amount)
        elif unit == "years":
            months += round(amount * 12)
        elif unit == "weeks":
            total += timedelta(weeks=amount)
        else:
            total += timedelta(**{unit: amount})
    return total, months


def _weekday(word: str) -> int:
    return {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}[word.lower()[:3]]


def _month(word: str) -> int:
    return {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10,
            "nov": 11, "dec": 12}[word.lower()[:3]]


def _scan(text: str) -> _Scan:
    sc = _Scan()

    def each(pattern: Any) -> list[Any]:
        return [m for m in pattern.finditer(text) if sc.free(m.start(), m.end())]

    # 1. ISO date(time)
    for m in each(_D_ISO):
        try:
            d = date(int(m["y"]), int(m["mo"]), int(m["d"]))
        except ValueError:
            continue
        t = (int(m["H"]), int(m["M"])) if m["H"] else None
        z: tzinfo | None = None
        if m["z"]:
            zs = m["z"].upper()
            if zs == "Z":
                z = UTC
            else:
                sign = 1 if zs[0] == "+" else -1
                digits = zs[1:].replace(":", "")
                z = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4] or 0)))
        if t and not (0 <= t[0] <= 23 and 0 <= t[1] <= 59):
            continue
        sc.iso = (d, t, z)
        sc.take(m, text)
        break
    # 2. repeat rules
    for m in each(_EVERY_RE):
        rep, wd, part = _repeat_of(m)
        if rep is None:
            continue
        sc.repeat, sc.repeat_weekday, sc.repeat_part = rep, wd, part
        sc.take(m, text)
        break
    # 3. relative durations
    if sc.repeat is None or not sc.repeat.startswith("every:"):
        for m in each(_REL_RE):
            delta, months = _duration(m["dur"] or m["dur2"] or "")
            if delta <= timedelta() and not months:
                continue
            sc.rel, sc.rel_months = delta, months
            sc.take(m, text)
            break
    # 4. explicit dates
    if sc.iso is None:
        for pattern in (_D_DMY, _D_MDY):
            for m in each(pattern):
                day, mon = int(m["d"]), _month(m["mon"])
                year = int(m["y"]) if m["y"] else None
                if 1 <= day <= 31 and _valid_date(year or 2024, mon, day):
                    sc.date_parts = (day, mon, year)
                    sc.take(m, text)
                    break
            if sc.date_parts:
                break
        if not sc.date_parts:
            for m in each(_D_NUM):
                a, b = (m["a"], m["b"]) if m["a"] else (m["a2"], m["b2"])
                y = m["y"] or m["y2"]
                a_i, b_i = int(a), int(b)
                order = str(env("DATE_ORDER", "DMY", str)).upper()
                day, mon = (b_i, a_i) if order == "MDY" else (a_i, b_i)
                if mon > 12 and day <= 12:  # 12/24 is clearly month/day
                    day, mon = mon, day
                year = (int(y) + (2000 if len(y) == 2 else 0)) if y else None
                if 1 <= mon <= 12 and _valid_date(year or 2024, mon, day):
                    sc.date_parts = (day, mon, year)
                    sc.take(m, text)
                    break
        if not sc.date_parts:
            for m in each(_D_DOM):
                if 1 <= int(m["d"]) <= 31:
                    sc.dom = int(m["d"])
                    sc.take(m, text)
                    break
    # 5. relative days
    for m in each(_RELDAY_RE):
        sc.relday = re.sub(r"\s+", " ", m["w"].lower()).replace("the day after", "day after")
        sc.take(m, text)
        break
    # 6. weekdays
    if sc.repeat_weekday is None:
        for m in each(_WEEKDAY_RE):
            word = m["wd"] or m["wd2"]
            sc.weekday = _weekday(word)
            sc.weekday_mod = ((m["mod"] or m["mod2"] or "").lower().split() or [None])[0]
            sc.take(m, text)
            break
    # 7. times
    if sc.iso is None or sc.iso[1] is None:
        for kind, pattern in (("ampm", _T_AMPM), ("past", _T_PAST), ("24h", _T_24), ("oclock", _T_OCLOCK),
                              ("bare", _T_BARE), ("word", _T_WORD)):
            found = False
            for m in each(pattern):
                t = _time_of(kind, m)
                if t is None:
                    continue
                sc.time, sc.time_kind = t, kind
                sc.take(m, text)
                found = True
                break
            if found:
                break
    # 8. part of day
    for m in each(_PART_RE):
        sc.part = m["p"].lower()
        sc.take(m, text)
        break
    return sc


def _repeat_of(m: Any) -> tuple[str | None, int | None, str | None]:
    if m["adv"]:
        adv = m["adv"].lower()
        return {"daily": "daily", "weekly": "weekly", "monthly": "monthly", "yearly": "yearly",
                "annually": "yearly", "hourly": "hourly", "fortnightly": "every:2w", "biweekly": "every:2w",
                "nightly": "daily"}[adv], None, ("night" if adv == "nightly" else None)
    if m["wk"]:
        return ("weekdays" if m["wk"].lower() in ("weekdays", "workdays") else "weekends"), None, None
    if m["wdplural"]:
        return "weekly", _weekday(m["wdplural"]), None
    unit = re.sub(r"\s+", "", m["unit"].lower())
    n_raw = (m["n"] or "").lower()
    n = int(_num(n_raw)) if n_raw else 1
    if unit.startswith(("weekday", "workday")):
        return "weekdays", None, None
    if unit.startswith("weekend"):
        return "weekends", None, None
    for part in ("morning", "afternoon", "evening", "night"):
        if unit.startswith(part):
            return "daily", None, part
    if re.fullmatch(_WD + "s?", unit):
        return ("weekly" if n == 1 else f"every:{n}w"), _weekday(unit), None
    u = _unit(unit)
    if u == "minutes":
        return (f"every:{max(n, MIN_INTERVAL_MINUTES)}m"), None, None
    if u == "hours":
        return ("hourly" if n == 1 else f"every:{n}h"), None, None
    if u == "days":
        return ("daily" if n == 1 else f"every:{n}d"), None, None
    if u == "weeks":
        return ("weekly" if n == 1 else f"every:{n}w"), None, None
    if u == "months":
        return ("monthly" if n == 1 else None), None, None
    if u == "years":
        return ("yearly" if n == 1 else None), None, None
    return None, None, None


def _time_of(kind: str, m: Any) -> tuple[int, int] | None:
    if kind == "word":
        w = m["w"].lower()
        return (0, 0) if w == "midnight" else (12, 0)
    if kind == "past":
        h = int(m["h"])
        q = m["q"].lower()
        minutes = 30 if q == "half" else 15 if q == "quarter" else int(q)
        if not (1 <= h <= 12) or minutes >= 60:
            return None
        if m["dir"].lower() in ("to", "before"):
            h, mins = (h - 1) % 24, 60 - minutes
        else:
            mins = minutes
        return (h if h else 12) % 24, mins
    h = int(m["h"])
    mins = int(m["m"]) if "m" in m.groupdict() and m["m"] else 0
    if mins > 59:
        return None
    if kind == "ampm":
        if not 1 <= h <= 12:
            return None
        if m["ap"].lower() == "a":
            return (0 if h == 12 else h), mins
        return (12 if h == 12 else h + 12), mins
    if h > 23:
        return None
    return h, mins


def _valid_date(y: int, mo: int, d: int) -> bool:
    try:
        date(y, mo, d)
        return True
    except ValueError:
        return False


def _add_months(d: date, months: int, day: int | None = None) -> date:
    total = d.year * 12 + (d.month - 1) + months
    y, mo = divmod(total, 12)
    mo += 1
    last = calendar.monthrange(y, mo)[1]
    return date(y, mo, min(day or d.day, last))


def _at(d: date, hm: tuple[int, int], zone: tzinfo) -> datetime:
    return datetime(d.year, d.month, d.day, hm[0], hm[1], tzinfo=zone)


_TIME_WORDS = ("everyday", "every", "daily", "weekly", "monthly", "hourly", "tomorrow", "tonight", "weekday",
               "weekdays", "weekend", "weekends", "minute", "minutes", "hours", "morning", "evening", "afternoon",
               "night", "midnight", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
#: valid words near a time word: "mondays at 10" is every Monday, not next Monday
_TIME_FORMS = frozenset(f"{w}s" for w in _TIME_WORDS) | {"nightly", "hourlong", "evened", "mourning"}


def fix_time_typos(text: str) -> str:
    """ "run sfc scannow on my pc everydat" -> "... everyday": a misspelt time word was read as part of the device's
    name ("my pc everydat") and the action ran once, at the wrong moment. Only near-identical words change."""
    text = re.sub(r"\bevery\s+da[a-z]\b", "every day", text, flags=re.I)
    out = []
    for word in text.split(" "):
        core = word.strip(".,!?;:\"'").lower()
        if len(core) >= 5 and core.isalpha() and core not in _TIME_WORDS and core not in _TIME_FORMS:
            hit = difflib.get_close_matches(core, _TIME_WORDS, n=1, cutoff=0.85)
            if hit:
                word = word.lower().replace(core, hit[0])
        out.append(word)
    # the time parser reads "every day", not "everyday"
    return re.sub(r"\beveryday\b(?!\s+(?:life|use|tasks?|things?)\b)", "every day", " ".join(out), flags=re.I)


def parse_when(text: str, *, now: datetime | None = None, tz: Any = None) -> When:
    """Parse a natural-language time. Raises :class:`WhenError` when nothing usable (or a past time) is found."""
    raw = fix_time_typos((text or "").strip())
    if not raw:
        raise WhenError("Say when, e.g. 'in 20 minutes', 'tomorrow at 9am' or 'every monday 8:00'.")
    if len(raw) > 300:
        raise WhenError("The time description is too long.")
    zone = _zone(tz)
    now = aware(now) or datetime.now(UTC)
    if _NOW_RE.match(raw):
        return When(now + timedelta(seconds=5), "none", [raw], zone)
    if _PAST_RE.search(raw):
        raise WhenError(f"'{raw[:80]}' lies in the past - reminders need a future time.")
    sc = _scan(raw)
    if not sc.found:
        raise WhenError(f"Could not understand the time '{raw[:80]}'. Try 'in 20 minutes', 'tomorrow at 9am', "
                        "'next friday 14:00' or 'every monday 8:00'.")
    return _build(sc, now, zone)


def mentions_time(text: str) -> bool:
    """Does the text name any day or time ("by friday", "at 5", "in 2 weeks")?"""
    return _scan(fix_time_typos(text or "")).found


_SHIFT_RE = re.compile(r"^\W*(?:by\s+)?(?P<much>.+?)\s+(?P<way>later|earlier|sooner|after(?:\s+that)?|"
                       r"before(?:\s+that)?)\W*$", re.I)


def parse_change(text: str, current: datetime, *, now: datetime | None = None, tz: Any = None) -> When:
    """A new time for something that already has one: "5 pm" keeps its day, "friday" keeps its time of day, "an hour
    later" counts from it. Anything else is an ordinary time. Raises :class:`WhenError`."""
    raw = fix_time_typos((text or "").strip())
    zone = _zone(tz)
    now = aware(now) or datetime.now(UTC)
    local = aware(current).astimezone(zone)
    shift = _SHIFT_RE.match(raw)
    if shift:
        try:
            delta, months = _duration(shift.group("much"))
        except (KeyError, ValueError):
            delta, months = timedelta(0), 0
        if delta or months:
            back = shift.group("way").lower().startswith(("ear", "soon", "bef"))
            day = _add_months(local.date(), -months if back else months) if months else local.date()
            at = local.replace(year=day.year, month=day.month, day=day.day) + (-delta if back else delta)
            if at <= now:
                raise WhenError("That would be in the past.")
            return When(at.astimezone(UTC), "none", [raw], zone)
    sc = _scan(raw) if raw else _Scan()
    day_given = bool(sc.iso or sc.relday or sc.date_parts or sc.repeat) or any(
        v is not None for v in (sc.rel, sc.weekday, sc.dom))
    time_given = sc.time is not None or sc.part is not None
    if time_given and not day_given:
        try:
            return parse_when(f"{local:%Y-%m-%d} {raw}", now=now, tz=zone)
        except WhenError:
            pass  # over on that day already: the next time it is that late
    elif day_given and not time_given and sc.rel is None and not sc.repeat and not (sc.iso and sc.iso[1]):
        return parse_when(f"{raw} at {local:%H:%M}", now=now, tz=zone)
    return parse_when(raw, now=now, tz=zone)


def _build(sc: _Scan, now: datetime, zone: tzinfo) -> When:
    local_now = now.astimezone(zone)
    today = local_now.date()
    repeat = sc.repeat or "none"

    # explicit time zone in an ISO stamp wins
    if sc.iso and sc.iso[1] and sc.iso[2] is not None:
        d, t, z = sc.iso
        at = datetime(d.year, d.month, d.day, t[0], t[1], tzinfo=z).astimezone(UTC)
        return _finish(at, repeat, sc, now, zone, explicit_date=True)

    # pure relative time ("in 20 minutes") with no wall-clock time
    if sc.rel is not None and sc.time is None and sc.part is None and not sc.relday and sc.weekday is None \
            and not sc.date_parts and sc.dom is None and sc.iso is None:
        at = now + sc.rel
        if sc.rel_months:
            loc = at.astimezone(zone)
            nd = _add_months(loc.date(), sc.rel_months)
            at = loc.replace(year=nd.year, month=nd.month, day=nd.day).astimezone(UTC)
        return _finish(at, repeat if repeat != "none" else "none", sc, now, zone, explicit_date=True)

    # repeat "every N minutes/hours" without a wall-clock anchor starts one interval from now
    if repeat.startswith("every:") and repeat[-1] in "mh" and sc.time is None and sc.iso is None:
        n = int(repeat[6:-1])
        at = now + (timedelta(minutes=n) if repeat.endswith("m") else timedelta(hours=n))
        return _finish(at, repeat, sc, now, zone, explicit_date=True)
    if repeat == "hourly" and sc.time is None and sc.iso is None:
        return _finish(now + timedelta(hours=1), repeat, sc, now, zone, explicit_date=True)

    # ---- the date
    d: date | None = None
    explicit_date = False
    default_time: tuple[int, int] | None = None
    if sc.iso:
        d, explicit_date = sc.iso[0], True
    if sc.rel is not None:
        base = (now + sc.rel).astimezone(zone).date()
        d, explicit_date = (_add_months(base, sc.rel_months) if sc.rel_months else base), True
    if sc.date_parts:
        day, mon, year = sc.date_parts
        y = year or today.year
        cand = date(y, mon, min(day, calendar.monthrange(y, mon)[1]))
        if year is None and cand < today:
            cand = date(y + 1, mon, min(day, calendar.monthrange(y + 1, mon)[1]))
        d, explicit_date = cand, True
    if sc.dom is not None:
        cand = date(today.year, today.month, min(sc.dom, calendar.monthrange(today.year, today.month)[1]))
        if cand < today:
            cand = _add_months(cand, 1, sc.dom)
        d, explicit_date = cand, True
    if sc.relday:
        w = sc.relday
        if w == "today":
            d = today
        elif w == "tonight":
            d, default_time = today, PART_TIMES["tonight"]
        elif w in ("tomorrow", "tmrw", "tmr", "tomorow"):
            d = today + timedelta(days=1)
        elif w.startswith("day after"):
            d = today + timedelta(days=2)
        elif w == "next week":
            d = today + timedelta(days=7)
        elif w == "next month":
            d = _add_months(today, 1)
        elif w == "next year":
            d = _add_months(today, 12)
        elif w in ("this weekend", "over the weekend"):
            d = today if today.weekday() >= 5 else today + timedelta(days=5 - today.weekday())
            default_time = (10, 0)
        elif w == "next weekend":
            d = today + timedelta(days=(5 - today.weekday()) % 7 + 7)
            default_time = (10, 0)
        elif w in ("end of day", "end of the day", "eod"):
            d, default_time = today, (17, 0)
        elif w in ("end of week", "end of the week", "eow"):
            d, default_time = today + timedelta(days=(4 - today.weekday()) % 7), (17, 0)
        elif w in ("end of month", "end of the month"):
            d = date(today.year, today.month, calendar.monthrange(today.year, today.month)[1])
            default_time = (17, 0)
        explicit_date = True
    weekday_flexible = False
    if sc.weekday is not None and repeat == "none":
        delta = (sc.weekday - today.weekday()) % 7
        if sc.weekday_mod == "next" and delta == 0:
            delta = 7
        weekday_flexible = delta == 0  # "monday" said on a monday: today if still ahead, else next week
        d, explicit_date = today + timedelta(days=delta), True

    # ---- the time of day
    part = sc.part or sc.repeat_part
    hm: tuple[int, int] | None = None
    if sc.iso and sc.iso[1]:
        hm = sc.iso[1]
    elif sc.time:
        h, mi = sc.time
        evening = part in PM_PARTS or sc.relday == "tonight"
        if sc.time_kind in ("24h", "bare", "oclock", "past") and h < 12 and evening:
            h += 12
        elif sc.time_kind in ("bare", "oclock", "past") and part is None and sc.relday != "tonight" and 1 <= h <= 6:
            h += 12  # "at 5" means 17:00 for a reminder
        hm = (h % 24, mi)
    elif part:
        hm = PART_TIMES.get(part, (DEFAULT_HOUR, 0))
    elif default_time:
        hm = default_time

    # ---- repeat rules
    if repeat != "none":
        return _first_repeat(sc, repeat, d, hm, now, zone, today)

    if d is None:
        # only a time ("at 5pm", "noon", "this evening"): today if still ahead, else tomorrow
        if hm is None:
            raise WhenError("Could not find a day or time in that phrase.")
        cand = _at(today, hm, zone)
        if cand <= local_now and sc.time_kind in ("bare", "oclock", "24h") and hm[0] < 12 and part is None:
            pm = _at(today, (hm[0] + 12, hm[1]), zone)
            if pm > local_now:
                cand = pm
        if cand <= local_now:
            cand = _at(today + timedelta(days=1), hm, zone)
        return _finish(cand.astimezone(UTC), "none", sc, now, zone, explicit_date=True)

    hm = hm or (DEFAULT_HOUR, 0)
    cand = _at(d, hm, zone)
    if cand <= local_now and weekday_flexible:
        cand = _at(d + timedelta(days=7), hm, zone)
    if cand <= local_now and sc.relday == "today" and sc.time is None and sc.part is None:
        raise WhenError("Today at 09:00 has already passed - add a time (e.g. 'today at 6pm').")
    return _finish(cand.astimezone(UTC), "none", sc, now, zone, explicit_date=explicit_date)


def _first_repeat(sc: _Scan, repeat: str, d: date | None, hm: tuple[int, int] | None, now: datetime,
                  zone: tzinfo, today: date) -> When:
    local_now = now.astimezone(zone)
    hm = hm or (DEFAULT_HOUR, 0)
    if repeat == "monthly":
        dom = sc.dom or (d.day if d else today.day)
        start = d or date(today.year, today.month, min(dom, calendar.monthrange(today.year, today.month)[1]))
        if dom > 28:
            repeat = f"monthly:{dom}"
        cand = _at(start, hm, zone)
        while cand <= local_now:
            start = _add_months(start, 1, dom)
            cand = _at(start, hm, zone)
        return When(cand.astimezone(UTC), repeat, sc.matched, zone)
    if repeat == "yearly":
        start = d or today
        cand = _at(start, hm, zone)
        while cand <= local_now:
            start = _add_months(start, 12)
            cand = _at(start, hm, zone)
        return When(cand.astimezone(UTC), repeat, sc.matched, zone)
    start = d or today
    weekday = sc.repeat_weekday if sc.repeat_weekday is not None else sc.weekday
    if weekday is not None and (repeat in ("weekly", "daily") or repeat.endswith("w")):
        start = today + timedelta(days=(weekday - today.weekday()) % 7)
    if repeat == "weekdays":
        while start.weekday() >= 5:
            start += timedelta(days=1)
    elif repeat == "weekends":
        while start.weekday() < 5:
            start += timedelta(days=1)
    cand = _at(start, hm, zone).astimezone(UTC)
    if cand <= now:
        cand = next_occurrence(cand, repeat, zone, now)
    return When(cand, repeat, sc.matched, zone)


def _finish(at: datetime, repeat: str, sc: _Scan, now: datetime, zone: tzinfo, *, explicit_date: bool) -> When:
    at = at.astimezone(UTC)
    if at <= now:
        if repeat != "none":
            at = next_occurrence(at, repeat, zone, now)
        else:
            raise WhenError(f"That time ({describe(at, 'none', zone)}) is in the past.")
    return When(at, repeat, sc.matched, zone)


# =============================================================================== repeat rules
def normalize_repeat(value: str | None) -> str:
    """Canonical repeat string or WhenError. Accepts the stored forms (and a few plain-English aliases)."""
    v = (value or "none").strip().lower()
    aliases = {"": "none", "never": "none", "once": "none", "no": "none", "every day": "daily", "day": "daily",
               "every week": "weekly", "week": "weekly", "every month": "monthly", "month": "monthly",
               "every year": "yearly", "annually": "yearly", "year": "yearly", "every hour": "hourly",
               "hour": "hourly", "workdays": "weekdays", "every weekday": "weekdays", "fortnightly": "every:2w"}
    v = aliases.get(v, v)
    m = _REPEAT_RE.match(v)
    if not m:
        raise WhenError(f"Unknown repeat rule '{value}'. Use none, hourly, daily, weekdays, weekends, weekly, "
                        "monthly, yearly or every:<n><m|h|d|w>.")
    if m["n"]:
        n = int(m["n"])
        if n < 1 or (m["u"] == "m" and n < MIN_INTERVAL_MINUTES):
            raise WhenError(f"Repeats must be at least {MIN_INTERVAL_MINUTES} minutes apart.")
    return v


def _wall_step(local: datetime, repeat: str, zone: tzinfo) -> datetime:
    d = local.date()
    hm = (local.hour, local.minute)
    if repeat == "daily":
        d += timedelta(days=1)
    elif repeat == "weekly":
        d += timedelta(days=7)
    elif repeat == "weekdays":
        d += timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
    elif repeat == "weekends":
        d += timedelta(days=1)
        while d.weekday() < 5:
            d += timedelta(days=1)
    elif repeat.startswith("monthly"):
        day = int(repeat.split(":")[1]) if ":" in repeat else d.day
        d = _add_months(d, 1, day)
    elif repeat == "yearly":
        d = _add_months(d, 12)
    elif repeat.startswith("every:") and repeat[-1] == "d":
        d += timedelta(days=int(repeat[6:-1]))
    elif repeat.startswith("every:") and repeat[-1] == "w":
        d += timedelta(weeks=int(repeat[6:-1]))
    else:
        raise WhenError(f"not a wall-clock repeat: {repeat}")
    return _at(d, hm, zone)


def next_occurrence(at: datetime, repeat: str, zone: Any, after: datetime) -> datetime:
    """The first occurrence of the series anchored at ``at`` that is strictly after ``after`` (UTC)."""
    at, after = aware(at), aware(after)
    assert at is not None and after is not None
    zone = _zone(zone)
    repeat = normalize_repeat(repeat)
    if repeat == "none":
        return at
    if repeat == "hourly" or (repeat.startswith("every:") and repeat[-1] in "mh"):
        step = timedelta(hours=1) if repeat == "hourly" else (
            timedelta(minutes=int(repeat[6:-1])) if repeat.endswith("m") else timedelta(hours=int(repeat[6:-1])))
        if at > after:
            return at
        k = int((after - at) / step) + 1
        return at + k * step
    local = at.astimezone(zone)
    for _ in range(20000):
        if local.astimezone(UTC) > after:
            return local.astimezone(UTC)
        local = _wall_step(local, repeat, zone)
    raise WhenError("could not compute the next occurrence")


def repeat_label(repeat: str, local: datetime | None = None) -> str:
    repeat = (repeat or "none").lower()
    hm = f"{local:%H:%M}" if local else ""
    at = f" at {hm}" if hm else ""
    if repeat == "none":
        return "once"
    if repeat == "hourly":
        return "every hour"
    if repeat == "daily":
        return f"every day{at}"
    if repeat == "weekdays":
        return f"every weekday{at}"
    if repeat == "weekends":
        return f"every weekend day{at}"
    if repeat == "weekly":
        return f"every {WEEKDAY_NAMES[local.weekday()]}{at}" if local else "every week"
    if repeat.startswith("monthly"):
        day = int(repeat.split(":")[1]) if ":" in repeat else (local.day if local else None)
        return f"monthly on day {day}{at}" if day else "monthly"
    if repeat == "yearly":
        return f"every year on {local.day} {MONTH_NAMES[local.month - 1]}{at}" if local else "every year"
    m = _REPEAT_RE.match(repeat)
    if m and m["n"]:
        n, u = int(m["n"]), m["u"]
        word = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[u]
        if u in "dw":
            return f"every {n} {word}{at}"
        return f"every {n} {word}"
    return repeat


def describe(at: datetime, repeat: str, zone: Any) -> str:
    local = aware(at).astimezone(_zone(zone))
    text = f"{WEEKDAY_NAMES[local.weekday()][:3]} {local.day} {MONTH_NAMES[local.month - 1][:3]} {local.year}, " \
           f"{local:%H:%M}"
    if repeat and repeat != "none":
        text += f" (repeats {repeat_label(repeat, local)})"
    return text


# =============================================================================== sentences
_PREFIX_RE = re.compile(r"^\s*(?:(?:hey|ok|okay)\s+elvin[,:]?\s+|elvin[,:]?\s+)?(?:please\s+)?(?:(?:can|could|would)\s+"
                        r"you\s+)?(?:set\s+(?:a|an)\s+reminder\s+(?:to|for|that)?|remind\s+me(?:\s+(?:to|about|that|of))?|"
                        r"reminder\s*[:\-]?|don'?t\s+let\s+me\s+forget\s+(?:to)?|don'?t\s+forget\s+(?:to)?)\s*", re.I)
_EDGE_RE = re.compile(r"^(?:\s*(?:to|about|that|at|on|in|by|for|every|each|from|of|and|,|-|:|;)\s+)+|"
                      r"(?:\s+(?:to|about|at|on|in|by|for|every|each|from|and|,|-|:|;))+\s*$", re.I)


def clean_reminder_text(text: str) -> str:
    """'Remind me to call mom' -> 'call mom' (no time parsing)."""
    out = _PREFIX_RE.sub("", (text or "").strip(), count=1).strip()
    for _ in range(3):
        out = _EDGE_RE.sub("", " " + out + " ").strip()
    return out.strip(" ,.;:-")[:TEXT_MAX]


def parse_reminder_sentence(sentence: str, *, now: datetime | None = None, tz: Any = None) -> tuple[str, When]:
    """'Remind me to call mom tomorrow at 9am' -> ('call mom', When(...)). Raises WhenError."""
    raw = fix_time_typos((sentence or "").strip())  # only words nearly identical to a time word change
    if not raw:
        raise WhenError("What should I remind you about, and when?")
    zone = _zone(tz)
    now = aware(now) or datetime.now(UTC)
    sc = _scan(raw)
    if not sc.found:
        raise WhenError("Add when, e.g. '… in 20 minutes', '… tomorrow at 9am' or '… every monday 8:00'.")
    when = _build(sc, now, zone)
    keep = []
    last = 0
    for s, e in sorted(sc.spans):
        keep.append(raw[last:s])
        last = e
    keep.append(raw[last:])
    text = re.sub(r"\s{2,}", " ", " ".join(k.strip() for k in keep if k.strip()))
    text = _PREFIX_RE.sub("", text, count=1).strip()
    for _ in range(3):
        text = _EDGE_RE.sub("", " " + text + " ").strip()
    text = text.strip(" ,.;:-")
    if not text:
        raise WhenError("What should I remind you about?")
    return text[:TEXT_MAX], when


# =============================================================================== CRUD
def is_urgent(text: str) -> bool:
    return bool(URGENT_RE.search(text or ""))


def due_time(r: Reminder) -> datetime:
    return aware(r.snoozed_until) or aware(r.remind_at)  # type: ignore[return-value]


def status_of(r: Reminder, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    if r.done:
        return "done"
    due = due_time(r)
    delivered = aware(r.delivered_at)
    if r.snoozed_until and aware(r.snoozed_until) > now:
        return "snoozed"
    if delivered and delivered >= due:
        return "delivered"
    return "due" if due <= now else "upcoming"


def reminder_dict(r: Reminder, zone: tzinfo | None = None) -> dict[str, Any]:
    zone = zone or UTC
    due = due_time(r)
    local = aware(r.remind_at).astimezone(zone) if r.remind_at else None
    return {"id": r.id, "text": r.text, "remind_at": iso(r.remind_at), "due_at": iso(due), "repeat": r.repeat,
            "repeat_label": repeat_label(r.repeat, local), "delivered_at": iso(r.delivered_at),
            "snoozed_until": iso(r.snoozed_until), "done": r.done, "source_chat_id": r.source_chat_id,
            "urgent": is_urgent(r.text), "status": status_of(r),
            "description": describe(due, r.repeat, zone) if due else "",
            "created_at": iso(r.created_at), "updated_at": iso(r.updated_at)}


def _resolve_time(*, when: str | None, at: datetime | str | None, repeat: str | None, zone: tzinfo,
                  now: datetime) -> When:
    if at:
        if isinstance(at, str):
            try:
                at_dt = datetime.fromisoformat(at.strip().replace("Z", "+00:00"))
            except ValueError as exc:
                raise WhenError(f"Bad date/time '{at}' (use ISO 8601).") from exc
        else:
            at_dt = at
        if at_dt.tzinfo is None:
            at_dt = at_dt.replace(tzinfo=zone)
        rep = normalize_repeat(repeat)
        result = When(at_dt.astimezone(UTC), rep, [], zone)
        if result.at <= now:
            if rep == "none":
                raise WhenError("That time is in the past.")
            result.at = next_occurrence(result.at, rep, zone, now)
        return result
    result = parse_when(when or "", now=now, tz=zone)
    if repeat and normalize_repeat(repeat) != "none":
        result.repeat = normalize_repeat(repeat)
    return result


async def create_reminder(db: AsyncSession, *, text: str, when: str | None = None, at: datetime | str | None = None,
                          repeat: str | None = None, tz: Any = None, source_chat_id: int | None = None,
                          now: datetime | None = None) -> Reminder:
    """Create a reminder from a natural-language ``when`` (or an ISO ``at``). Enforces LIMITS['reminders_total']."""
    text = (text or "").strip()
    if not text:
        raise WhenError("The reminder needs a text.")
    if len(text) > TEXT_MAX:
        raise WhenError(f"Reminder text is limited to {TEXT_MAX} characters.")
    zone = _zone(tz) if tz else await user_zone(db)
    now = aware(now) or datetime.now(UTC)
    parsed = _resolve_time(when=when, at=at, repeat=repeat, zone=zone, now=now)
    await enforce_count(db, Reminder, "reminders_total", what="reminders")
    r = Reminder(text=text, remind_at=parsed.at, repeat=parsed.repeat, source_chat_id=source_chat_id)
    db.add(r)
    await db.flush()
    return r


async def update_reminder(db: AsyncSession, r: Reminder, *, text: str | None = None, when: str | None = None,
                          at: datetime | str | None = None, repeat: str | None = None, done: bool | None = None,
                          tz: Any = None, now: datetime | None = None) -> Reminder:
    now = aware(now) or datetime.now(UTC)
    zone = _zone(tz) if tz else await user_zone(db)
    if text is not None:
        text = text.strip()
        if not text or len(text) > TEXT_MAX:
            raise WhenError(f"Reminder text must be 1-{TEXT_MAX} characters.")
        r.text = text
    if when or at:
        # a natural-language time brings its own repeat rule ("every monday 8:00"); an ISO time keeps the old one
        rule = repeat if repeat is not None else (None if when else r.repeat)
        parsed = _resolve_time(when=when, at=at, repeat=rule, zone=zone, now=now)
        r.remind_at = parsed.at
        r.repeat = parsed.repeat
        r.snoozed_until = None
        r.delivered_at = None
        r.done = False
    elif repeat is not None:
        r.repeat = normalize_repeat(repeat)
        if r.repeat != "none" and aware(r.remind_at) <= now:
            r.remind_at = next_occurrence(aware(r.remind_at), r.repeat, zone, now)
            r.delivered_at = None
    if done is not None:
        r.done = done
    await db.flush()
    return r


async def snooze_reminder(db: AsyncSession, r: Reminder, *, minutes: int | None = None, until: str | None = None,
                          tz: Any = None, now: datetime | None = None) -> Reminder:
    now = aware(now) or datetime.now(UTC)
    if until:
        zone = _zone(tz) if tz else await user_zone(db)
        target = parse_when(until, now=now, tz=zone).at
    else:
        mins = int(minutes or 10)
        if not 1 <= mins <= 60 * 24 * 30:
            raise WhenError("Snooze between 1 minute and 30 days.")
        target = now + timedelta(minutes=mins)
    r.snoozed_until = target
    r.done = False
    await db.flush()
    return r


async def complete_reminder(db: AsyncSession, r: Reminder) -> Reminder:
    r.done = True
    r.snoozed_until = None
    await db.flush()
    return r


async def upcoming(db: AsyncSession, hours: float = 24, *, limit: int = 50,
                   now: datetime | None = None) -> list[Reminder]:
    """Open reminders whose next due time is within ``hours`` (including overdue undelivered ones)."""
    now = aware(now) or datetime.now(UTC)
    due = func.coalesce(Reminder.snoozed_until, Reminder.remind_at)
    rows = (await db.execute(select(Reminder).where(
        Reminder.done.is_(False), due <= now + timedelta(hours=max(0.0, float(hours))),
        or_(Reminder.delivered_at.is_(None), Reminder.delivered_at < due)).order_by(due).limit(limit))).scalars().all()
    return list(rows)


# =============================================================================== scheduler
_DUE_LOCK = asyncio.Lock()


async def deliver_due(now: datetime | None = None) -> list[int]:
    """Deliver every reminder that is due now, exactly once per occurrence. Returns the delivered ids."""
    now = aware(now) or datetime.now(UTC)
    delivered: list[int] = []
    async with _DUE_LOCK, get_sessionmaker()() as db:
        due = func.coalesce(Reminder.snoozed_until, Reminder.remind_at)
        pending = or_(Reminder.delivered_at.is_(None), Reminder.delivered_at < due)
        ids = (await db.execute(select(Reminder.id).where(Reminder.done.is_(False), due <= now, pending)
                                .order_by(due).limit(100))).scalars().all()
        if not ids:
            return []
        zone = await user_zone(db)
        await db.commit()  # each claim below starts a fresh transaction (WAL snapshots)
        for rid in ids:
            # Atomic claim: only one scheduler (process/loop) can move delivered_at past the due time.
            claimed = await db.execute(update(Reminder).where(Reminder.id == rid, Reminder.done.is_(False), due <= now,
                                                              pending).values(delivered_at=now)
                                       .execution_options(synchronize_session=False))
            if (claimed.rowcount or 0) != 1:
                continue
            r = await db.get(Reminder, rid, populate_existing=True)
            if r is None:
                continue
            was_due = due_time(r)
            late = (now - was_due).total_seconds() if was_due else 0
            if r.repeat and r.repeat != "none":
                try:
                    r.remind_at = next_occurrence(aware(r.remind_at), r.repeat, zone, now)
                except WhenError:
                    r.repeat = "none"
            r.snoozed_until = None
            body = r.text
            if late > LATE_NOTE_AFTER_S:
                body += f"\n(was due {describe(was_due, 'none', zone)})"
            if r.repeat and r.repeat != "none":
                body += f"\nNext: {describe(aware(r.remind_at), 'none', zone)}"
            await notify("Reminder", body, level="urgent" if is_urgent(r.text) else "warn", kind="reminder",
                         link="/reminders", db=db)
            await db.commit()
            delivered.append(r.id)
            await sync(None, "reminder", "delivered", r.id, reminder_dict(r, zone))
    return delivered


async def _scheduler_loop() -> None:
    await asyncio.sleep(3)
    while True:
        try:
            done = await deliver_due()
            if done:
                logger.info("reminders delivered: %s", done)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("reminder scheduler tick failed")
        await asyncio.sleep(SCHEDULER_INTERVAL_S)


@on_startup
async def start_reminder_scheduler(settings: Any) -> None:
    spawn(_scheduler_loop(), "reminder-scheduler")
