"""OSV.dev advisories + package registries (PyPI, npm), with version math to find the smallest safe upgrade.

All outbound calls go through ``app.services.safe_http`` (SSRF-safe, size/time capped). Results are cached for
an hour (errors for two minutes) so repeated gate checks and scans stay fast and polite.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from app.services import safe_http

OSV_QUERY_URL = "https://api.osv.dev/v1/query"
PYPI_URL = "https://pypi.org/pypi/{name}/json"
ECOSYSTEMS = {"pypi": "PyPI", "npm": "npm", "go": "Go", "crates.io": "crates.io", "cargo": "crates.io",
              "rubygems": "RubyGems", "packagist": "Packagist", "maven": "Maven", "nuget": "NuGet"}
_CACHE: dict[tuple[Any, ...], tuple[float, Any]] = {}
_OK_TTL = 3600.0
_ERR_TTL = 120.0
_SEM: dict[int, asyncio.Semaphore] = {}


class LookupFailed(RuntimeError):
    """OSV or the registry could not be reached (the result is unknown, not 'safe')."""


def ecosystem_name(value: str) -> str:
    return ECOSYSTEMS.get((value or "").strip().lower(), value or "PyPI")


def normalize_name(ecosystem: str, name: str) -> str:
    name = (name or "").strip()
    if ecosystem == "PyPI":
        return re.sub(r"[-_.]+", "-", name).lower()
    if ecosystem in ("npm", "Packagist"):
        return name.lower()
    return name


def query_version(ecosystem: str, version: str | None) -> str | None:
    """The version as OSV.dev expects it: Go module versions are sent without their leading "v"
    (``v1.9.0`` -> ``1.9.0``, like osv-scanner); every other ecosystem unchanged."""
    if not version:
        return None
    version = version.strip()
    if ecosystem == "Go" and len(version) > 1 and version[0] == "v" and version[1].isdigit():
        return version[1:]
    return version


def _sem() -> asyncio.Semaphore:
    loop_id = id(asyncio.get_running_loop())
    sem = _SEM.get(loop_id)
    if sem is None:
        sem = _SEM[loop_id] = asyncio.Semaphore(8)
    return sem


def _cached(key: tuple[Any, ...]) -> Any:
    hit = _CACHE.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    return None


def _store(key: tuple[Any, ...], value: Any, ttl: float) -> None:
    if len(_CACHE) > 5000:
        now = time.monotonic()
        for k in [k for k, (exp, _) in _CACHE.items() if exp < now]:
            _CACHE.pop(k, None)
    _CACHE[key] = (time.monotonic() + ttl, value)


def clear_cache() -> None:
    _CACHE.clear()


# ------------------------------------------------------------------ version math
_SEMVER = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-.]?([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


def _semver_key(v: str) -> tuple[Any, ...]:
    m = _SEMVER.match(v.strip())
    if not m:
        return (float("inf"), v)
    major, minor, patch, pre = m.groups()
    pre_key: tuple[Any, ...] = (1,) if not pre else (0, *[(0, int(p)) if p.isdigit() else (1, p)
                                                         for p in pre.split(".")])
    return (int(major), int(minor or 0), int(patch or 0), pre_key)


def version_key(ecosystem: str, v: str) -> Any:
    """Sortable key for a version string of ``ecosystem`` (PEP 440 for PyPI, semver-like otherwise)."""
    if ecosystem == "PyPI":
        try:
            from packaging.version import InvalidVersion, Version

            try:
                return (0, Version(v))
            except InvalidVersion:
                return (1, _semver_key(v))
        except ImportError:  # pragma: no cover - packaging ships with pip/pytest
            return (1, _semver_key(v))
    return (1, _semver_key(v))


def compare(ecosystem: str, a: str, b: str) -> int:
    ka, kb = version_key(ecosystem, a), version_key(ecosystem, b)
    try:
        return (ka > kb) - (ka < kb)
    except TypeError:
        return (str(a) > str(b)) - (str(a) < str(b))


def is_prerelease(ecosystem: str, v: str) -> bool:
    if ecosystem == "PyPI":
        try:
            from packaging.version import InvalidVersion, Version

            try:
                return Version(v).is_prerelease
            except InvalidVersion:
                return True
        except ImportError:  # pragma: no cover
            pass
    m = _SEMVER.match(v.strip())
    return bool(m and m.group(4)) or not m


# ------------------------------------------------------------------ OSV
def _matches(affected: dict[str, Any], ecosystem: str, name: str) -> bool:
    pkg = affected.get("package") or {}
    if (pkg.get("ecosystem") or "").split(":")[0] != ecosystem:
        return False
    return normalize_name(ecosystem, pkg.get("name", "")) == normalize_name(ecosystem, name)


def is_affected(vuln: dict[str, Any], ecosystem: str, name: str, version: str) -> bool:
    """Does ``vuln`` affect ``name==version``? (explicit version lists and ECOSYSTEM/SEMVER ranges)"""
    for aff in vuln.get("affected") or []:
        if not _matches(aff, ecosystem, name):
            continue
        if version in (aff.get("versions") or []):
            return True
        for rng in aff.get("ranges") or []:
            if rng.get("type") not in ("ECOSYSTEM", "SEMVER"):
                continue
            introduced: str | None = None
            for event in rng.get("events") or []:
                if "introduced" in event:
                    introduced = event["introduced"]
                elif introduced is not None and ("fixed" in event or "last_affected" in event):
                    low_ok = introduced == "0" or compare(ecosystem, version, introduced) >= 0
                    if "fixed" in event:
                        high_ok = compare(ecosystem, version, event["fixed"]) < 0
                    else:
                        high_ok = compare(ecosystem, version, event["last_affected"]) <= 0
                    if low_ok and high_ok:
                        return True
                    introduced = None
            if introduced is not None and (introduced == "0" or compare(ecosystem, version, introduced) >= 0):
                return True  # open range: every later version is affected
    return False


def fixed_versions(vulns: list[dict[str, Any]], ecosystem: str, name: str) -> list[str]:
    found: set[str] = set()
    for vuln in vulns:
        for aff in vuln.get("affected") or []:
            if not _matches(aff, ecosystem, name):
                continue
            for rng in aff.get("ranges") or []:
                for event in rng.get("events") or []:
                    if event.get("fixed"):
                        found.add(str(event["fixed"]))
    return sorted(found, key=lambda v: version_key(ecosystem, v))


def smallest_fix(vulns: list[dict[str, Any]], ecosystem: str, name: str, version: str | None,
                 available: list[str] | None = None) -> str | None:
    """Smallest version above ``version`` that none of ``vulns`` affects (fix versions first, then releases)."""
    candidates = fixed_versions(vulns, ecosystem, name)
    if available:
        stable = [v for v in available if not is_prerelease(ecosystem, v)]
        candidates = sorted({*candidates, *stable}, key=lambda v: version_key(ecosystem, v))
    for cand in candidates:
        if version and compare(ecosystem, cand, version) <= 0:
            continue
        if available and cand not in available:
            continue  # a "fixed" event for a version that was never published
        if not any(is_affected(v, ecosystem, name, cand) for v in vulns):
            return cand
    return None


def is_malicious(vulns: list[dict[str, Any]]) -> bool:
    for v in vulns:
        if str(v.get("id", "")).startswith("MAL-"):
            return True
        text = f"{v.get('summary', '')} {v.get('details', '')[:400]}".lower()
        if "malicious code" in text or "malicious package" in text or "embedded malware" in text:
            return True
    return False


def severity_of(vuln: dict[str, Any]) -> str:
    db = vuln.get("database_specific") or {}
    sev = str(db.get("severity") or "").upper()
    if sev in ("CRITICAL", "HIGH", "MODERATE", "MEDIUM", "LOW"):
        return {"MODERATE": "medium"}.get(sev, sev.lower())
    for aff in vuln.get("affected") or []:
        eco = (aff.get("ecosystem_specific") or {}).get("severity")
        if isinstance(eco, str) and eco.upper() in ("CRITICAL", "HIGH", "MODERATE", "MEDIUM", "LOW"):
            return {"MODERATE": "medium"}.get(eco.upper(), eco.lower())
    if str(vuln.get("id", "")).startswith("MAL-"):
        return "critical"
    return "unknown"


def advisory_summary(vuln: dict[str, Any]) -> dict[str, Any]:
    vid = str(vuln.get("id", ""))
    return {"id": vid, "summary": (vuln.get("summary") or vuln.get("details") or "")[:300],
            "aliases": (vuln.get("aliases") or [])[:6], "severity": severity_of(vuln),
            "url": f"https://osv.dev/vulnerability/{quote(vid)}" if vid else ""}


async def query(ecosystem: str, name: str, version: str | None = None) -> list[dict[str, Any]]:
    """All OSV advisories for the package (and version). Raises LookupFailed when OSV is unreachable."""
    ecosystem = ecosystem_name(ecosystem)
    version = query_version(ecosystem, version)
    key = ("osv", ecosystem, normalize_name(ecosystem, name), version or "")
    cached = _cached(key)
    if cached is not None:
        if isinstance(cached, LookupFailed):
            raise cached
        return cached
    body: dict[str, Any] = {"package": {"name": name, "ecosystem": ecosystem}}
    if version:
        body["version"] = version
    vulns: list[dict[str, Any]] = []
    try:
        async with _sem():
            for _page in range(5):
                resp = await safe_http.safe_request("POST", OSV_QUERY_URL, json_body=body, timeout=20.0,
                                                    max_bytes=8 * 1024 * 1024,
                                                    headers={"Content-Type": "application/json"})
                if resp.status_code != 200:
                    raise LookupFailed(f"OSV.dev answered HTTP {resp.status_code}")
                data = resp.json() or {}
                vulns.extend(data.get("vulns") or [])
                token = data.get("next_page_token")
                if not token:
                    break
                body = {**body, "page_token": token}
    except LookupFailed as exc:
        _store(key, exc, _ERR_TTL)
        raise
    except Exception as exc:
        err = LookupFailed(f"OSV.dev unreachable: {type(exc).__name__}")
        _store(key, err, _ERR_TTL)
        raise err from exc
    _store(key, vulns, _OK_TTL)
    return vulns


# ------------------------------------------------------------------ registries
@dataclass
class RegistryInfo:
    exists: bool
    latest: str | None = None
    versions: list[str] = field(default_factory=list)
    deprecated: str = ""


async def registry_info(ecosystem: str, name: str) -> RegistryInfo:
    """Does the package exist on its registry (PyPI / npm)? Raises LookupFailed when unreachable.
    Other ecosystems are reported as existing (OSV still checks them)."""
    ecosystem = ecosystem_name(ecosystem)
    if ecosystem not in ("PyPI", "npm"):
        return RegistryInfo(True)
    if not re.fullmatch(r"(@[a-z0-9][\w.-]*/)?[A-Za-z0-9][\w.-]{0,213}", name or ""):
        return RegistryInfo(False)
    key = ("reg", ecosystem, normalize_name(ecosystem, name))
    cached = _cached(key)
    if cached is not None:
        if isinstance(cached, LookupFailed):
            raise cached
        return cached
    try:
        async with _sem():
            if ecosystem == "PyPI":
                resp = await safe_http.safe_get(PYPI_URL.format(name=quote(name, safe="")), timeout=20.0,
                                                max_bytes=40 * 1024 * 1024, headers={"Accept": "application/json"})
            else:
                resp = await safe_http.safe_get(npm_url(name), timeout=20.0, max_bytes=40 * 1024 * 1024,
                                                headers={"Accept": "application/vnd.npm.install-v1+json"})
    except Exception as exc:
        err = LookupFailed(f"{ecosystem} registry unreachable: {type(exc).__name__}")
        _store(key, err, _ERR_TTL)
        raise err from exc
    if resp.status_code == 404:
        info = RegistryInfo(False)
    elif resp.status_code != 200:
        err = LookupFailed(f"{ecosystem} registry answered HTTP {resp.status_code}")
        _store(key, err, _ERR_TTL)
        raise err
    else:
        data = resp.json() or {}
        if ecosystem == "PyPI":
            releases = data.get("releases") or {}
            versions = [v for v, files in releases.items() if files and not all(f.get("yanked") for f in files)]
            info = RegistryInfo(True, (data.get("info") or {}).get("version"),
                                sorted(versions, key=lambda v: version_key("PyPI", v)))
        else:
            versions = list((data.get("versions") or {}).keys())
            latest = (data.get("dist-tags") or {}).get("latest")
            dep = ""
            if latest and isinstance((data.get("versions") or {}).get(latest), dict):
                dep = str(data["versions"][latest].get("deprecated") or "")
            info = RegistryInfo(True, latest, sorted(versions, key=lambda v: version_key("npm", v)), dep[:200])
    _store(key, info, _OK_TTL)
    return info


def npm_url(name: str) -> str:
    """Registry URL of an npm package (scoped names keep '@', the slash is encoded as %2F)."""
    return "https://registry.npmjs.org/" + quote(name, safe="@")
