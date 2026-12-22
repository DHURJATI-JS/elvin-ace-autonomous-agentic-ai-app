"""Where the user is: country (ISO 3166-1 alpha-2), region / city when known, and the time zone.

Sources, highest first:

1. the user's own setting (Settings -> Location; ``mode: "manual"``, ``source: "settings"``);
2. the user's "I live in ..." fact memories (read only, never changed here);
3. offline system signals: the Windows "Country or region" setting (POSIX: the locale), the local time zone through
   the tz database's ``zone.tab`` (time zone -> country) and, weakest, the locale's region.

There is no IP geolocation. Nothing about the user's place is hard-coded: it is detected at runtime, stored
(encrypted, ``AppSetting`` ``location.profile``) at the first start marked ``mode: "auto"`` with its source, shown in
Settings and changed there ("Detect again" re-runs the detection). Tests never read this PC's signals:
:func:`system_signals` returns nothing in test mode and tests monkeypatch it with invented places.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import regex as re
from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.services.geo_tables import COUNTRY_ALIASES, WINDOWS_TZ

logger = logging.getLogger(__name__)

SETTING_KEY = "location.profile"
SOURCES = ("settings", "memory", "windows_region", "timezone", "locale", "none")
SOURCE_LABELS = {"settings": "your setting", "memory": "your memories (“I live in …”)",
                 "windows_region": "the Windows region setting", "timezone": "this PC's time zone",
                 "locale": "the system language/region", "none": "nothing found"}
_LIVE_RE = re.compile(r"\b(?:i\s+live\s+in|i'?m\s+living\s+in|i\s+am\s+living\s+in|i'?m\s+based\s+in|"
                      r"i\s+am\s+based\s+in|i\s+moved\s+to|i\s+reside\s+in|my\s+home\s+is\s+in|(?:the\s+)?user\s+lives\s+in)\s+"
                      r"(?P<place>[^.!?\n;]{2,80})", re.I)
_FROM_RE = re.compile(r"\b(?:i'?m\s+from|i\s+am\s+from|i\s+come\s+from)\s+(?P<place>[^.!?\n;]{2,80})", re.I)
_CC_RE = re.compile(r"^[A-Z]{2}$")
#: In-process cache of the stored profile; re-read after CACHE_TTL_S so another process's change is seen.
CACHE_TTL_S = 60.0
_cache: dict[str, Any] = {}


def _cached() -> dict[str, Any] | None:
    if "profile" in _cache and time.monotonic() - _cache.get("profile_at", 0.0) < CACHE_TTL_S:
        return dict(_cache["profile"])
    return None


def _remember(prof: dict[str, Any]) -> None:
    _cache["profile"] = dict(prof)
    _cache["profile_at"] = time.monotonic()


# ----------------------------------------------------------------------------- tz database tables
def _tzdata_dir() -> Path | None:
    try:
        import tzdata

        path = Path(tzdata.__file__).parent / "zoneinfo"
        return path if path.is_dir() else None
    except Exception:  # noqa: BLE001 - tzdata missing: fall back to the system tz database
        for candidate in ("/usr/share/zoneinfo", "/usr/lib/zoneinfo"):
            if Path(candidate, "zone.tab").is_file():
                return Path(candidate)
    return None


@lru_cache(maxsize=1)
def zone_table() -> tuple[dict[str, str], dict[str, str]]:
    """({IANA zone: country}, {alias zone: canonical zone}) from ``zone.tab`` + the ``tzdata.zi`` links."""
    zones: dict[str, str] = {}
    links: dict[str, str] = {}
    base = _tzdata_dir()
    if base is None:
        return zones, links
    try:
        for line in (base / "zone.tab").read_text("utf-8").splitlines():
            if line.startswith("#") or not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) >= 3 and _CC_RE.match(parts[0]):
                zones.setdefault(parts[2].strip(), parts[0])
        zi = base / "tzdata.zi"
        if zi.is_file():
            for line in zi.read_text("utf-8").splitlines():
                if line.startswith("L "):
                    _, target, alias = line.split()[:3]
                    links[alias] = target
    except (OSError, ValueError) as exc:
        logger.warning("location: could not read the tz database tables (%s)", exc)
    return zones, links


@lru_cache(maxsize=1)
def country_names() -> dict[str, str]:
    """{ISO code: English name} from the tz database's ``iso3166.tab``."""
    out: dict[str, str] = {}
    base = _tzdata_dir()
    if base is not None:
        try:
            for line in (base / "iso3166.tab").read_text("utf-8").splitlines():
                if line.startswith("#") or "\t" not in line:
                    continue
                cc, name = line.split("\t", 1)
                if _CC_RE.match(cc):
                    out[cc] = name.strip()
        except OSError:
            pass
    out.setdefault("XK", "Kosovo")
    return out


