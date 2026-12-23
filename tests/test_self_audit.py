"""Elvin checks its own packages for known vulnerabilities and warns (the user, 2026-12-22: "a feature to scan itself
and warn if any vulnerabilities are found in its own package"; app/services/self_audit.py). OSV.dev is faked: only
names and versions would leave the PC."""

from __future__ import annotations

import asyncio
import importlib.metadata

import pytest

from app.services import self_audit
from app.services.code import osv
from tests.conftest import api_headers

ADVISORY = {"id": "GHSA-test-0001", "summary": "Template injection", "aliases": ["CVE-2026-0001"],
            "database_specific": {"severity": "HIGH"},
            "affected": [{"package": {"ecosystem": "PyPI", "name": "jinja2"},
                          "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "9.9.9"}]}]}]}
PACKAGES = [{"ecosystem": "PyPI", "name": "jinja2", "version": "3.1.6", "where": "Python package"},
            {"ecosystem": "PyPI", "name": "fastapi", "version": "0.166.0", "where": "Python package"},
            {"ecosystem": "npm", "name": "chart.js", "version": "4.4.7", "where": "page library (app/static/vendor/x)"}]


def test_it_knows_what_elvin_runs_with():
    python = {p["name"].lower(): p["version"] for p in self_audit.python_packages()}
    assert python["fastapi"] == importlib.metadata.version("fastapi") and python["jinja2"]
    assert len(python) == len(self_audit.python_packages())  # each name once
    pages = {p["name"]: p["version"] for p in self_audit.page_libraries()}
    assert set(pages) == {"chart.js", "socket.io-client", "codemirror", "three"}
    assert all(v.count(".") == 2 for v in pages.values())


@pytest.fixture
def fake_osv(monkeypatch):
    calls: list[tuple[str, str, str]] = []
    down: set[str] = set()

    async def query(ecosystem, name, version=None):
        calls.append((ecosystem, name, version))
        if name in down:
            raise osv.LookupFailed("OSV.dev unreachable: ConnectError")
        return [ADVISORY] if name == "jinja2" else []

    monkeypatch.setattr(osv, "query", query)
    monkeypatch.setattr(self_audit, "own_packages", lambda: list(PACKAGES))
    monkeypatch.setattr(self_audit, "_last_manual", 0.0)
    return type("Fake", (), {"calls": calls, "down": down})


def test_a_known_vulnerability_is_found_with_its_fix(fake_osv):
    result = asyncio.run(self_audit.scan())
    assert result["status"] == "found" and result["packages"] == 3 and result["checked"] == 3
    (f,) = result["findings"]
    assert (f["name"], f["version"], f["severity"], f["fix"]) == ("jinja2", "3.1.6", "high", "9.9.9")
    assert 'pip install --upgrade "jinja2>=9.9.9"' in f["how"] and f["advisories"][0]["id"] == "GHSA-test-0001"
    assert result["summary"] == "1 known vulnerability in 1 package Elvin uses."
    assert {c[1] for c in fake_osv.calls} == {"jinja2", "fastapi", "chart.js"}  # only names and versions


def test_could_not_check_is_never_all_clear(fake_osv):
    fake_osv.down.update({"jinja2", "fastapi", "chart.js"})
    result = asyncio.run(self_audit.scan())
    assert result["status"] == "error" and "Could not check" in result["summary"]
    fake_osv.down.discard("fastapi")
    fake_osv.down.discard("jinja2")
    result = asyncio.run(self_audit.scan())
    assert result["status"] == "found" and result["unknown"] == ["chart.js 4.4.7"]
    fake_osv.down.add("jinja2")
    result = asyncio.run(self_audit.scan())
    assert result["status"] == "incomplete" and "could not be looked up" in result["summary"]


def test_it_warns_once_per_finding_and_shows_the_result_in_settings(auth_client, fake_osv):
    def bell() -> list[dict]:
        items = auth_client.get("/api/notifications?limit=50", headers=api_headers(auth_client)).json()["items"]
        return [n for n in items if n["title"].startswith("Security:")]

    before = len(bell())
    out = auth_client.post("/api/settings/security/check", headers=api_headers(auth_client)).json()["result"]
    assert out["status"] == "found"
    warned = bell()
    assert len(warned) == before + 1 and "jinja2 3.1.6 (high): fixed in 9.9.9" in warned[0]["body"]
    assert warned[0]["link"] == "/settings#security"
    again = auth_client.post("/api/settings/security/check", headers=api_headers(auth_client))
    assert again.status_code == 429  # "Check now" at most once a minute
    asyncio.run(self_audit.run())  # the daily check finds the same: no second warning
    assert len(bell()) == before + 1
    shown = auth_client.get("/api/settings/security", headers=api_headers(auth_client)).json()
    assert shown["result"]["findings"][0]["name"] == "jinja2" and shown["every_hours"] == 24


def test_the_settings_page_has_the_check_and_the_liability_note(auth_client):
    page = auth_client.get("/settings", headers={"accept": "text/html"}).text
    assert 'id="security"' in page and 'id="audit-run"' in page and "js/pages/settings-security.js" in page
    danger = page[page.index('id="danger"'):]
    assert "No liability, no responsibility." in danger and 'href="/legal"' in danger
