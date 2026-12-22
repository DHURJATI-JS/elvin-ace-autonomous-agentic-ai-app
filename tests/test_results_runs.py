"""/results: the Locust CSV parser (fixture files in Locust 2.x format), storing runs, the results API + page, and
the runner's helpers (duration parsing, the Locust argument list - never a shell - and --import)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from tests.conftest import api_headers

PCT = "50%,66%,75%,80%,90%,95%,98%,99%,99.9%,99.99%,100%"
STATS = f"""Type,Name,Request Count,Failure Count,Median Response Time,Average Response Time,Min Response Time,Max Response Time,Average Content Size,Requests/s,Failures/s,{PCT}
GET,/api/chats?offset=[n],120,0,45,52.3,12,310,820.5,4.0,0.0,45,55,60,66,80,120,200,250,310,310,310
POST,/api/chats/[id]/messages (send AI),30,3,900,1100.2,300,5200,400.0,1.0,0.1,900,1000,1200,1300,2000,3000,4500,5200,5200,5200,5200
GET,/api/never,0,0,0,0,0,0,0,0.0,0.0,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A
,Aggregated,150,3,50,262.1,12,5200,736.4,5.0,0.1,50,60,75,90,300,1100,3000,4500,5200,5200,5200
"""  # noqa: E501 - verbatim Locust CSV
HISTORY = f"""Timestamp,User Count,Type,Name,Requests/s,Failures/s,{PCT},Total Request Count,Total Failure Count,Total Median Response Time,Total Average Response Time,Total Min Response Time,Total Max Response Time,Total Average Content Size
1765900000,2,,Aggregated,0.000000,0.000000,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A,0,0,0,0,0,0,0
1765900001,4,GET,/api/chats?offset=[n],2.000000,0.000000,40,41,42,43,44,45,46,47,48,48,48,8,0,40,41.0,12,48,800
1765900001,4,,Aggregated,2.500000,0.000000,40,41,42,43,44,45,46,47,48,48,48,10,0,40,45.0,12,100,800
1765900002,5,,Aggregated,5.000000,0.100000,50,60,75,90,300,1100,3000,4500,5200,5200,5200,30,1,50,100.0,12,5200,700
"""  # noqa: E501 - verbatim Locust CSV
FAILURES = """Method,Name,Error,Occurrences,First Seen,Last Seen
POST,/api/chats/[id]/messages (send AI),"HTTPError('500 Server Error: Internal Server Error')",3,2026-12-16T10:00:01Z,2026-12-16T10:00:02Z
GET,/api/ghost,"ConnectionResetError(10054)",1,,
"""  # noqa: E501 - verbatim Locust CSV
EXCEPTIONS = """Count,Message,Traceback,Nodes
1,KeyError: 'id',"Traceback (most recent call last):
  File ""locustfile.py"", line 1, in task