@lru_cache(maxsize=1)
def _name_index() -> dict[str, str]:
    idx = {name.lower(): cc for cc, name in country_names().items()}
    for cc, name in country_names().items():  # "Korea (South)" -> "korea south"; "Britain (UK)" -> "britain"
        idx.setdefault(re.sub(r"\s*\(.*?\)", "", name).strip().lower(), cc)
        idx.setdefault(name.replace("&", "and").lower(), cc)
    idx.update(COUNTRY_ALIASES)
    return idx


def country_name(cc: str | None) -> str:
    return country_names().get((cc or "").upper(), (cc or "").upper())


def is_country(cc: str | None) -> bool:
    return bool(cc) and str(cc).upper() in country_names()


def canonical_zone(tz: str | None) -> str | None:
    if not tz:
        return None
    zones, links = zone_table()
    seen = 0
    while tz in links and tz not in zones and seen < 5:
        tz, seen = links[tz], seen + 1
    return tz


def country_for_timezone(tz: str | None) -> str | None:
    """ISO country of an IANA zone ("Europe/Paris" -> "FR"; aliases such as "Asia/Calcutta" resolve first)."""
    zones, _ = zone_table()
    zone = canonical_zone(tz)
    return zones.get(zone or "") if zone else None


def timezones_for_country(cc: str) -> list[str]:
    zones, _ = zone_table()
    return sorted(z for z, c in zones.items() if c == (cc or "").upper())


def valid_timezone(tz: str | None) -> bool:
    if not tz or len(tz) > 64:
        return False
    try:
        ZoneInfo(tz)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


@lru_cache(maxsize=1)
def all_timezones() -> list[str]:
    try:
        return sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/")))
    except Exception:  # noqa: BLE001
        return []


def country_for_name(text: str | None) -> str | None:
    """ISO code of a country named in ``text`` ("Lyon, France" -> "FR"), longest name first."""
    s = " ".join(str(text or "").replace("’", "'").split()).strip(" ,.").lower()
    if not s:
        return None
    idx = _name_index()
    if s in idx:
        return idx[s]
    if len(s) == 2 and s.upper() in country_names():
        return s.upper()
    best: tuple[int, str] | None = None
    for name, cc in idx.items():
        if len(name) < 4 and name not in ("uk", "usa", "uae"):
            continue
        if re.search(rf"(?<![\p{{L}}]){re.escape(name)}(?![\p{{L}}])", s) and (best is None or len(name) > best[0]):
            best = (len(name), cc)
    return best[1] if best else None


def place_from_text(text: str) -> dict[str, str] | None:
    """{"city", "country"} from "I live in Lyon, France" / "I'm from Testville" (country may be "")."""
    m = _LIVE_RE.search(text or "") or _FROM_RE.search(text or "")
    if not m:
        return None
    place = re.sub(r"\s+(?:now|currently|these days|with .*|since .*|for .*)$", "", m.group("place").strip(),
                   flags=re.I)
    place = place.strip(" ,.'\"")
    if not place or len(place) > 80:
        return None
    country = country_for_name(place) or ""
    city = ""
    head = place.split(",")[0].strip()
    if not country or country_for_name(head) != country:
        city = head[:80]
    if city.lower() in ("the city", "the country", "a city", "a village", "a town", "here"):
        city = ""
    return {"city": city.title() if city.islower() else city, "country": country,
            "strength": "live" if _LIVE_RE.search(text or "") else "from"}


