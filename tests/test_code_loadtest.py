"""Load Test (Locust): target allow-list, config limits, CSV parsing, command builder, CSV export, approvals for
AI-initiated runs, API auth/CSRF, presets, and one real headless Locust run against a local HTTP server."""

from __future__ import annotations

import asyncio
import http.server
import importlib.util
import ipaddress
import json
import sys
import threading
from pathlib import Path

import pytest

from app.services.code import loadtest as lt
from app.services.code.loadtest import ConfigError, TargetRefused
from tests.conftest import api_headers, drain_jobs

STATS_CSV = """Type,Name,Request Count,Failure Count,Median Response Time,Average Response Time,Min Response Time,\
Max Response Time,Average Content Size,Requests/s,Failures/s,50%,66%,75%,80%,90%,95%,98%,99%,99.9%,99.99%,100%
GET,/,49,0,3,4.07,2.25,13.74,2.0,17.94,0.0,3,4,4,4,6,13,13,13,13,13,13
GET,missing page,18,18,3,7.30,2.54,39.43,0.0,6.59,6.59,3,4,5,5,28,39,39,39,39,39,39
,Aggregated,67,18,3,4.94,2.25,39.43,1.46,24.53,6.59,3,4,4,5,7,13,28,39,39,39,39
"""
FAILURES_CSV = """Method,Name,Error,Occurrences,First Seen,Last Seen
GET,missing page,HTTPError('404 Client Error: Not Found for url: missing page'),18,2026-12-16T05:09:33Z,\
2026-12-16T05:09:35Z
"""
HISTORY_HEADER = ("Timestamp,User Count,Type,Name,Requests/s,Failures/s,50%,66%,75%,80%,90%,95%,98%,99%,99.9%,"
                  "99.99%,100%,Total Request Count,Total Failure Count,Total Median Response Time,"
                  "Total Average Response Time,Total Min Response Time,Total Max Response Time,"
                  "Total Average Content Size")


def _hist(ts: int, users: int, name: str, total: int, fails: int, p50: str = "3", p95: str = "9") -> str:
    typ = "" if name == "Aggregated" else "GET"
    return (f"{ts},{users},{typ},{name},0.000000,0.000000,{p50},4,4,4,5,{p95},9,9,9,9,9,{total},{fails},3,4.5,"
            "2.0,13.0,1.5")


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module", autouse=True)
def _fresh_legal_state_afterwards():
    """The session database is shared by every test module: leave the admin as found by modules that expect a
    first login (test_core_flow's legal-gate test runs after this file)."""
    yield
    from sqlalchemy import update

    from app.db.session import get_sessionmaker
    from app.models.user import User

    async def reset():
        async with get_sessionmaker()() as db:
            await db.execute(update(User).values(legal_accepted=None))
            await db.commit()

    run(reset())


@pytest.fixture(autouse=True)
def _own_lan_address(monkeypatch):
    """This computer's own LAN address in these tests (deterministic, independent of the real machine)."""
    async def own():
        return {ipaddress.ip_address("192.168.50.7")}
    monkeypatch.setattr(lt, "_own_addresses", own)


@pytest.fixture
def fake_dns(monkeypatch):
    table: dict[str, list[str]] = {}

    async def resolve(host, port):
        if host not in table:
            raise OSError("unknown host")
        return table[host]

    monkeypatch.setattr(lt, "_resolve", resolve)
    return table


