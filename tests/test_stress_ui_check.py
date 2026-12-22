"""The UI check of the stress test (scripts/stress/ui_check.py, run_stress.py --ui): the layout probe in a real browser,
that the check can only read, how the result is stored with a run, and the /results API that serves it."""

from __future__ import annotations

import asyncio
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.conftest import run_db

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts" / "stress") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts" / "stress"))

import run_stress  # noqa: E402
import ui_check  # noqa: E402

PHONE = ui_check.WIDTHS[0]
STYLE = (
    "<meta name='viewport' content='width=device-width'><style>body{margin:0;font:16px sans-serif;background:#fff;"
    "color:#111}button{display:block;width:120px;height:40px;margin:30px 10px}</style>"
)
GOOD = f"<!doctype html><html><head>{STYLE}</head><body><main id='main'><h1>Fine</h1><button>Save</button></main>"
BAD = f"""<!doctype html><html><head>{STYLE}</head><body><main id="main">
<div id="wide" style="width:600px;height:20px;background:#eee">wide</div>
<button id="under">Under</button><div id="lid" style="position:absolute;left:0;top:40px;width:200px;height:80px;background:#ddd"></div>
<button id="a" style="display:inline-block;width:16px;height:16px;margin:200px 0 0;padding:0">a</button><button id="b"
 style="display:inline-block;width:16px;height:16px;margin:0;padding:0">b</button>
<p id="pale" style="color:#ccc">hard to read</p><p id="soft" style="color:#888">a bit pale</p>
<div style="overflow-x:auto;width:200px"><table id="table" style="width:900px"><tr><td>scrolls on its own</td></tr></table></div>
<div style="height:0;overflow:hidden"><button id="collapsed" style="width:9px;height:9px">x</button></div>
</main><script>fetch("/api/change", {{method: "POST"}}).catch(() => 0); fetch("/api/missing"); setTimeout(() => {{ throw new Error("boom"); }}, 0)</script>
</body></html>"""  # noqa: E501 - a test page


@pytest.fixture
def site():
    """A tiny app: the login form, one good and one bad page, and a log of every request that arrived."""
    seen: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: str = "", headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            for key, value in {"Content-Type": "text/html", **(headers or {})}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self) -> None:
            seen.append(("GET", self.path))
            if self.path == "/auth/login":
                self._send(
                    200,
                    "<form method='post' action='/auth/login'><input name='username'><input name='password' "
                    "type='password'><button>Go</button></form>",
                )
            elif self.path == "/results":
                self._send(200 if "ok=1" in (self.headers.get("Cookie") or "") else 401, BAD)
            elif self.path in ("/", "/notes"):
                self._send(200, GOOD)
            else:
                self._send(404)

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            seen.append(("POST", self.path))
            good = self.path == "/auth/login" and "password=right" in body
            self._send(303 if good else 403, "", {"Location": "/", "Set-Cookie": "ok=1; Path=/"} if good else None)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()


def run_check(host: str, **kw) -> dict:
    pytest.importorskip("playwright.async_api")
    options = ui_check.Options(host=host, user="demo", password=kw.pop("password", "right"), **kw)
    try:
        return asyncio.run(ui_check.check(options))
    except ui_check.UiCheckError as exc:
        if "no browser" in str(exc):
            pytest.skip(str(exc))
        raise


