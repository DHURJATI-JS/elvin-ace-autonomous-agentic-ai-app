# ruff: noqa: F811 - pytest fixtures imported from tests/test_code_support.py
"""Code pages parity: recent projects in the sidebar (API + live block), the vendored CodeMirror editor under the
strict CSP, the run history, the usage panel, the slower-model banner and the history switch on the pages."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from tests.conftest import NONCE_ATTR_RE, NONCE_HEADER_RE, api_headers
from tests.test_code_support import (  # noqa: F401 - fixtures
    _restore_legal_acceptance,
    code_client,
    make_project,
    run,
)

CM_DIR = "app/static/vendor/codemirror"


def test_recent_projects_api_orders_by_activity(code_client, make_project):
    from app.db.session import get_sessionmaker
    from app.models.chat import Project
    from app.models.code_models import CodeRun

    old = make_project("Old but busy")
    new = make_project("New")
    hidden = make_project("Archived one")
    later = datetime.now(UTC) + timedelta(hours=1)

    async def prepare() -> None:
        async with get_sessionmaker()() as db:
            db.add(CodeRun(project_id=old["id"], command="pytest", status="ok", created_at=later))
            (await db.get(Project, hidden["id"])).archived = True
            await db.commit()

    run(prepare())
    data = code_client.get("/api/code/recent-projects", headers=api_headers(code_client)).json()
    ids = [i["id"] for i in data["items"]]
    assert ids[0] == old["id"] and new["id"] in ids and hidden["id"] not in ids
    assert len(ids) <= 10 and data["limit"] == 10
    first = data["items"][0]
    assert first["url"] == f"/code/p/{old['id']}" and first["name"] == "Old but busy" and first["active"] == 0
    capped = code_client.get("/api/code/recent-projects?limit=500", headers=api_headers(code_client)).json()
    assert capped["limit"] == 10


def test_recent_projects_block_is_in_the_sidebar(code_client):
    r = code_client.get("/code", headers={"accept": "text/html"})
    assert r.status_code == 200
    assert 'id="recent-projects"' in r.text and 'id="recent-projects-list"' in r.text
    nonce = NONCE_HEADER_RE.search(r.headers["content-security-policy"]).group(1)
    tag = re.search(r'<script type="module" src="[^"]*code-recent\.js[^"]*" nonce="([^"]+)"', r.text)
    assert tag and tag.group(1) == nonce


def test_editor_loads_vendored_codemirror_under_the_csp(code_client, make_project):
    p = make_project("Editor", {"app.py": "print(1)\n"})
    r = code_client.get(f"/code/p/{p['id']}/editor", headers={"accept": "text/html"})
    assert r.status_code == 200
    nonce = NONCE_HEADER_RE.search(r.headers["content-security-policy"]).group(1)
    assert set(NONCE_ATTR_RE.findall(r.text)) == {nonce}
    scripts = re.findall(r'<script src="([^"]+)" nonce="([^"]+)"', r.text)
    cm = [s for s, n in scripts if "vendor/codemirror/" in s]
    assert any("codemirror.min.js" in s for s in cm) and any("mode/python/python.min.js" in s for s in cm)
    assert any("addon/search/search.min.js" in s for s in cm) and len(cm) == 26
    assert all(n == nonce for s, n in scripts)
    assert "vendor/codemirror/codemirror.min.css" in r.text and "addon/dialog/dialog.min.css" in r.text
    assert 'id="upload-folder-input"' in r.text and "webkitdirectory" in r.text and 'id="run-history"' in r.text
    page = r.text.split('id="code-page"', 1)[1].split("</main>", 1)[0]
    assert ' style="' not in page and "onclick=" not in page


def test_vendored_codemirror_files_are_served_and_safe(code_client):
    from pathlib import Path

    from app.core.config import BASE_DIR

    folder = Path(BASE_DIR) / CM_DIR
    license_text = (folder / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text and "Marijn Haverbeke" in license_text
    for path in folder.rglob("*.js"):
        text = path.read_text(encoding="utf-8")
        assert "eval(" not in text and "new Function" not in text, path.name
    r = code_client.get("/static/vendor/codemirror/codemirror.min.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]
    assert b"CodeMirror" in r.content[:2000] or b"CodeMirror" in r.content


def test_project_pages_have_the_banner_usage_panel_and_switch(code_client, make_project):
    p = make_project("Shell", {"app.py": "print(1)\n"})
    for tab in ("", "/editor", "/history", "/bughunt", "/vulns", "/git"):
        r = code_client.get(f"/code/p/{p['id']}{tab}", headers={"accept": "text/html"})
        assert r.status_code == 200, tab
        assert 'id="slow-model-banner"' in r.text and 'id="code-usage"' in r.text and "code-shell.js" in r.text
    hub = code_client.get("/code", headers={"accept": "text/html"})
    assert 'id="slow-model-banner"' in hub.text and 'id="code-usage"' in hub.text
    history = code_client.get(f"/code/p/{p['id']}/history", headers={"accept": "text/html"})
    assert 'id="history-toggle"' in history.text and 'role="switch"' in history.text
    project = code_client.get(f"/code/p/{p['id']}", headers={"accept": "text/html"})
    assert 'id="run-history-list"' in project.text