def _project_id(client) -> int:
    h = api_headers(client)
    for item in client.get("/api/projects?limit=100", headers=h).json()["items"]:
        if item["name"] == "Load test demo":
            return item["id"]
    r = client.post("/api/projects", json={"name": "Load test demo"}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _cfg(**over):
    base = {"users": 10, "spawn_rate": 5, "duration_s": 60,
            "endpoints": [{"method": "GET", "path": "/", "weight": 1, "name": ""}]}
    base.update(over)
    return base


# ------------------------------------------------------------------ target allow-list
@pytest.mark.parametrize("url,expected", [
    ("http://127.0.0.1:5000", "http://127.0.0.1:5000"),
    ("http://192.168.1.20:8080/api/", "http://192.168.1.20:8080/api"),
    ("http://10.0.0.5", "http://10.0.0.5"),
    ("https://172.16.3.4:9443", "https://172.16.3.4:9443"),
    ("https://[::1]:8443", "https://[::1]:8443"),
    ("http://169.254.10.20:8080", "http://169.254.10.20:8080"),
])
def test_local_and_lan_targets_allowed(url, expected, fake_dns):
    assert run(lt.validate_target(url)) == expected


def test_hostnames_are_resolved_and_every_address_checked(fake_dns):
    fake_dns["myapp.lan"] = ["192.168.1.30"]
    assert run(lt.validate_target("http://myapp.lan:3000")) == "http://myapp.lan:3000"
    fake_dns["mixed.example"] = ["192.168.1.30", "8.8.8.8"]
    with pytest.raises(TargetRefused, match="outside this computer"):
        run(lt.validate_target("http://mixed.example:3000"))
    with pytest.raises(TargetRefused, match="Cannot resolve"):
        run(lt.validate_target("http://nowhere.invalid:3000"))


def test_public_targets_refused_unless_allowed_in_env(fake_dns, monkeypatch):
    fake_dns["example.com"] = ["93.184.216.34"]
    for url in ("http://8.8.8.8", "https://example.com"):
        with pytest.raises(TargetRefused, match="LOADTEST_ALLOW_PUBLIC"):
            run(lt.validate_target(url))
    monkeypatch.setenv("LOADTEST_ALLOW_PUBLIC", "true")
    assert run(lt.validate_target("https://example.com")) == "https://example.com"
    assert run(lt.validate_target("http://8.8.8.8:8080")) == "http://8.8.8.8:8080"
    with pytest.raises(TargetRefused, match="metadata"):  # still refused with the switch on
        run(lt.validate_target("http://169.254.169.254/latest"))


@pytest.mark.parametrize("url,message", [
    ("http://169.254.169.254", "metadata"),
    ("http://[fd00:ec2::254]", "metadata"),
    ("http://0.0.0.0:8080", "not a valid load-test target"),
    ("http://224.0.0.1:8080", "not a valid load-test target"),
    ("ftp://127.0.0.1/", "Only http"),
    ("127.0.0.1:8000", "Only http"),
    ("http://admin:pw@127.0.0.1:5000", "Credentials"),
    ("http://127.0.0.1:99999", "not a valid URL"),
    ("http://127.0.0.1:5000/?debug=1", "only the base address"),
    ("", "Enter the address"),
    ("http://127.0.0.1:5000/a b", "spaces"),
])
def test_bad_targets_refused(url, message, fake_dns):
    with pytest.raises(TargetRefused, match=message):
        run(lt.validate_target(url))


def test_metadata_hostname_refused(fake_dns):
    fake_dns["meta.example"] = ["169.254.169.254"]
    with pytest.raises(TargetRefused, match="metadata"):
        run(lt.validate_target("http://meta.example/"))


def test_own_infrastructure_and_the_app_itself_refused(fake_dns, monkeypatch):
    from app.core.config import get_settings

    s = get_settings()
    fake_dns["localhost"] = ["127.0.0.1", "::1"]
    with pytest.raises(TargetRefused, match="Elvin Ace itself"):
        run(lt.validate_target(f"http://127.0.0.1:{s.PORT}"))
    with pytest.raises(TargetRefused, match="Elvin Ace itself"):  # this computer's own LAN address
        run(lt.validate_target(f"http://192.168.50.7:{s.PORT}"))
    with pytest.raises(TargetRefused, match="Elvin Ace itself"):
        run(lt.validate_target(f"http://localhost:{s.PORT}"))
    with pytest.raises(TargetRefused, match="Redis"):
        run(lt.validate_target("http://127.0.0.1:6379"))
    with pytest.raises(TargetRefused, match="ClamAV"):
        run(lt.validate_target(f"http://127.0.0.1:{s.CLAMAV_PORT}"))
    with pytest.raises(TargetRefused, match="Docker engine"):
        run(lt.validate_target("http://127.0.0.1:2375"))
    # the same port on ANOTHER machine of the LAN is somebody else's service: allowed
    assert run(lt.validate_target(f"http://192.168.1.99:{s.PORT}")).endswith(f":{s.PORT}")
    # a LAN gateway: exactly that host + port is refused
    monkeypatch.setattr(s, "GATEWAY_BASE_URL", "http://192.168.1.50:8000/v1")
    monkeypatch.setattr(s, "DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:5544/db")
    with pytest.raises(TargetRefused, match="LLM gateway"):
        run(lt.validate_target("http://192.168.1.50:8000"))
    assert run(lt.validate_target("http://192.168.1.50:8001")) == "http://192.168.1.50:8001"
    with pytest.raises(TargetRefused, match="database"):
        run(lt.validate_target("http://127.0.0.1:5544"))


# ------------------------------------------------------------------ configuration
def test_config_normalised_and_defaults():
    cfg = lt.validate_config({"users": "25", "duration_s": 30, "endpoints": [
        {"method": "post", "path": "/items", "weight": "3", "name": "create", "body": '{"a": 1}'},
        {"method": "GET", "path": "/items", "body": '{"ignored": true}'}]})
    assert cfg["users"] == 25 and cfg["spawn_rate"] == 10.0 and cfg["duration_s"] == 30
    assert cfg["wait"] == "short" and cfg["verify_tls"] is True
    assert cfg["endpoints"][0] == {"method": "POST", "path": "/items", "weight": 3, "name": "create", "body": {"a": 1}}
    assert "body" not in cfg["endpoints"][1]  # GET requests never send a body


@pytest.mark.parametrize("over,message", [
    ({"users": 0}, "Users must be between"),
    ({"users": 501}, "Users must be between"),
    ({"users": 2.5}, "whole number"),
    ({"users": True}, "must be a number"),
    ({"users": 5, "spawn_rate": 6}, "Spawn rate"),
    ({"spawn_rate": 0}, "Spawn rate"),
    ({"users": 400, "spawn_rate": 150}, "at most 100"),
    ({"duration_s": 4}, "Duration must be between"),
    ({"duration_s": 1801}, "Duration must be between"),
    ({"wait": "forever"}, "Think time"),
    ({"endpoints": []}, "at least one endpoint"),
    ({"endpoints": [{"method": "GET", "path": "/"}] * 31}, "At most 30 endpoints"),
    ({"endpoints": [{"method": "TRACE", "path": "/"}]}, "method must be one of"),
    ({"endpoints": [{"method": "GET", "path": "items"}]}, "must start with /"),
    ({"endpoints": [{"method": "GET", "path": "//evil.example/x"}]}, "must start with /"),
    ({"endpoints": [{"method": "GET", "path": "/http://evil"}]}, "no host or scheme"),
    ({"endpoints": [{"method": "GET", "path": "/a b"}]}, "spaces"),
    ({"endpoints": [{"method": "GET", "path": "/", "weight": 0}]}, "weight must be between"),
    ({"endpoints": [{"method": "GET", "path": "/", "weight": 101}]}, "weight must be between"),
    ({"endpoints": [{"method": "GET", "path": "/", "name": "x" * 81}]}, "at most 80"),
    ({"endpoints": [{"method": "POST", "path": "/", "body": "{not json"}]}, "valid JSON"),
    ({"endpoints": [{"method": "POST", "path": "/", "body": {"blob": "x" * 11000}}]}, "larger than 10 KB"),
])
def test_config_limits(over, message):
    with pytest.raises(ConfigError, match=message):
        lt.validate_config(_cfg(**over))


# ------------------------------------------------------------------ CSV parsing
def test_parse_locust_stats_and_failures():
    total, endpoints = lt.parse_stats_csv(STATS_CSV)
    assert total["requests"] == 67 and total["failures"] == 18 and total["p95"] == 13.0
    assert total["rps"] == 24.53 and total["fail_ratio"] == round(18 / 67, 4)
    assert [e["name"] for e in endpoints] == ["/", "missing page"]
    assert endpoints[1]["failures"] == 18 and endpoints[1]["p99"] == 39.0 and endpoints[0]["method"] == "GET"
    failures = lt.parse_failures_csv(FAILURES_CSV)
    assert failures == [{"method": "GET", "name": "missing page", "occurrences": 18,
                         "error": "HTTPError('404 Client Error: Not Found for url: missing page')"}]
    assert lt.parse_stats_csv("") == ({}, [])


def test_history_points_use_exact_interval_rates_and_tail_reads_only_new_rows(tmp_path):
    path = tmp_path / "run_stats_history.csv"
    rows = [HISTORY_HEADER, _hist(100, 0, "Aggregated", 0, 0, "N/A", "N/A"), _hist(101, 5, "/", 20, 1),
            _hist(101, 5, "Aggregated", 20, 1), _hist(103, 10, "Aggregated", 80, 5)]
    path.write_text("\n".join(rows) + "\n" + "104,10,,Aggre", encoding="utf-8")  # last line still being written
    tail = lt.HistoryTail(path)
    state: dict = {}
    points = lt.history_points(tail.read_new(), state)
    assert [p["t"] for p in points] == [0, 1, 3]
    assert points[0]["p50"] is None and points[1]["users"] == 5
    assert points[1]["rps"] == 20.0 and points[1]["fail_s"] == 1.0
    assert points[2]["rps"] == 30.0 and points[2]["fail_s"] == 2.0  # (80-20)/2 s and (5-1)/2 s
    assert tail.read_new() == []  # nothing complete was added
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("gated" + "\n")  # completes the half-written line (column count wrong -> ignored)
        fh.write(_hist(105, 10, "Aggregated", 120, 5) + "\n")
    more = lt.history_points(tail.read_new(), state)
    assert [p["t"] for p in more] == [5] and more[0]["rps"] == 20.0
    assert len(lt.downsample([{"t": i} for i in range(5000)], 1800)) == 1800


# ------------------------------------------------------------------ process
def test_command_env_and_files_carry_no_user_code_or_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "x" * 36)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret@db/x")
    monkeypatch.setenv("ADMIN_PASSWORD", "hunter2")
    cfg = lt.validate_config(_cfg(users=12, spawn_rate=4, duration_s=45, endpoints=[
        {"method": "GET", "path": "/x\";__import__('os').system('calc')#", "name": "\"); evil()#"}]))
    cmd = lt.build_command(tmp_path, "http://127.0.0.1:5000", cfg)
    assert cmd[:3] == [sys.executable, "-m", "locust"]
    for flag, value in (("-u", "12"), ("-r", "4"), ("-t", "45s"), ("--host", "http://127.0.0.1:5000"),
                        ("--csv", str(tmp_path / "run")), ("-f", str(tmp_path / "locustfile.py"))):
        assert cmd[cmd.index(flag) + 1] == value
    for flag in ("--headless", "--csv-full-history", "--only-summary", "--exit-code-on-error"):
        assert flag in cmd
    env = lt.build_env(tmp_path)
    for secret in ("GITHUB_TOKEN", "DATABASE_URL", "ADMIN_PASSWORD", "SECRET_KEY", "DATA_ENCRYPTION_KEY"):
        assert secret not in env
    assert env["HOME"] == str(tmp_path) and env["USERPROFILE"] == str(tmp_path)
    lt.write_run_files(tmp_path, cfg)
    assert (tmp_path / "locustfile.py").read_text(encoding="utf-8") == lt.LOCUSTFILE  # never generated from input
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["endpoints"][0]["name"] == "\"); evil()#" and data["timeout_s"] == lt.REQUEST_TIMEOUT_S
    compile(lt.LOCUSTFILE, "locustfile.py", "exec")  # the template itself is valid Python