def test_the_probe_finds_layout_problems_and_never_writes(site):
    host, seen = site
    result = run_check(host, pages=("results", "notes"), widths=(PHONE,))
    rows = {r["page"]: r for r in result["rows"]}
    assert rows["notes"]["ok"] and rows["notes"]["issues"] == [] and rows["notes"]["load_ms"] >= 0
    bad = rows["results"]
    found = {(i["kind"], i["severity"]): i for i in bad["issues"]}
    assert not bad["ok"] and bad["errors"] >= 6
    assert (
        "scrolls sideways" in found["overflow", "error"]["detail"]
        or "sticks out" in found["overflow", "error"]["detail"]
    )
    assert "Under" in found["covered", "error"]["detail"]
    assert "16 x 16 px" in found["target", "error"]["detail"]
    assert "hard to read" in found["contrast", "error"]["detail"]
    assert "a bit pale" in found["contrast", "warn"]["detail"]
    assert "boom" in found["console", "error"]["detail"]
    assert "404 GET /api/missing" in found["request", "error"]["detail"]
    text = str(bad["issues"])
    assert "#table" not in text and "collapsed" not in text  # scrolls by itself / inside a collapsed box
    # read-only: the login is the only changing request that reached the server, the page's own POST was stopped
    assert [s for s in seen if s[0] == "POST"] == [("POST", "/auth/login")]
    assert "api/change" not in text
    assert result["summary"]["pages"] == 2 and result["summary"]["passed"] == 1
    assert result["summary"]["widths"] == {"phone": {"checked": 2, "passed": 1}}


def test_a_refused_login_stops_the_check_without_showing_the_password(site):
    host, _seen = site
    with pytest.raises(ui_check.UiCheckError) as err:
        run_check(host, password="wrong-secret", pages=("notes",), widths=(PHONE,), timeout_s=2)
    assert "could not sign in" in str(err.value) and "wrong-secret" not in str(err.value)
    assert "wrong-secret" not in repr(ui_check.Options(host=host, user="demo", password="wrong-secret"))


def test_pages_and_rows():
    main = ui_check.page_list()
    keys = {k for k, _label, _path in main}
    assert {"results", "stress", "loadtest", "chat", "files", "settings"} <= keys and "office_doc" not in keys
    assert len(ui_check.page_list(["all"])) == len(ui_check.PAGES) > len(main)
    assert [k for k, _l, _p in ui_check.page_list(["notes", "files"])] == ["files", "notes"]
    with pytest.raises(ui_check.UiCheckError, match="unknown page"):
        ui_check.page_list(["nope"])
    row = ui_check.finish_row(
        {
            "page": "x",
            "label": "X",
            "width": "phone",
            "theme": "dark",
            "load_ms": 12,
            "issues": [
                {"kind": "cut", "severity": "warn", "where": "p", "detail": "d" * 900},
                *({"kind": "covered", "severity": "error", "where": f"b{i}", "detail": "d"} for i in range(30)),
            ],
        }
    )
    assert row["errors"] == 30 and row["warnings"] == 1 and not row["ok"]
    assert len(row["issues"]) == ui_check.MAX_ISSUES and row["issues"][0]["severity"] == "error"
    clean = ui_check.finish_row({"page": "y", "label": "Y", "width": "desktop", "theme": "dark", "load_ms": 40})
    lines = ui_check.summary_lines({"summary": ui_check.summarise([row, clean]), "rows": [row, clean]})
    assert lines[0].startswith("UI check: 1 of 2 page views passed (2 pages), 30 problem(s)") and len(lines) == 2


UI = {
    "summary": {},
    "rows": [
        {
            "page": "notes",
            "label": "Notes",
            "path": "/notes",
            "width": w,
            "ok": True,
            "errors": 0,
            "warnings": 0,
            "load_ms": ms,
            "issues": [],
        }
        for w, ms in (("phone", 120), ("tablet", 140), ("desktop", 100))
    ]
    + [
        {
            "page": "files",
            "label": "Files",
            "path": "/files",
            "width": "phone",
            "errors": 1,
            "warnings": 1,
            "load_ms": 300,
            "issues": [
                {"kind": "overflow", "severity": "error", "where": "main", "detail": "scrolls <b>sideways</b>"},
                {"kind": "cut", "severity": "warn", "where": "p", "detail": "cut"},
            ],
        },
        {
            "page": "odd",
            "label": "Odd",
            "path": "//evil.example/x",
            "width": "phone",
            "ok": True,
            "load_ms": "junk",
            "issues": "junk",
        },
        {"page": "odd", "width": "watch"},
        "junk",
    ],
}