# ----------------------------------------------------------------------------- system signals (offline)
def _windows_timezone() -> str | None:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation") as key:
            name = str(winreg.QueryValueEx(key, "TimeZoneKeyName")[0]).strip("\x00 ")
        return WINDOWS_TZ.get(name)
    except Exception:  # noqa: BLE001 - no registry access
        return None


def _windows_region() -> str | None:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\International\Geo") as key:
            value = str(winreg.QueryValueEx(key, "Name")[0]).strip().upper()
        return value if _CC_RE.match(value) else None
    except Exception:  # noqa: BLE001
        return None


def _posix_timezone() -> str | None:
    tz = os.environ.get("TZ", "").lstrip(":")
    if valid_timezone(tz):
        return tz
    try:
        txt = Path("/etc/timezone").read_text("utf-8").strip()
        if valid_timezone(txt):
            return txt
    except OSError:
        pass
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            name = target.split("zoneinfo/", 1)[1]
            return name if valid_timezone(name) else None
    except OSError:
        pass
    return None


def _locale_region() -> str | None:
    raw = ""
    if sys.platform == "win32":
        try:
            import ctypes

            buf = ctypes.create_unicode_buffer(85)
            if ctypes.windll.kernel32.GetUserDefaultLocaleName(buf, 85):  # type: ignore[attr-defined]
                raw = buf.value  # e.g. "en-GB"
        except Exception:  # noqa: BLE001
            raw = ""
    else:
        raw = os.environ.get("LC_ALL") or os.environ.get("LC_CTYPE") or os.environ.get("LANG") or ""
    m = re.search(r"[-_]([A-Za-z]{2})(?:[.@]|$)", raw)
    return m.group(1).upper() if m else None


def read_system_signals() -> dict[str, str | None]:
    """This PC's own settings (never a network lookup): Windows region, IANA time zone and locale region."""
    tz = _windows_timezone() if sys.platform == "win32" else _posix_timezone()
    return {"windows_region": _windows_region() if sys.platform == "win32" else None, "timezone": tz,
            "locale_region": _locale_region()}


def _is_test() -> bool:
    try:
        from app.core.config import get_settings

        return bool(getattr(get_settings(), "is_test", False))
    except Exception:  # noqa: BLE001
        return False


def system_signals() -> dict[str, str | None]:
    """The system signals, or {} in the test suite (tests monkeypatch this with invented places)."""
    if _is_test():
        return {}
    try:
        return read_system_signals()
    except Exception:
        logger.exception("location: reading system signals failed")
        return {}


def _offset_matches(cc: str, tz: str) -> bool:
    """True when one of country ``cc``'s zones has the same current UTC offset as ``tz``."""
    try:
        now = datetime.now(UTC)
        target = now.astimezone(ZoneInfo(tz)).utcoffset()
        return any(now.astimezone(ZoneInfo(z)).utcoffset() == target for z in timezones_for_country(cc))
    except (ZoneInfoNotFoundError, ValueError):
        return False


def from_system(signals: dict[str, str | None]) -> dict[str, Any] | None:
    """Best country from the system signals. The Windows region wins when it fits the clock's UTC offset (a PC
    set to a neighbouring country's zone); otherwise the time zone's country does (a region left at its default)."""
    tz = signals.get("timezone") if valid_timezone(signals.get("timezone")) else None
    tz_cc = country_for_timezone(tz)
    region = (signals.get("windows_region") or "").upper() or None
    region = region if is_country(region) else None
    loc_cc = (signals.get("locale_region") or "").upper() or None
    loc_cc = loc_cc if is_country(loc_cc) else None
    if region and (not tz or region == tz_cc or _offset_matches(region, tz)):
        return {"country": region, "timezone": tz or _first_zone(region), "source": "windows_region"}
    if tz_cc:
        return {"country": tz_cc, "timezone": tz, "source": "timezone"}
    if loc_cc and (not tz or _offset_matches(loc_cc, tz)):
        return {"country": loc_cc, "timezone": tz or _first_zone(loc_cc), "source": "locale"}
    return None


