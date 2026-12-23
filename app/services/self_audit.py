"""Elvin Ace checks its own packages for known vulnerabilities and warns you (the user, 2026-12-22: "a feature to scan
itself and warn if any vulnerabilities are found in its own package"; Dependabot is switched off for this project).

* **What**: every Python package installed in the app's own environment - the versions it really runs with, the ones
  they pull in included - and the JavaScript libraries its pages ship (``app/static/vendor``).
* **How**: each name and version is looked up in OSV.dev, the open vulnerability database (``app/services/code/osv.py``,
  no account). Only package names and versions leave this PC: nothing about you or your data.
* **When**: ``LIMIT_SELF_AUDIT_FIRST_MIN`` minutes after the start, then every ``LIMIT_SELF_AUDIT_HOURS`` hours (0:
  never on its own), and whenever you press **Check now** in Settings → Security.
* **Result**: kept in the settings store (``self_audit``) and shown in Settings → Security. A finding that is new raises
  one notification; the same finding is not announced again. When OSV.dev cannot be reached, the result says so:
  "could not check" is never shown as "nothing found".
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config import BASE_DIR
from app.core.limits import limit
from app.db.session import get_sessionmaker
from app.services.code import osv
from app.services.settings_store import get_setting, set_setting
from app.services.startup import on_startup
from app.services.startup import spawn as spawn_service

logger = logging.getLogger(__name__)

STATE_KEY, SEEN_KEY = "self_audit", "self_audit_seen"
SEEN_MAX = 2000  # findings remembered as announced
CHECK_NOW_GAP_S = 60  # "Check now" at most this often
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "unknown": 4}
VENDOR = BASE_DIR / "app" / "static" / "vendor"
#: The libraries the pages ship: npm name, file, and where the file states its version
VENDORED: tuple[tuple[str, str, str], ...] = (
    ("chart.js", "chart.umd.min.js", r"chart\.js@(\d+\.\d+\.\d+)"),
    ("socket.io-client", "socket.io.min.js", r"Socket\.IO v(\d+\.\d+\.\d+)"),
    ("codemirror", "codemirror/codemirror.min.js", r"\.version\s*=\s*\"(\d+\.\d+\.\d+)\""),
    ("three", "three/three.core.min.js", r"three@(\d+\.\d+\.\d+)"),
)
_last_manual = 0.0
_running: asyncio.Lock | None = None


def _lock() -> asyncio.Lock:
    global _running
    if _running is None:
        _running = asyncio.Lock()
    return _running


# --------------------------------------------------------------------------- what Elvin runs with
def python_packages() -> list[dict[str, str]]:
    """Every distribution installed in the app's environment (name, version), each name once."""
    out: dict[str, dict[str, str]] = {}
    for dist in importlib.metadata.distributions():
        name, version = str(dist.metadata.get("Name") or "").strip(), str(dist.version or "").strip()
        if not name or not version:
            continue
        key = osv.normalize_name("PyPI", name)
        if key not in out or osv.compare("PyPI", version, out[key]["version"]) > 0:
            out[key] = {"ecosystem": "PyPI", "name": name, "version": version, "where": "Python package"}
    return sorted(out.values(), key=lambda p: p["name"].lower())


def page_libraries(folder: Path = VENDOR) -> list[dict[str, str]]:
    """The JavaScript libraries the pages ship, with the version their file states (a file without one is skipped)."""
    out = []
    for name, rel, pattern in VENDORED:
        path = folder / rel
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = re.search(pattern, text)
        if m:
            out.append({"ecosystem": "npm", "name": name, "version": m.group(1),
                        "where": f"page library (app/static/vendor/{rel})"})
    return out


def own_packages() -> list[dict[str, str]]:
    return [*python_packages(), *page_libraries()]


# --------------------------------------------------------------------------- the check
def _how_to_fix(pkg: dict[str, str], fix: str | None) -> str:
    if fix is None:
        return "No fixed release yet: watch the advisory, and keep the feature that uses it off if it matters to you."
    if pkg["ecosystem"] == "PyPI":
        return (f'Update it: .venv\\Scripts\\python.exe -m pip install --upgrade "{pkg["name"]}>={fix}", then restart '
                "Elvin (or run update.bat).")
    return f"Replace {pkg['where'].split('(', 1)[-1].rstrip(')')} with version {fix} of {pkg['name']}."


async def _check_one(pkg: dict[str, str]) -> dict[str, Any] | None:
    """A finding for this package or None. Raises osv.LookupFailed when OSV.dev cannot tell."""
    vulns = await osv.query(pkg["ecosystem"], pkg["name"], pkg["version"])  # OSV.dev answers for this version
    if not vulns:
        return None
    advisories = sorted((osv.advisory_summary(v) for v in vulns[:20]),
                        key=lambda a: SEVERITY_ORDER.get(a["severity"], 9))
    fix = osv.smallest_fix(vulns, pkg["ecosystem"], pkg["name"], pkg["version"])
    worst = advisories[0]["severity"] if advisories else "unknown"
    malicious = osv.is_malicious(vulns)
    return {**pkg, "severity": "critical" if malicious else worst, "malicious": malicious, "fix": fix,
            "advisories": advisories, "how": ("Remove it: it is known to be malicious." if malicious
                                              else _how_to_fix(pkg, fix))}