def test_csv_export_is_formula_injection_safe():
    from app.models.code_models import CodeLoadTest

    test = CodeLoadTest(id=1, project_id=1, name="x", target="http://127.0.0.1:5000",
                        stats={"requests": 3, "failures": 1, "rps": 1.5, "p95": 12.0},
                        endpoints=[{"method": "GET", "name": "=HYPERLINK(\"http://evil\")", "requests": 2,
                                    "failures": 1, "p95": 12.0},
                                   {"method": "POST", "name": "@SUM(A1)", "requests": 1, "failures": 0}],
                        failures=[{"method": "GET", "name": "+cmd", "error": "-boom", "occurrences": 1}],
                        history=[{"t": 0, "users": 1, "rps": 1.0, "fail_s": 0.0, "p50": 3, "p95": 9, "avg": 4,
                                  "requests": 1, "failures": 0}])
    text = lt.to_csv(test)
    assert "'=HYPERLINK" in text and "'@SUM(A1)" in text and "'+cmd" in text and "'-boom" in text
    assert "\n=" not in text and ",=" not in text and ",@" not in text
    assert text.splitlines()[0].startswith("Type,Name,Requests,Failures")
    assert "Aggregated" in text
    hist = lt.to_csv(test, "history")
    assert hist.splitlines()[0].startswith("second,users,requests_per_s") and len(hist.splitlines()) == 2


