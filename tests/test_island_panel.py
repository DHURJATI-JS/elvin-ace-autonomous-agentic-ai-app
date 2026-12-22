"""The activity pill's full view (Dynamic Island): GET /api/jobs/{job_id}/steps and the front-end wiring.

The endpoint is read-only: auth (anonymous -> 401), 404 for unknown jobs and for another user's job, the job's
log oldest first without debug lines, pagination, a safe job summary (model / effort, never prompts) and scrubbed
messages. The static checks make sure the shell wires the panel module and that its CSS was built.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

from tests.conftest import ADMIN_USER, run_db

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "app" / "static" / "js" / "core"
NODE = ROOT / ".venv" / "Lib" / "site-packages" / "playwright" / "driver" / "node.exe"
JSON = {"accept": "application/json"}
_CREATED: list[tuple[object, str]] = []  # (client, job id) rows to remove after each test


@pytest.fixture
def made_jobs(client):
    """Removes the jobs a test made (before the client stops): "running" rows would count as AI queue work
    (in-flight) for the tests that run after these."""
    yield
    from sqlalchemy import delete

    from app.models.jobs import Job, JobLog

    while _CREATED:
        _client, job_id = _CREATED.pop()

        async def go(db, job_id=job_id):
            await db.execute(delete(JobLog).where(JobLog.job_id == job_id))
            await db.execute(delete(Job).where(Job.id == job_id))
            await db.commit()

        run_db(client, go)


def _admin_id(client) -> int:
    from app.models.user import User

    return run_db(client, lambda db: db.scalar(select(User.id).where(User.email == ADMIN_USER)))


def _add_job(client, *, user_id: int | None, lines: list[tuple[str, str]], status: str = "running",
             payload: dict | None = None, chat_id: int | None = None) -> str:
    from app.models.jobs import Job, JobLog

    job_id = str(uuid.uuid4())

    async def go(db):
        db.add(Job(id=job_id, kind="chat.turn", title="Answer about the weather", status=status, progress=0.4,
                   payload=payload or {}, user_id=user_id, chat_id=chat_id))
        await db.flush()
        for level, message in lines:
            db.add(JobLog(job_id=job_id, level=level, source="chat.turn", message=message))
            await db.flush()  # one row at a time: ids follow the order of the lines
        await db.commit()

    run_db(client, go)
    _CREATED.append((client, job_id))
    return job_id


# ------------------------------------------------------------------------------------------------ endpoint
def test_steps_need_login(client):
    r = client.get(f"/api/jobs/{uuid.uuid4()}/steps", headers=JSON, follow_redirects=False)
    assert r.status_code == 401


def test_unknown_job_is_404(auth_client):
    assert auth_client.get(f"/api/jobs/{uuid.uuid4()}/steps", headers=JSON).status_code == 404
    assert auth_client.get(f"/api/jobs/{'x' * 80}/steps", headers=JSON).status_code == 404


def test_another_users_job_is_404(auth_client, made_jobs):
    job_id = _add_job(auth_client, user_id=987654, lines=[("step", "Secret plan of somebody else")])
    r = auth_client.get(f"/api/jobs/{job_id}/steps", headers=JSON)
    assert r.status_code == 404
    assert "Secret plan" not in r.text


def test_steps_oldest_first_without_debug_and_safe_summary(auth_client, made_jobs):
    me = _admin_id(auth_client)
    lines = [("info", "Queued: Answer about the weather"), ("step", "Planning the answer"),
             ("debug", "internal noise"), ("warn", "The web search was slow"),
             ("step", "Writing [SQL: SELECT secret FROM t] tail"), ("error", "value enc1:QUJDREVGR0hJSktM leaked"),
             ("ok", "Done: Answer about the weather (3.2s)")]
    job_id = _add_job(auth_client, user_id=me, lines=lines, chat_id=None,
                      payload={"effort": "high", "model": "gemma-3", "prompt": "my private question"})
    r = auth_client.get(f"/api/jobs/{job_id}/steps", headers=JSON)
    assert r.status_code == 200, r.text
    body = r.json()
    messages = [item["message"] for item in body["items"]]
    assert messages[:4] == ["Queued: Answer about the weather", "Planning the answer", "The web search was slow",
                            "Writing"]
    assert "internal noise" not in messages  # debug lines are left out
    assert "enc1:" not in messages[4] and "[encrypted]" in messages[4]
    assert [item["level"] for item in body["items"]] == ["info", "step", "warn", "step", "error", "ok"]
    assert all(item["t"] > 0 and item["source"] == "chat.turn" for item in body["items"])
    assert body["next_offset"] is None
    job = body["job"]
    assert job["id"] == job_id and job["kind"] == "chat.turn" and job["status"] == "running"
    assert job["title"] == "Answer about the weather" and abs(job["progress"] - 0.4) < 1e-6
    assert job["effort"] == "high" and job["model"] == "gemma-3"
    assert "my private question" not in r.text  # never the prompt


def test_jobs_without_owner_are_visible(auth_client, made_jobs):
    job_id = _add_job(auth_client, user_id=None, lines=[("step", "Refreshing market data")], status="succeeded")
    r = auth_client.get(f"/api/jobs/{job_id}/steps", headers=JSON)
    assert r.status_code == 200
    assert r.json()["job"]["status"] == "succeeded"
    assert [i["message"] for i in r.json()["items"]] == ["Refreshing market data"]


def test_steps_are_paginated(auth_client, made_jobs):
    me = _admin_id(auth_client)
    job_id = _add_job(auth_client, user_id=me, lines=[("step", f"Step {n}") for n in range(1, 8)])
    first = auth_client.get(f"/api/jobs/{job_id}/steps?limit=3", headers=JSON).json()
    assert [i["message"] for i in first["items"]] == ["Step 1", "Step 2", "Step 3"]
    assert first["next_offset"] == 3 and first["limit"] == 3
    second = auth_client.get(f"/api/jobs/{job_id}/steps?offset=3&limit=3", headers=JSON).json()
    assert [i["message"] for i in second["items"]] == ["Step 4", "Step 5", "Step 6"]
    last = auth_client.get(f"/api/jobs/{job_id}/steps?offset=6&limit=3", headers=JSON).json()
    assert [i["message"] for i in last["items"]] == ["Step 7"] and last["next_offset"] is None
    huge = auth_client.get(f"/api/jobs/{job_id}/steps?limit=100000", headers=JSON).json()
    assert huge["limit"] == 300 and len(huge["items"]) == 7


def test_steps_endpoint_is_read_only(auth_client, made_jobs):
    me = _admin_id(auth_client)
    job_id = _add_job(auth_client, user_id=me, lines=[("step", "x")])
    assert auth_client.post(f"/api/jobs/{job_id}/steps", headers=JSON).status_code in (403, 405)


# ------------------------------------------------------------------------------------------------ front end
def test_shell_wires_the_panel_module():
    shell = (JS / "shell.js").read_text(encoding="utf-8")
    assert re.search(r'from "\./island-panel\.js"', shell)
    assert "toggleIslandPanel" in shell and "recordJobLine" in shell and "initIslandPanel" in shell
    # the pill is a real button that says what it opens
    assert re.search(r'el\("button", \{[^}]*class: "island hidden"', shell)
    assert '"aria-expanded": "false"' in shell and '"aria-haspopup": "dialog"' in shell


def test_panel_module_contract():
    src = (JS / "island-panel.js").read_text(encoding="utf-8")
    for name in ("export function initIslandPanel", "export function toggleIslandPanel",
                 "export function refreshIslandPanel", "export function recordJobLine",
                 "export function jobFinished"):
        assert name in src, name
    assert "/api/jobs/" in src and "/steps" in src and "/cancel" in src
    assert 'role: "dialog"' in src and '"aria-modal": "true"' in src
    assert "confirmDialog" in src  # stopping a job is confirmed first
    assert "Escape" in src and '"Tab"' in src  # Esc closes, focus stays inside
    for banned in ("innerHTML", "alert(", "window.confirm", "confirm(\"", "eval("):
        assert banned not in src, banned


def test_js_job_records_and_history_merge(tmp_path):
    """The state kept for the full view: capped step logs, finished jobs kept (oldest dropped), retried jobs keep
    their log, and the saved history merged with live lines without doubles (run in Playwright's node)."""
    node = str(NODE) if NODE.exists() else shutil.which("node")
    if not node:
        pytest.skip("no node binary")
    module = (JS / "island-panel.js").as_uri()
    script = tmp_path / "island_test.mjs"
    script.write_text(f"""
globalThis.window = {{}};
globalThis.document = {{ querySelector: () => null }};
const m = await import({json.dumps(module)});
const state = {{ jobs: new Map() }};
let renders = 0;
m.initIslandPanel({{ state, render: () => {{ renders += 1; }} }});
m.jobStarted({{ job_id: "a", title: "Reply", kind: "chat.turn", chat_id: 7 }});
const a = state.jobs.get("a");
for (let i = 1; i <= 305; i++) {{
  m.recordJobLine(a, {{ t: 1000 + i, level: i % 2 ? "step" : "weird", message: "line " + i }});
}}
const capped = {{ count: a.log.length, first: a.log[0].message, seq: a.logSeq, level: a.log[0].level }};
m.jobStarted({{ job_id: "a", title: "Reply", kind: "chat.turn", chat_id: 7 }});  // a retry keeps the log
const kept = state.jobs.get("a").log.length;
m.jobFinished({{ job_id: "a", status: "failed", error: "The model was not reachable" }});
const failed = {{ status: state.jobs.get("a").status, error: state.jobs.get("a").error }};
for (let i = 0; i < 14; i++) {{
  m.jobStarted({{ job_id: "f" + i, title: "Job " + i }});
  m.jobFinished({{ job_id: "f" + i, status: "succeeded" }});
}}
const finished = [...state.jobs.values()].filter((j) => j.status !== "running").length;
const newest = state.jobs.has("f13") && !state.jobs.has("a");
const b = {{ job_id: "b", log: [], logSeq: 0 }};
m.recordJobLine(b, {{ t: 2000.4, level: "step", message: "Planning" }});
m.recordJobLine(b, {{ t: 2003.0, level: "info", message: "live only" }});
m.recordJobLine(b, {{ t: 2009.0, level: "step", message: "Writing" }});
m.mergeHistory(b, [
  {{ id: 1, t: 1999.0, level: "info", message: "Queued: Reply" }},
  {{ id: 2, t: 2000.0, level: "step", message: "Planning" }},
  {{ id: 3, t: 2008.9, level: "step", message: "Writing" }},
]);
const merged = {{ lines: b.log.map((l) => l.message), epoch: b.logEpoch, seqs: b.log.map((l) => l.seq) }};
m.mergeHistory(b, [{{ id: 1, t: 1999.0, level: "info", message: "Queued: Reply" }}]);  // a reload: no doubles
const again = b.log.map((l) => l.message);
console.log(JSON.stringify({{ capped, kept, failed, finished, newest, merged, again }}));
""", encoding="utf-8")
    done = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=60,  # noqa: S603
                          check=True)
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["capped"] == {"count": 300, "first": "line 6", "seq": 305, "level": "info"}
    assert out["kept"] == 300
    assert out["failed"] == {"status": "failed", "error": "The model was not reachable"}
    assert out["finished"] == 12 and out["newest"] is True  # FINISHED_KEEP: the oldest ones drop off
    assert out["merged"]["lines"] == ["Queued: Reply", "Planning", "live only", "Writing"]
    assert out["merged"]["epoch"] == 1 and out["merged"]["seqs"] == sorted(out["merged"]["seqs"])
    assert out["again"] == ["Queued: Reply", "live only"]


def test_panel_css_is_built():
    source = (ROOT / "app" / "static" / "src" / "tailwind.css").read_text(encoding="utf-8")
    assert "island panel (Part 2)" in source
    built = (ROOT / "app" / "static" / "css" / "tailwind.css").read_text(encoding="utf-8")
    for cls in (".island-panel", ".ip-log", ".ip-job"):
        assert cls in built, cls