async def scan(packages: list[dict[str, str]] | None = None, *,
               check: Callable[[dict[str, str]], Awaitable[dict[str, Any] | None]] | None = None) -> dict[str, Any]:
    """Check the packages (all of Elvin's own by default). The result, newest finding data first."""
    packages = own_packages() if packages is None else packages
    check = check or _check_one
    started = time.monotonic()
    findings: list[dict[str, Any]] = []
    unknown: list[str] = []

    async def one(pkg: dict[str, str]) -> None:
        try:
            found = await check(pkg)
        except osv.LookupFailed:
            unknown.append(f"{pkg['name']} {pkg['version']}")
            return
        except Exception:  # one package never stops the check of the others
            logger.warning("self-audit: %s %s could not be checked", pkg["name"], pkg["version"], exc_info=True)
            unknown.append(f"{pkg['name']} {pkg['version']}")
            return
        if found:
            findings.append(found)

    await asyncio.wait_for(asyncio.gather(*(one(p) for p in packages)),
                           timeout=max(10, limit("self_audit_timeout_s")))
    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), f["name"].lower()))
    checked = len(packages) - len(unknown)
    if findings:
        status = "found"
    elif packages and not checked:
        status = "error"
    elif unknown:
        status = "incomplete"
    else:
        status = "ok"
    return {"status": status, "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "seconds": round(time.monotonic() - started, 1), "packages": len(packages), "checked": checked,
            "unknown": sorted(unknown)[:50], "findings": findings,
            "summary": summary(status, findings, len(packages), checked)}


def summary(status: str, findings: list[dict[str, Any]], total: int, checked: int) -> str:
    if status == "found":
        advisories = sum(len(f["advisories"]) for f in findings)
        return (f"{advisories} known {'vulnerability' if advisories == 1 else 'vulnerabilities'} in {len(findings)} "
                f"{'package' if len(findings) == 1 else 'packages'} Elvin uses.")
    if status == "error":
        return ("Could not check: OSV.dev, the vulnerability database, could not be reached. Nothing is known either "
                "way.")
    if status == "incomplete":
        return (f"No known vulnerability in the {checked} packages that could be checked; {total - checked} could not "
                "be looked up this time.")
    return f"No known vulnerability in Elvin's {total} own packages."


# --------------------------------------------------------------------------- results, warnings, schedule
async def latest() -> dict[str, Any] | None:
    async with get_sessionmaker()() as db:
        return await get_setting(db, STATE_KEY)


async def _remember(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Store the result; the findings that were not announced before."""
    async with get_sessionmaker()() as db:
        seen = list(await get_setting(db, SEEN_KEY, []) or [])
        keys = {f"{f['ecosystem']}:{f['name']}@{f['version']}:{a['id']}": f
                for f in result["findings"] for a in f["advisories"]}
        new = list({id(f): f for k, f in keys.items() if k not in seen}.values())
        await set_setting(db, STATE_KEY, result)
        await set_setting(db, SEEN_KEY, (seen + [k for k in keys if k not in seen])[-SEEN_MAX:])
        await db.commit()
    return new


async def _warn(new: list[dict[str, Any]], result: dict[str, Any]) -> None:
    from app.services.notifications import notify

    if not new:
        return
    lines = [f"{f['name']} {f['version']} ({f['severity']}): " + (f"fixed in {f['fix']}" if f["fix"] else "no fix yet")
             for f in new[:8]]
    await notify(f"Security: {result['summary']}",
                 "New: " + "; ".join(lines) + ". Settings → Security says what to do.",
                 level="warn" if all(f["severity"] not in ("critical", "high") for f in new) else "error",
                 kind="security", link="/settings#security")


async def run(*, manual: bool = False) -> dict[str, Any]:
    """Check now, keep the result and warn about new findings. ``manual``: from the Settings page (rate-limited)."""
    global _last_manual
    if manual:
        wait = CHECK_NOW_GAP_S - (time.monotonic() - _last_manual)
        if wait > 0 and _last_manual:
            raise RuntimeError(f"checked a moment ago - try again in {int(wait) + 1} s")
        _last_manual = time.monotonic()
    async with _lock():
        try:
            result = await scan()
        except TimeoutError:
            result = {"status": "error", "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
                      "packages": 0, "checked": 0, "unknown": [], "findings": [],
                      "summary": "Could not check: the look-up took too long. Nothing is known either way."}
        new = await _remember(result)
    await _warn(new, result)
    logger.info("self-audit: %s", result["summary"])
    return result


async def _loop() -> None:
    await asyncio.sleep(max(1, limit("self_audit_first_min")) * 60)
    while True:
        hours = limit("self_audit_hours")
        if hours > 0:
            with contextlib.suppress(Exception):
                await run()
        await asyncio.sleep(max(1, hours) * 3600)


@on_startup
async def _self_audit_startup(settings: Any) -> None:
    if not getattr(settings, "is_test", False):
        spawn_service(_loop(), "self-audit")