KeyError: 'id'",local
"""


@pytest.fixture
def locust_csv(tmp_path: Path) -> Path:
    prefix = tmp_path / "locust"
    for suffix, body in (("_stats.csv", STATS), ("_stats_history.csv", HISTORY), ("_failures.csv", FAILURES),
                         ("_exceptions.csv", EXCEPTIONS)):
        Path(f"{prefix}{suffix}").write_text(body, encoding="utf-8")
    return prefix


def test_parser_reads_locust_csv(locust_csv):
    from app.services.stress_results import parse_locust_csv

    run = parse_locust_csv(locust_csv, name="fixture run")
    assert run["name"] == "fixture run"
    assert run["requests"] == 150 and run["failures"] == 3 and run["rps"] == 5.0
    assert (run["p50_ms"], run["p95_ms"], run["p99_ms"], run["max_ms"]) == (50, 1100, 4500, 5200)
    assert run["users"] == 5 and run["duration_s"] == 3  # peak users and measured length from the history
    names = [e["name"] for e in run["endpoints"]]
    assert names[0] == "/api/chats?offset=[n]" and "Aggregated" not in names
    chats = run["endpoints"][0]
    assert chats["p95"] == 120 and chats["median_ms"] == 45 and chats["failure_pct"] == 0.0
    send = next(e for e in run["endpoints"] if e["name"].startswith("/api/chats/[id]"))
    assert send["failures"] == 3 and send["failure_pct"] == 10.0
    assert send["errors"] == [{"error": "HTTPError('500 Server Error: Internal Server Error')", "occurrences": 3}]
    never = next(e for e in run["endpoints"] if e["name"] == "/api/never")
    assert never["p95"] == 0.0  # "N/A" -> 0
    ghost = next(e for e in run["endpoints"] if e["name"] == "/api/ghost")  # failure of an endpoint not in stats
    assert ghost["errors"][0]["occurrences"] == 1
    assert [p["t"] for p in run["history"]] == [1765900000, 1765900001, 1765900002]  # Aggregated rows only
    assert run["history"][-1] == {"t": 1765900002, "users": 5, "rps": 5.0, "fps": 0.1, "p50": 50, "p95": 1100,
                                  "p99": 4500, "avg_ms": 100.0, "requests": 30, "failures": 1}
    assert "KeyError" in run["notes"] and run["exceptions"][0]["count"] == 1
    json.dumps(run)  # JSON-serialisable for data/results/*.json


def test_parser_requires_stats(tmp_path):
    from app.services.stress_results import parse_locust_csv

    with pytest.raises(FileNotFoundError):
        parse_locust_csv(tmp_path / "missing")


def _store(run: dict) -> int:
    from app.db.session import get_sessionmaker
    from app.services.stress_results import save_run

    async def go() -> int:
        async with get_sessionmaker()() as db:
            row = await save_run(db, run)
            await db.commit()
            return row.id

    return asyncio.run(go())


def test_results_api_lists_seeded_runs(auth_client, locust_csv):
    from app.services.stress_results import parse_locust_csv

    first = _store(parse_locust_csv(locust_csv, name="run A", users=10, duration_s=60))
    second = _store(parse_locust_csv(locust_csv, name="run B", users=20, duration_s=120))
    page = auth_client.get("/api/results?limit=1").json()
    assert page["items"][0]["id"] == second and page["next_offset"] == 1 and page["total"] >= 2
    item = page["items"][0]
    assert item["name"] == "run B" and item["users"] == 20 and item["duration_s"] == 120
    assert item["requests"] == 150 and item["failure_pct"] == 2.0 and item["p95_ms"] == 1100
    assert "endpoints" not in item  # the list stays light
    nxt = auth_client.get("/api/results?limit=1&offset=1").json()["items"][0]
    assert nxt["id"] == first
    detail = auth_client.get(f"/api/results/{first}").json()
    assert len(detail["endpoints"]) == 4 and len(detail["history"]) == 3
    assert {f["name"] for f in detail["failures_detail"]} == {"/api/chats/[id]/messages (send AI)", "/api/ghost"}
    assert auth_client.get("/api/results/999999").status_code == 404
    assert auth_client.delete(f"/api/results/{first}", headers=api_headers(auth_client)).status_code == 200
    assert auth_client.get(f"/api/results/{first}").status_code == 404


def test_results_page_and_auth(client, auth_client):
    r = auth_client.get("/results", headers={"accept": "text/html"})
    assert r.status_code == 200 and "js/pages/results.js" in r.text and "Disclaimer" in r.text
    assert "run_stress.py" in r.text


def test_results_api_needs_login(client):
    assert client.get("/api/results").status_code == 401
    assert client.get("/results", headers={"accept": "text/html"}, follow_redirects=False).status_code == 303


def test_runs_are_capped(client, locust_csv, monkeypatch):
    from sqlalchemy import func, select

    from app.db.session import get_sessionmaker
    from app.models.system import StressRun
    from app.services import stress_results

    monkeypatch.setattr(stress_results, "MAX_RUNS", 2)
    run = stress_results.parse_locust_csv(locust_csv)
    for _ in range(3):
        _store(run)

    async def count() -> int:
        async with get_sessionmaker()() as db:
            return int((await db.execute(select(func.count()).select_from(StressRun))).scalar_one())

    assert asyncio.run(count()) == 2


def test_runner_helpers_and_import(client, locust_csv, tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "stress"))
    try:
        import run_stress
    finally:
        sys.path.pop(0)
    from app.services.stress_results import parse_locust_csv, write_json

    assert run_stress.parse_duration("90") == 90 and run_stress.parse_duration("1h30m") == 5400
    with pytest.raises(ValueError):
        run_stress.parse_duration("ten minutes")
    cmd = run_stress.build_command(host="http://127.0.0.1:8777", users=5, spawn_rate=1, run_time_s=30,
                                   csv_prefix=tmp_path / "locust", ai=False)
    assert cmd[:3] == [sys.executable, "-m", "locust"] and "--headless" in cmd and "--csv-full-history" in cmd
    assert cmd[cmd.index("--exclude-tags") + 1] == "ai" and all(isinstance(c, str) for c in cmd)
    run = parse_locust_csv(locust_csv, name="imported run")
    path = write_json(run, tmp_path, "imported")
    assert run_stress.main(["--import", str(path)]) == 0
    assert any("slowest p95" in line for line in run_stress.summary_lines(run))
