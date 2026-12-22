"""Stress-test feature coverage: the catalogue + table (scripts/stress/stress_coverage.py), run_stress.py's coverage
handling (--env-file login, tags, the coverage marker stored with the run, --import), the /results coverage API
(paginated, marker stripped from the endpoint lists, derived table for older runs) and the locustfile's structure
(one guarded task group per catalogued feature, loads in Locust)."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STRESS_DIR = ROOT / "scripts" / "stress"


@pytest.fixture(scope="module")
def cov():
    sys.path.insert(0, str(STRESS_DIR))
    try:
        return importlib.import_module("stress_coverage")
    finally:
        sys.path.remove(str(STRESS_DIR))


@pytest.fixture(scope="module")
def runner():
    sys.path.insert(0, str(STRESS_DIR))
    try:
        return importlib.import_module("run_stress")
    finally:
        if str(STRESS_DIR) in sys.path:
            sys.path.remove(str(STRESS_DIR))


def _endpoint(name: str, requests: int, failures: int = 0, p95: float = 100.0, method: str = "GET") -> dict:
    return {"method": method, "name": name, "requests": requests, "failures": failures, "median_ms": p95 / 2,
            "p95": p95, "max_ms": p95 * 2, "errors": []}


ENDPOINTS = [_endpoint("[files] GET /api/files", 40, p95=120), _endpoint("[files] PUT /api/files/[id]/text", 10, 1,
                                                                          p95=300, method="PUT"),
             _endpoint("[chat] GET /api/chats?offset=[n]", 50, p95=80), _endpoint("legacy /api/thing", 5, p95=50)]
SIDECAR = {
    "version": 1, "ai": False, "media": False, "error": "",
    "features": {"files": {"requests": 50, "failures": 1, "p50": 60, "p95": 250, "max": 600, "endpoints": 2,
                           "backpressure": 3, "exact": True},
                 "chat": {"requests": 50, "failures": 0, "p50": 40, "p95": 80, "max": 160, "endpoints": 1,
                          "exact": True}},
    "skips": {"chat": {"send + stream + regenerate": "AI endpoints off (--no-ai)"},
              "voice": {"speak": "no speech engine: Kokoro is not configured"}},
    "notes": {"files": ["2 stress- file(s) left in the recycle bin"]},
    "cleanup": {"deleted": {"file": 1}, "failed": {}, "recycle_bin": {"file": 2}},
}


# ------------------------------------------------------------------------------------------ the coverage table
def test_build_coverage_uses_the_locust_numbers_and_skip_reasons(cov):
    rows = cov.build_coverage(ENDPOINTS, SIDECAR)
    keys = [r["feature"] for r in rows]
    assert keys[: len(cov.FEATURES)] == [k for k, _, _ in cov.FEATURES]  # catalogue order, every feature listed
    assert keys[-1] == "other"  # names without a [feature] prefix are kept visible at the end
    by = {r["feature"]: r for r in rows}
    files = by["files"]
    assert files["status"] == "covered" and files["requests"] == 50 and files["failures"] == 1
    assert files["p95_ms"] == 250 and files["exact"] is True and files["backpressure"] == 3
    assert files["failure_pct"] == 2.0 and "recycle bin" in files["reason"]
    assert by["chat"]["status"] == "covered" and "AI endpoints off" in by["chat"]["reason"]
    voice = by["voice"]
    assert voice["status"] == "skipped" and voice["requests"] == 0 and "speak: no speech engine" in voice["reason"]
    assert by["vault"]["status"] == "skipped" and "no requests recorded" in by["vault"]["reason"]
    summary = cov.coverage_summary(rows)
    assert summary == {"features": len(cov.FEATURES), "covered": 2, "skipped": len(cov.FEATURES) - 2, "failing": 1}
    json.dumps(rows)  # stored as JSON


def test_build_coverage_without_the_locust_file_falls_back_to_the_endpoints(cov):
    rows = {r["feature"]: r for r in cov.build_coverage(ENDPOINTS, None)}
    files = rows["files"]
    assert files["requests"] == 50 and files["failures"] == 1 and files["endpoints"] == 2
    assert files["p95_ms"] == 300 and files["exact"] is False  # slowest endpoint, flagged as approximate
    assert "no coverage file" in rows["voice"]["reason"]
    assert cov.feature_of("[office] GET /api/office/files") == "office" and cov.feature_of("/healthz") == "other"


def test_coverage_lines_are_ascii_and_wrap_long_reasons(cov):
    rows = cov.build_coverage(ENDPOINTS, {**SIDECAR, "notes": {"files": ["x" * 30 + " " + "y" * 30 + " …"] * 5}})
    lines = cov.coverage_lines(rows, width=100)
    assert lines[0].startswith("Feature coverage: 2 of ") and "with failures" in lines[0]
    assert all(line.isascii() for line in lines)
    assert all(len(line) <= 100 for line in lines[2:])
    files_at = next(i for i, line in enumerate(lines) if line.strip().startswith("Files"))
    assert lines[files_at + 1].startswith(" " * 40)  # the reason continues on an indented line
    approx = cov.coverage_lines(cov.build_coverage(ENDPOINTS, None))
    assert any("slowest endpoint" in line for line in approx)


# ------------------------------------------------------------------------------------------ run_stress.py
def test_build_command_excludes_ai_and_media_tags(runner, tmp_path):
    def tags(**kw):
        cmd = runner.build_command(host="http://127.0.0.1:1", users=2, spawn_rate=1, run_time_s=10,
                                   csv_prefix=tmp_path / "l", **kw)
        if "--exclude-tags" not in cmd:
            return []
        return cmd[cmd.index("--exclude-tags") + 1:]

    assert tags(ai=False) == ["ai", "media"]
    assert tags(ai=True) == ["media"]
    assert tags(ai=True, media=True) == []
    assert tags(ai=False, media=True) == ["ai"]


def test_env_file_login_and_settings_switch(runner, tmp_path, monkeypatch):
    env_file = tmp_path / "other.env"
    env_file.write_text("ADMIN_USERNAME=scratchadmin\nADMIN_PASSWORD=scratch-pass-123\n", encoding="utf-8")
    monkeypatch.setenv("ADMIN_USERNAME", "live-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "live-pass")
    # another instance's file: its own login, never the one of this process
    assert runner.read_login(env_file, prefer_environment=False) == ("scratchadmin", "scratch-pass-123")
    assert runner.read_login(env_file) == ("live-admin", "live-pass")  # the app's own .env behaviour
    monkeypatch.delenv("ENV_FILE", raising=False)
    path = runner.use_env_file(str(env_file))
    assert path == env_file.resolve()
    assert os.environ["ENV_FILE"] == str(env_file.resolve())
    with pytest.raises(FileNotFoundError):
        runner.use_env_file(str(tmp_path / "missing.env"))


def test_sidecar_and_db_copy_carry_the_coverage(runner, cov, tmp_path):
    assert runner.read_sidecar(tmp_path / "missing.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert runner.read_sidecar(bad) is None
    good = tmp_path / "coverage.json"
    good.write_text(json.dumps(SIDECAR), encoding="utf-8")
    run = runner.with_coverage({"endpoints": list(ENDPOINTS)}, runner.read_sidecar(good))
    assert run["coverage"][0]["feature"] == "chat" and run["cleanup"]["recycle_bin"] == {"file": 2}
    stored = runner.db_copy({**run, "endpoints": [*ENDPOINTS, cov.coverage_marker([{"feature": "old"}])]})
    assert stored["endpoints"][0]["name"] == cov.COVERAGE_MARKER and stored["endpoints"][0]["coverage"] == \
        run["coverage"]
    assert sum(1 for e in stored["endpoints"] if e["name"] == cov.COVERAGE_MARKER) == 1  # an old marker is replaced
    assert run["endpoints"] == ENDPOINTS  # the JSON file keeps clean endpoints + a top-level coverage field
    many = runner.db_copy({**run, "endpoints": [_endpoint(f"[x] GET /{i}", 1) for i in range(400)]})
    assert len(many["endpoints"]) == runner.MAX_ENDPOINTS  # marker + 299 endpoints: nothing cut by save_run
    assert runner.db_copy({"endpoints": ENDPOINTS})["endpoints"] == ENDPOINTS  # no coverage: unchanged


# ------------------------------------------------------------------------------------------ /results API
def _store(run: dict) -> int:
    from app.db.session import get_sessionmaker
    from app.services.stress_results import save_run

    async def go() -> int:
        async with get_sessionmaker()() as db:
            row = await save_run(db, run)
            await db.commit()
            return row.id

    return asyncio.run(go())


def _run(name: str, endpoints: list[dict]) -> dict:
    return {"name": name, "users": 5, "duration_s": 60, "requests": 105, "failures": 1, "rps": 1.75, "p50_ms": 40,
            "p95_ms": 250, "p99_ms": 500, "max_ms": 600, "endpoints": endpoints, "history": [], "notes": ""}


def test_results_api_serves_the_coverage_table_paginated(auth_client, runner, cov):
    run = runner.with_coverage(_run("coverage run", list(ENDPOINTS)), SIDECAR)
    run_id = _store(runner.db_copy(run))
    detail = auth_client.get(f"/api/results/{run_id}").json()
    assert [e["name"] for e in detail["endpoints"]] == [e["name"] for e in ENDPOINTS]  # marker stripped
    assert detail["endpoint_count"] == len(ENDPOINTS)
    assert {f["name"] for f in detail["failures_detail"]} == set()  # endpoints carry no error rows here
    features = len(cov.FEATURES)  # the "other" row (a name without [feature]) is listed but is no feature
    assert len(run["coverage"]) == features + 1
    assert detail["coverage"] == {"features": features, "covered": 2, "skipped": features - 2, "failing": 1,
                                  "stored": True}
    listed = next(i for i in auth_client.get("/api/results?limit=50").json()["items"] if i["id"] == run_id)
    assert listed["endpoint_count"] == len(ENDPOINTS) and listed["coverage"]["covered"] == 2
    first = auth_client.get(f"/api/results/{run_id}/coverage?limit=5").json()
    assert [r["feature"] for r in first["items"]] == [r["feature"] for r in run["coverage"][:5]]
    assert first["next_offset"] == 5 and first["total"] == len(run["coverage"]) and first["summary"]["stored"]
    rest = auth_client.get(f"/api/results/{run_id}/coverage?offset=5&limit=100").json()
    assert rest["next_offset"] is None and len(rest["items"]) == len(run["coverage"]) - 5
    covered = auth_client.get(f"/api/results/{run_id}/coverage?status=covered").json()["items"]
    assert {r["feature"] for r in covered} == {"files", "chat", "other"}  # "other": requests, but not a feature
    skipped = auth_client.get(f"/api/results/{run_id}/coverage?status=skipped&limit=100").json()["items"]
    voice = next(r for r in skipped if r["feature"] == "voice")
    assert voice["reason"].startswith("speak: no speech engine") and voice["status"] == "skipped"
    assert set(voice) == set(cov.build_coverage([], None)[0])  # the stored row shape is served as-is
    assert auth_client.get(f"/api/results/{run_id}/coverage?status=bogus").status_code == 400
    assert auth_client.get("/api/results/999999/coverage").status_code == 404


def test_older_runs_get_a_derived_table_or_none(auth_client):
    tagged = _store(_run("tagged names", list(ENDPOINTS)))
    body = auth_client.get(f"/api/results/{tagged}/coverage?limit=50").json()
    rows = {r["feature"]: r for r in body["items"]}
    assert set(rows) == {"files", "chat"} and body["summary"]["stored"] is False
    assert rows["files"]["requests"] == 50 and rows["files"]["p95_ms"] == 300 and rows["files"]["exact"] is False
    plain = _store(_run("plain names", [_endpoint("/api/thing", 3)]))
    assert auth_client.get(f"/api/results/{plain}").json()["coverage"] is None
    empty = auth_client.get(f"/api/results/{plain}/coverage").json()
    assert empty["items"] == [] and empty["total"] == 0


def test_results_coverage_needs_login(client):
    assert client.get("/api/results/1/coverage").status_code == 401


def test_import_stores_the_coverage_of_a_run_json(auth_client, runner, tmp_path):
    run = runner.with_coverage(_run("imported with coverage", list(ENDPOINTS)), SIDECAR)
    path = tmp_path / "run.json"
    path.write_text(json.dumps(run), encoding="utf-8")
    assert runner.main(["--import", str(path)]) == 0
    stored = next(i for i in auth_client.get("/api/results?limit=50").json()["items"]
                  if i["name"] == "imported with coverage")
    assert stored["coverage"]["stored"] is True and stored["endpoint_count"] == len(ENDPOINTS)


def test_results_page_shows_the_coverage_section(auth_client):
    r = auth_client.get("/results", headers={"accept": "text/html"})
    assert r.status_code == 200 and 'id="cov-rows"' in r.text and "Feature coverage" in r.text
    assert "--with-media" in r.text
    js = (ROOT / "app" / "static" / "js" / "pages" / "results.js").read_text(encoding="utf-8")
    assert "/coverage" in js and "liveList(" in js


# ------------------------------------------------------------------------------------------ the locustfile
def test_every_catalogued_feature_has_a_task_group(cov):
    source = (STRESS_DIR / "locustfile.py").read_text(encoding="utf-8")
    guarded = set(re.findall(r'@guarded\("([a-z_]+)"\)', source))
    keys = {k for k, _, _ in cov.FEATURES}
    assert keys == guarded, f"missing task groups: {keys - guarded}, unknown: {guarded - keys}"
    # every request name carries its feature: call()/page() build "[feature] ..." names, raw client calls too
    raw_names = re.findall(r'name="(\[[a-z_]+\][^"]*)"', source)
    assert raw_names and all(cov.feature_of(n) in keys for n in raw_names)
    for item in (*cov.AI_ITEMS, *cov.MEDIA_ITEMS):
        assert item in keys
    # the test never sends, decides, powers off, blocks, resets, purges or changes settings / skills / devices
    forbidden = [r"/send\b", r"/power\b", r"/block\b", r"/unblock\b", r"/api/guard/social/\w", r"/api/settings/reset",
                 r"/api/approvals/[{\[]", r"/purge\b", r"/recycle/empty", r"/api/vault/(reset|rekey|restore)",
                 r'"POST",\s*"/api/vault/meta"', r'"(POST|PATCH|DELETE)",\s*f?"/api/devices', r"/api/mail/poll",
                 r'"(PATCH|PUT)",\s*"/api/settings', r'"POST",\s*f?"/api/skills', r"/api/system/gemma-source",
                 r"/api/away/seen", r"/history/clear"]
    for pattern in forbidden:
        assert not re.search(pattern, source), pattern


def test_locustfile_loads_in_locust():
    proc = subprocess.run([sys.executable, "-m", "locust", "-f", str(STRESS_DIR / "locustfile.py"), "--list"],  # noqa: S603 - fixed argument list
                          capture_output=True, text=True, timeout=120, cwd=str(ROOT), check=False)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-2000:]
    assert "ElvinUser" in out and "AnonymousVisitor" in out