def _first_zone(cc: str) -> str:
    zones = timezones_for_country(cc)
    return zones[0] if zones else ""


# ----------------------------------------------------------------------------- memory facts (read only)
async def memory_place(db: Any) -> dict[str, str] | None:
    """The newest "I live in ..." fact memory (falls back to "I'm from ..."). Never writes memories."""
    from app.models.memory import Memory

    rows = (await db.execute(select(Memory.content).where(Memory.kind == "fact", Memory.invalidated_at.is_(None))
                             .order_by(Memory.created_at.desc(), Memory.id.desc()).limit(300))).scalars().all()
    fallback: dict[str, str] | None = None
    for content in rows:
        place = place_from_text(str(content or ""))
        if not place or not (place["city"] or place["country"]):
            continue
        if place.pop("strength") == "live":
            return place
        fallback = fallback or place
    return fallback


# ----------------------------------------------------------------------------- profile
def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def empty_profile() -> dict[str, Any]:
    return {"country": None, "region": "", "city": "", "timezone": "", "mode": "auto", "source": "none",
            "detected_at": None}


async def detect(db: Any, signals: dict[str, str | None] | None = None) -> dict[str, Any]:
    """Automatic detection: memory facts first, then the system signals. Returns an ``auto`` profile."""
    signals = system_signals() if signals is None else signals
    system = from_system(signals) or {}
    try:
        mem = await memory_place(db)
    except Exception:
        logger.exception("location: reading memories failed")
        mem = None
    prof = empty_profile()
    prof["detected_at"] = _now_iso()
    if mem and mem.get("country"):
        tz = system.get("timezone") if system.get("country") == mem["country"] else _first_zone(mem["country"])
        prof.update(country=mem["country"], city=mem.get("city", ""), timezone=tz or "", source="memory")
    elif mem and mem.get("city") and system.get("country"):
        prof.update(country=system["country"], city=mem["city"], timezone=system.get("timezone") or "",
                    source="memory")
    elif system:
        prof.update(country=system["country"], timezone=system.get("timezone") or "", source=system["source"])
    return prof


def reset_cache() -> None:
    _cache.clear()


async def _load(db: Any) -> dict[str, Any] | None:
    from app.services.settings_store import get_setting

    stored = await get_setting(db, SETTING_KEY, None)
    return dict(stored) if isinstance(stored, dict) else None


async def _save(db: Any, prof: dict[str, Any]) -> dict[str, Any]:
    from app.services.settings_store import set_setting

    await set_setting(db, SETTING_KEY, prof)
    _remember(prof)
    from app.services import currency

    currency.reset_cache_price()  # an "auto" price currency follows the new country
    return prof


async def ensure_profile(db: Any = None) -> dict[str, Any]:
    """The stored profile; detected and stored (``auto``) on the first call when nothing is stored yet.

    Always uses (and commits) its own session, so a read-only request never leaves the first detection
    uncommitted; ``db`` is accepted for call-site symmetry only."""
    hit = _cached()
    if hit is not None:
        return hit
    async with get_sessionmaker()() as own:
        stored = await _load(own)
        if stored is None:
            stored = await _save(own, await detect(own))
            await own.commit()
            logger.info("location: first-start detection stored (source %s)", stored.get("source"))
    _remember(stored)
    return dict(stored)