def store(client, **extra) -> int:
    from app.services.stress_results import save_run

    run = {
        "name": "ui run",
        "users": 2,
        "requests": 10,
        "endpoints": [{"method": "GET", "name": "[files] GET /api/files", "requests": 10, "failures": 0}],
        **extra,
    }

    async def save(db):
        row = await save_run(db, run_stress.db_copy(run))
        await db.commit()
        return row.id

    return run_db(client, save)


def test_results_serve_the_ui_check(auth_client):
    run_id = store(
        auth_client, ui=UI, coverage=[{"feature": "files", "label": "Files", "status": "covered", "requests": 10}]
    )
    run = auth_client.get(f"/api/results/{run_id}").json()
    assert [e["name"] for e in run["endpoints"]] == ["[files] GET /api/files"] and run["endpoint_count"] == 1
    assert run["coverage"]["features"] == 1  # both tables travel with the run
    ui = run["ui"]
    assert (ui["pages"], ui["pages_ok"], ui["checked"], ui["passed"], ui["errors"], ui["warnings"]) == (
        3,
        2,
        5,
        4,
        1,
        1,
    )
    assert ui["widths"] == {
        "phone": {"checked": 3, "passed": 2},
        "tablet": {"checked": 1, "passed": 1},
        "desktop": {"checked": 1, "passed": 1},
    }
    assert ui["median_load_ms"] == 140 and ui["max_load_ms"] == 300
    listed = next(r for r in auth_client.get("/api/results").json()["items"] if r["id"] == run_id)
    assert listed["ui"]["passed"] == 4 and listed["endpoint_count"] == 1

    rows = auth_client.get(f"/api/results/{run_id}/ui?limit=1").json()
    assert rows["total"] == 3 and rows["next_offset"] == 1 and rows["summary"]["errors"] == 1
    first = rows["items"][0]  # pages with problems first
    assert first["page"] == "files" and not first["ok"] and first["views"]["phone"]["issues"][0]["kind"] == "overflow"
    assert [p["page"] for p in auth_client.get(f"/api/results/{run_id}/ui?status=failed").json()["items"]] == ["files"]
    passed = {p["page"]: p for p in auth_client.get(f"/api/results/{run_id}/ui?status=passed").json()["items"]}
    assert set(passed) == {"notes", "odd"} and set(passed["notes"]["views"]) == {"phone", "tablet", "desktop"}
    assert passed["odd"]["path"] == "" and passed["odd"]["views"][
        "phone"
    ] == {  # nothing of an imported file is trusted
        "ok": True,
        "errors": 0,
        "warnings": 0,
        "load_ms": None,
        "issues": [],
    }
    assert auth_client.get(f"/api/results/{run_id}/ui?status=x").status_code == 400
    assert auth_client.get("/api/results/999999/ui").status_code == 404


def test_a_run_without_ui_check_and_the_page(auth_client):
    run_id = store(auth_client)
    assert auth_client.get(f"/api/results/{run_id}").json()["ui"] is None
    assert auth_client.get(f"/api/results/{run_id}/ui").json()["items"] == []
    html = auth_client.get("/results", headers={"accept": "text/html"}).text
    assert 'id="ui-card"' in html and "--ui" in html and 'data-ui-filter="failed"' in html


def test_ui_results_need_the_login(client):
    assert client.get("/api/results/1/ui", headers={"accept": "application/json"}).status_code == 401


def test_run_stress_ui_never_fails_the_run(monkeypatch, capsys):
    async def broken(_options, log=print):
        raise ui_check.UiCheckError("no browser (Error): run  python -m playwright install chromium")

    monkeypatch.setattr(ui_check, "check", broken)
    assert run_stress.ui_check("http://127.0.0.1:9", "demo", "pw") is None
    assert "UI check skipped: no browser" in capsys.readouterr().err