# ------------------------------------------------------------------ AI tool: approval first, always
def _approvals(kind: str) -> list:
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval

    async def go():
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(Approval).where(Approval.kind == kind)
                                          .order_by(Approval.id))).scalars().all())
    return run(go())


def _tests_of(project_id: int) -> list:
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.code_models import CodeLoadTest

    async def go():
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(CodeLoadTest).where(CodeLoadTest.project_id == project_id)
                                          .order_by(CodeLoadTest.id))).scalars().all())
    return run(go())


def test_ai_tool_needs_approval_before_anything_runs(auth_client):
    from app.skills.tools import ToolContext

    pid = _project_id(auth_client)
    before = len(_tests_of(pid))
    bad = run(lt.tool_load_test(ToolContext(user_id=1), project=pid, target="http://8.8.8.8", users=2, duration=5))
    assert bad["ok"] is False and "LOADTEST_ALLOW_PUBLIC" in bad["error"]
    res = run(lt.tool_load_test(ToolContext(user_id=1), project=pid, target="http://127.0.0.1:5000", users=3,
                                duration=5, paths=["/health", "api/items"]))
    assert res["ok"] is True and res["pending_approval"]
    assert len(_tests_of(pid)) == before  # nothing created or run before the user decides
    appr = next(a for a in _approvals("code.loadtest") if a.id == res["pending_approval"])
    assert appr.status == "pending" and appr.risk == "high"
    items = appr.preview["items"]
    assert "Target: http://127.0.0.1:5000" in items and "GET /api/items (weight 1)" in items
    assert any("own" in i for i in items)
    # declining runs nothing
    r = auth_client.post(f"/api/approvals/{appr.id}", json={"approve": False}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "declined"
    assert len(_tests_of(pid)) == before


def test_ai_tool_inside_a_job_waits_for_the_decision(auth_client):
    from app.db.session import get_sessionmaker
    from app.services import approvals
    from app.skills.tools import ToolContext

    pid = _project_id(auth_client)
    before = len(_tests_of(pid))

    async def scenario():
        ctx = ToolContext(job_id="job-loadtest-test", user_id=1)
        task = asyncio.create_task(lt.tool_load_test(ctx, project=pid, target="http://127.0.0.1:5000", users=2,
                                                     duration=5))
        appr_id = None
        for _ in range(100):
            await asyncio.sleep(0.05)
            from sqlalchemy import select

            from app.models.approvals import Approval

            async with get_sessionmaker()() as db:
                appr_id = (await db.execute(select(Approval.id).where(Approval.job_id == "job-loadtest-test",
                                                                      Approval.status == "pending"))).scalar()
            if appr_id:
                break
        assert appr_id and not task.done()  # still waiting: nothing ran
        async with get_sessionmaker()() as db:
            await approvals.decide(db, appr_id, False, by="test")
        return await asyncio.wait_for(task, timeout=15)

    result = run(scenario())
    assert result["ok"] is False and result["status"] == "declined"
    assert len(_tests_of(pid)) == before


def test_ai_tool_approved_queues_the_run_and_stop_cancels_it(auth_client):
    from app.skills.tools import ToolContext

    pid = _project_id(auth_client)
    res = run(lt.tool_load_test(ToolContext(user_id=1), project=pid, target="http://127.0.0.1:5000", users=2,
                                duration=5))
    h = api_headers(auth_client)
    r = auth_client.post(f"/api/approvals/{res['pending_approval']}", json={"approve": True}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "executed", r.text
    test_id = r.json()["result"]["test_id"]
    test = auth_client.get(f"/api/code/loadtests/{test_id}", headers=h).json()
    assert test["status"] == "queued" and test["job_id"] and test["config"]["users"] == 2
    stop = auth_client.post(f"/api/code/loadtests/{test_id}/stop", json={}, headers=api_headers(auth_client))
    assert stop.status_code == 200 and stop.json()["status"] == "stopped"
    job = auth_client.get(f"/api/jobs/{test['job_id']}", headers=h).json()
    assert job["status"] == "cancelled"  # the queued job will never run
    assert auth_client.get(f"/api/code/loadtests/{test_id}", headers=h).json()["status"] == "stopped"
    assert auth_client.delete(f"/api/code/loadtests/{test_id}", headers=api_headers(auth_client)).status_code == 200


# ------------------------------------------------------------------ API: auth, CSRF, validation, page, presets
def test_anonymous_is_refused(client):
    r = client.get("/api/code/projects/1/loadtests", headers={"Accept": "application/json"})
    assert r.status_code == 401
    r = client.post("/api/code/projects/1/loadtests", json={"target": "http://127.0.0.1:5000"},
                    headers={"Accept": "application/json"})
    assert r.status_code in (401, 403)


def test_api_csrf_authorisation_and_validation(auth_client, fake_dns):
    pid = _project_id(auth_client)
    body = {"target": "http://127.0.0.1:5000", "users": 2, "duration_s": 10, "authorised": True,
            "endpoints": [{"method": "GET", "path": "/"}]}
    r = auth_client.post(f"/api/code/projects/{pid}/loadtests", json=body, headers={"Accept": "application/json"})
    assert r.status_code == 403  # no CSRF token
    r = auth_client.post(f"/api/code/projects/{pid}/loadtests", json={**body, "authorised": False},
                         headers=api_headers(auth_client))
    assert r.status_code == 400 and "authorised" in r.json()["detail"]
    r = auth_client.post(f"/api/code/projects/{pid}/loadtests", json={**body, "target": "http://8.8.8.8"},
                         headers=api_headers(auth_client))
    assert r.status_code == 400 and "local network" in r.json()["detail"]
    r = auth_client.post(f"/api/code/projects/{pid}/loadtests", json={**body, "users": 9999},
                         headers=api_headers(auth_client))
    assert r.status_code == 400 and "Users must be between" in r.json()["detail"]
    assert auth_client.get("/api/code/projects/999999/loadtests", headers=api_headers(auth_client)).status_code == 404


def test_page_renders_with_chart_and_module(auth_client):
    pid = _project_id(auth_client)
    r = auth_client.get(f"/code/p/{pid}/loadtest", headers={"accept": "text/html"})
    assert r.status_code == 200, r.text[:300]
    assert "js/pages/code-loadtest.js" in r.text and "vendor/chart.umd.min.js" in r.text
    assert "authorised to test" in r.text and 'id="lt-form"' in r.text
    assert 'style="' not in r.text.split('id="code-page"', 1)[1].split("</main>", 1)[0]


def test_presets_crud_and_limit(auth_client, monkeypatch):
    from app.services.code import limits

    pid = _project_id(auth_client)
    h = api_headers(auth_client)
    for p in auth_client.get(f"/api/code/projects/{pid}/loadtest-presets", headers=h).json()["items"]:
        auth_client.delete(f"/api/code/loadtest-presets/{p['id']}", headers=api_headers(auth_client))
    monkeypatch.setattr(limits, "LOADTEST_PRESETS_PER_PROJECT", 2)
    body = {"name": "Smoke", "target": "http://127.0.0.1:5000", "users": 3, "duration_s": 20,
            "endpoints": [{"method": "GET", "path": "/", "weight": 2}]}
    first = auth_client.post(f"/api/code/projects/{pid}/loadtest-presets", json=body, headers=api_headers(auth_client))
    assert first.status_code == 200 and first.json()["config"]["endpoints"][0]["weight"] == 2
    again = auth_client.post(f"/api/code/projects/{pid}/loadtest-presets", json={**body, "users": 4},
                             headers=api_headers(auth_client))
    assert again.json()["id"] == first.json()["id"] and again.json()["config"]["users"] == 4  # same name = update
    assert auth_client.post(f"/api/code/projects/{pid}/loadtest-presets", json={**body, "name": "Second"},
                            headers=api_headers(auth_client)).status_code == 200
    third = auth_client.post(f"/api/code/projects/{pid}/loadtest-presets", json={**body, "name": "Third"},
                             headers=api_headers(auth_client))
    assert third.status_code == 409 and "Limit reached" in third.json()["detail"]
    bad = auth_client.post(f"/api/code/projects/{pid}/loadtest-presets", json={**body, "name": "X", "users": 0},
                           headers=api_headers(auth_client))
    assert bad.status_code == 400
    listed = auth_client.get(f"/api/code/projects/{pid}/loadtest-presets", headers=h).json()["items"]
    assert [p["name"] for p in listed] == ["Second", "Smoke"]
    for p in listed:
        assert auth_client.delete(f"/api/code/loadtest-presets/{p['id']}",
                                  headers=api_headers(auth_client)).status_code == 200


def test_stop_kills_the_run_and_keeps_partial_results(auth_client, monkeypatch, tmp_path):
    """Stop cancels the Locust task (the process is killed by procs.run_process); stats written so far are kept."""
    from app.db.session import get_sessionmaker
    from app.models.chat import Project
    from app.models.code_models import CodeLoadTest

    seen: dict = {}

    async def fake_run_process(args, *, timeout, env, cwd, max_output, **kwargs):
        folder = Path(cwd)
        seen["args"], seen["env"] = list(args), dict(env)
        (folder / "run_stats.csv").write_text(STATS_CSV, encoding="utf-8")
        (folder / "run_failures.csv").write_text(FAILURES_CSV, encoding="utf-8")
        (folder / "run_stats_history.csv").write_text(
            HISTORY_HEADER + "\n" + _hist(100, 5, "Aggregated", 20, 1) + "\n", encoding="utf-8")
        await asyncio.sleep(3600)  # a long test - until Stop cancels it

    monkeypatch.setattr(lt, "run_process", fake_run_process)
    monkeypatch.setattr(lt, "locust_available", lambda: True)
    pid = _project_id(auth_client)
    holder: dict = {}

    async def scenario():
        async with get_sessionmaker()() as db:
            project = await db.get(Project, pid)
            test = await lt.start(db, project, target="http://127.0.0.1:5000", config=_cfg(duration_s=600),
                                  enqueue_job=False)
            holder["id"] = test.id
        runner = asyncio.create_task(lt.run(holder["id"], user_id=1))
        for _ in range(200):
            await asyncio.sleep(0.02)
            if holder["id"] in lt._RUNNING and "args" in seen:
                break
        async with get_sessionmaker()() as db:
            row = await db.get(CodeLoadTest, holder["id"])
            assert row.status == "running"
            assert (await lt.stop_test(db, row))["status"] == "stopping"
        return await asyncio.wait_for(runner, timeout=10)

    try:
        summary = run(scenario())
        assert summary["status"] == "stopped" and summary["ok"] is False
        assert summary["requests"] == 67 and summary["failures"] == 18
        assert "--headless" in seen["args"] and "GITHUB_TOKEN" not in seen["env"]
        test = auth_client.get(f"/api/code/loadtests/{holder['id']}", headers=api_headers(auth_client)).json()
        assert test["status"] == "stopped" and len(test["endpoints"]) == 2 and test["history"]
        assert test["failures"][0]["occurrences"] == 18 and not test["running"]
    finally:
        if "id" in holder:
            auth_client.delete(f"/api/code/loadtests/{holder['id']}", headers=api_headers(auth_client))


# ------------------------------------------------------------------ one real headless Locust run
class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep the test output clean
        pass

    def do_GET(self):
        if self.path == "/":
            body = b"ok"
            self.send_response(200)
        else:
            body = b""
            self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length)
        ok = json.loads(data or b"{}").get("name") == "elvin"
        self.send_response(201 if ok else 400)
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.mark.skipif(importlib.util.find_spec("locust") is None, reason="locust is not installed")
def test_real_headless_locust_run(auth_client, monkeypatch):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    events: list[tuple[str, dict]] = []

    async def capture(user_id, event, data):
        events.append((event, data))

    monkeypatch.setattr(lt, "emit_user", capture)
    monkeypatch.setattr(lt, "MIN_DURATION_S", 2)
    try:
        port = server.server_address[1]
        pid = _project_id(auth_client)
        body = {"target": f"http://127.0.0.1:{port}", "name": "integration", "users": 4, "spawn_rate": 4,
                "duration_s": 3, "wait": "none", "authorised": True,
                "endpoints": [{"method": "GET", "path": "/", "weight": 3},
                              {"method": "GET", "path": "/missing", "weight": 1, "name": "missing page"},
                              {"method": "POST", "path": "/items", "weight": 1, "body": '{"name": "elvin"}'}]}
        r = auth_client.post(f"/api/code/projects/{pid}/loadtests", json=body, headers=api_headers(auth_client))
        assert r.status_code == 200, r.text
        test_id = r.json()["id"]
        assert r.json()["status"] == "queued"
        # one run per project at a time
        again = auth_client.post(f"/api/code/projects/{pid}/loadtests", json=body, headers=api_headers(auth_client))
        assert again.status_code == 400 and "already running" in again.json()["detail"]
        drain_jobs()
        h = api_headers(auth_client)
        test = auth_client.get(f"/api/code/loadtests/{test_id}", headers=h).json()
        assert test["status"] == "done", test
        assert test["stats"]["requests"] > 0
        names = {e["name"]: e for e in test["endpoints"]}
        assert {"/", "missing page", "/items"} <= set(names)
        assert names["/"]["failures"] == 0 and names["missing page"]["failures"] == names["missing page"]["requests"]
        assert names["/items"]["failures"] == 0  # the JSON body arrived
        assert any("404" in f["error"] for f in test["failures"])
        assert test["history"] and test["history"][-1]["requests"] > 0
        assert all(e == "code.loadtest.point" and d["test_id"] == test_id for e, d in events)
        csv_resp = auth_client.get(f"/api/code/loadtests/{test_id}/csv", headers=h)
        assert csv_resp.status_code == 200 and csv_resp.headers["content-type"].startswith("text/csv")
        assert "missing page" in csv_resp.text and "Aggregated" in csv_resp.text
        assert not Path(lt.run_dir(test_id)).exists()  # run folder cleaned up
        listed = auth_client.get(f"/api/code/projects/{pid}/loadtests?limit=5", headers=h).json()
        assert listed["items"][0]["id"] == test_id
        assert auth_client.delete(f"/api/code/loadtests/{test_id}", headers=api_headers(auth_client)).status_code == 200
    finally:
        server.shutdown()
        server.server_close()