async def here_and_now(chat_id: Any = None) -> str:
    """The time, place and price currency for the model's context, so "near me", "tonight" and "how much" mean
    something: "Current local time: Sunday 20 December 2026, 14:32 (UTC+05:30). The user is in Testville, Iceland
    (from their settings). Prices in ISK." A chat of an external API key gets the time only."""
    from app.services.reminders import user_zone

    now = datetime.now(await user_zone())
    offset = now.strftime("%z")
    text = f"Current local time: {now:%A} {now.day} {now:%B %Y, %H:%M} (UTC{offset[:3]}:{offset[3:]})."
    try:
        from app.services import api_scope

        if chat_id is not None and await api_scope.scope_of(chat_id) is not None:
            return text
        from app.services import currency

        place = str((await get_location()).get("label") or "").strip()
        code = (await currency.get_price_currency())["code"]
        if place:
            text += f" The user is in {place}."
        text += f" Prices that you look up are given in {code}; an amount in the user's words keeps its own currency."
    except Exception:  # the time alone still helps
        logger.debug("no place or currency for the prompt", exc_info=True)
    return text


async def get_location(db: Any = None) -> dict[str, Any]:
    """Effective location (see the module doc) as a public dict with ``known`` and the country's name."""
    return public(await ensure_profile(db))


def public(prof: dict[str, Any]) -> dict[str, Any]:
    cc = (prof.get("country") or "").upper() or None
    place = ", ".join(p for p in (prof.get("city"), prof.get("region")) if p)
    return {"country": cc, "country_name": country_name(cc) if cc else "", "region": prof.get("region") or "",
            "city": prof.get("city") or "", "timezone": prof.get("timezone") or "", "mode": prof.get("mode", "auto"),
            "source": prof.get("source") or "none", "source_label": SOURCE_LABELS.get(prof.get("source") or "none",
                                                                                       ""),
            "detected_at": prof.get("detected_at"), "known": bool(cc),
            "label": ", ".join(p for p in (place, country_name(cc) if cc else "") if p)}


class LocationError(ValueError):
    pass


def _clean(text: Any, limit: int = 80) -> str:
    s = " ".join(str(text or "").split())[:limit]
    if s and not re.fullmatch(r"[\p{L}\p{M}\p{N} .,'’()/&-]{1,80}", s):
        raise LocationError("use letters, numbers, spaces and . , ' ( ) / & - only")
    return s


async def set_manual(db: Any, *, country: str, region: str = "", city: str = "", timezone: str = "") -> dict[str, Any]:
    cc = (country or "").strip().upper()
    if not is_country(cc):
        cc = country_for_name(country) or ""
    if not is_country(cc):
        raise LocationError("unknown country - choose one from the list")
    tz = (timezone or "").strip()
    if tz and not valid_timezone(tz):
        raise LocationError("unknown time zone")
    prof = {"country": cc, "region": _clean(region), "city": _clean(city),
            "timezone": tz or _first_zone(cc), "mode": "manual", "source": "settings", "detected_at": _now_iso()}
    return await _save(db, prof)


async def redetect(db: Any) -> dict[str, Any]:
    """"Detect again": run the automatic detection and store it (replaces a manual setting)."""
    return await _save(db, await detect(db))


async def refresh_auto(db: Any = None) -> dict[str, Any]:
    """Re-run the detection when the stored profile is automatic (new memory facts are picked up daily)."""
    if db is None:
        async with get_sessionmaker()() as own:
            out = await refresh_auto(own)
            await own.commit()
            return out
    prof = await _load(db)
    if prof is not None and prof.get("mode") == "manual":
        return prof
    fresh = await detect(db)
    if prof is not None and not fresh.get("country") and prof.get("country"):
        return prof  # signals vanished (e.g. no registry access): keep what was found before
    return await _save(db, fresh)


async def first_start() -> None:
    try:
        await ensure_profile()
        from app.services import currency

        await currency.ensure_price_currency()
    except Exception:
        logger.exception("location: first-start detection failed")


def _register_startup() -> None:
    from app.services.startup import on_startup, spawn

    @on_startup
    async def _detect_location(settings: Any) -> None:
        if getattr(settings, "is_test", False):
            return
        spawn(first_start(), "location-first-start")


_register_startup()
