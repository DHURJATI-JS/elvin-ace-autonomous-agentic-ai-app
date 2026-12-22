""""Upload this folder as a GitHub repo" end to end with a fake GitHub: a 30-file nested folder attached in the chat
arrives tree-intact (API push and website upload), old split uploads rebuild their tree from the relative paths, the
steps are always searched up (<= 120 words, stored as a site flow and reused), the gridded screenshot comes right
after the page opens, an unsure locate asks the user instead of clicking, and the manifest/timeouts fit."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path

import pytest

from app.skills.handlers import github_repo_upload as gh
from app.skills.tools import TOOLS, Tool, ToolContext
from tests.conftest import api_headers, drain_jobs
from tests.test_files_support import _integrity_safety_net, run, upload  # noqa: F401 - fixtures
from tests.test_folder_upload import attach_in_parts, batch_id, nested_folder, new_chat

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _offline_step_search(monkeypatch):
    """No test here reaches the internet: the web search finds nothing unless a test says otherwise."""
    from app.services.browser import websearch

    async def no_results(query, limit=8):
        return {"ok": False, "query": query, "results": [], "error": "offline (tests)"}

    monkeypatch.setattr(websearch, "web_search", no_results)


@pytest.fixture
def approve_all(monkeypatch):
    from app.services import approvals

    asked: list[str] = []

    async def fake_create(kind, title, summary="", **kw):
        asked.append(title)

        class Appr:
            id = 4711
        return Appr()

    async def approved(approval_id, timeout=0):
        return "approved"

    monkeypatch.setattr(approvals, "create_approval", fake_create)
    monkeypatch.setattr(approvals, "wait_for_decision", approved)
    return asked


@pytest.fixture
def fake_github(monkeypatch):
    """A fake GitHub behind the code module's API tools: create_repo makes an empty repository, push copies the
    workspace folder into it (path -> bytes) exactly as it is on disk."""
    from app.services import workspace as ws

    remote: dict[str, dict[str, bytes]] = {}

    async def create_repo(ctx, name, private=True, description=None):
        remote[f"octo/{name}"] = {}
        return {"ok": True, "full_name": f"octo/{name}", "url": f"https://github.com/octo/{name}", "private": private}

    async def push(ctx, repo, folder=None, project=None, message=None):
        base = ws.resolve(folder)
        for dirpath, _dirs, names in os.walk(base):
            for fname in names:
                full = Path(dirpath) / fname
                remote[repo][full.relative_to(base).as_posix()] = full.read_bytes()
        return {"ok": True, "url": f"https://github.com/{repo}", "files": len(remote[repo])}

    schema_create = {"type": "object", "properties": {"name": {"type": "string"}, "private": {"type": "boolean"},
                                                      "description": {"type": "string"}},
                     "required": ["name"], "additionalProperties": False}
    schema_push = {"type": "object", "properties": {"repo": {"type": "string"}, "folder": {"type": "string"},
                                                    "project": {"type": "string"}, "message": {"type": "string"}},
                   "required": ["repo"], "additionalProperties": False}
    monkeypatch.setitem(TOOLS, "github.create_repo", Tool("github.create_repo", "create", create_repo, schema_create,
                                                          risk="high", confirm=True))
    monkeypatch.setitem(TOOLS, "github.push", Tool("github.push", "push", push, schema_push, risk="high", confirm=True))
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "t" * 36)
    return remote


def attached_chat(client, files: dict[str, bytes], text: str) -> tuple[int, list[int]]:
    batch = batch_id()
    ids = [f["id"] for b in attach_in_parts(client, files, batch) for f in b["files"]]
    cid = new_chat(client)
    r = client.post(f"/api/chats/{cid}/messages", headers=api_headers(client),
                    json={"content": text, "folders": [{"batch": batch, "file_ids": ids}]})
    assert r.status_code == 200, r.text
    return cid, ids


def expected_tree(files: dict[str, bytes]) -> dict[str, bytes]:
    return {path.split("/", 1)[1]: data for path, data in files.items()}


# ------------------------------------------------------------------------------------------- tree intact
def test_30_file_folder_is_pushed_tree_intact_through_the_api(auth_client, fake_github, approve_all):
    name = f"tree-demo-{uuid.uuid4().hex[:6]}"
    files = nested_folder(name)
    text = f"upload this folder as a github repo called {name}"
    cid, ids = attached_chat(auth_client, files, text)
    assert len(ids) == 30
    ctx = ToolContext(chat_id=cid, user_id=1, extra={"user_text": text})
    res = asyncio.run(gh.run_github_repo_upload(ctx, {"request": text}))
    assert res["ok"] and res["method"] == "api", res
    assert res["repository_name"] == name and res["private"] is True
    pushed = fake_github[f"octo/{name}"]
    assert pushed == expected_tree(files)  # every file, every sub-folder, both README.md files
    assert pushed["README.md"] == b"# Demo\n" and pushed["docs/README.md"] == b"# Docs\n"
    assert approve_all == [f"Create GitHub repo '{name}' and push 30 files"]
    drain_jobs()


def test_folder_with_secrets_goes_file_by_file_with_its_tree(auth_client, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(get_settings(), "GITHUB_TOKEN", None)
    name = f"site-{uuid.uuid4().hex[:6]}"
    files = nested_folder(name, 28)
    files.update({f"{name}/.env": b"TOKEN=1", f"{name}/src/old.pyc": b"junk"})
    cid, _ids = attached_chat(auth_client, files, "upload this folder as a public github repo")
    seen: dict = {}

    async def fake_browser(ctx, *, name, private, description, files, message):
        seen.update(name=name, private=private, files={f[1]: f[0] for f in files})
        return {"ok": True, "method": "browser", "repo_url": f"https://github.com/me/{name}"}

    monkeypatch.setattr(gh, "via_browser", fake_browser)
    res = asyncio.run(gh.run_github_repo_upload(ToolContext(chat_id=cid, user_id=1),
                                                {"request": "upload this folder as a public github repo"}))
    assert res["ok"] and seen["name"] == name and seen["private"] is False
    tree = {path: data for path, data in expected_tree(files).items() if path not in (".env", "src/old.pyc")}
    assert set(seen["files"]) == set(tree) and len(tree) == 28
    assert {(s["path"], s["why"]) for s in res["skipped"]} >= {(".env", "secret - never uploaded"),
                                                                ("src/old.pyc", "junk")}
    assert res["plan"][0].startswith("Sign in") and res["steps_source"] in ("builtin", "knowledge")
    drain_jobs()


def test_tool_and_cache_folders_are_never_stored(auth_client):
    """The integrity check never walks them: a stored file there would be reported missing and lock the app."""
    name = f"junk-{uuid.uuid4().hex[:6]}"
    body = attach_in_parts(auth_client, {f"{name}/main.py": b"x = 1", f"{name}/node_modules/x/index.js": b"j",
                                         f"{name}/.git/config": b"[core]", f"{name}/src/__pycache__/m.pyc": b"j",
                                         f"{name}/venv/bin/activate": b"j"}, batch_id())[0]
    assert [f["rel_path"] for f in body["files"]] == [f"{name}/main.py"]
    assert len(body["rejected"]) == 4 and all("not uploaded" in r["reason"] for r in body["rejected"])


def test_old_split_upload_rebuilds_the_tree_from_relative_paths(auth_client):
    name = f"split-{uuid.uuid4().hex[:6]}"
    files = nested_folder(name, 10)
    body = upload(auth_client, list(files.items())).json()  # Files page: split into category folders
    ids = [f["id"] for f in body["files"]]
    assert {f["path"].split("/", 1)[0] for f in body["files"]} >= {"documents", "code"}
    picked = asyncio.run(gh.collect_files(ToolContext(), {"file_ids": ids}))
    assert {f[1] for f in picked["files"]} == set(expected_tree(files))  # README.md and docs/README.md both kept
    assert picked["whole_folder"] is False


def test_two_files_on_the_same_repository_path_are_never_merged(auth_client):
    a = upload(auth_client, [(f"one-{uuid.uuid4().hex[:4]}/notes.txt", b"first")]).json()["files"][0]
    b = upload(auth_client, [(f"two-{uuid.uuid4().hex[:4]}/notes.txt", b"second")]).json()["files"][0]
    picked = asyncio.run(gh.collect_files(ToolContext(), {"file_ids": [a["id"], b["id"]]}))
    repo_paths = [f[1] for f in picked["files"]]
    assert len(repo_paths) == len(set(repo_paths))


# ------------------------------------------------------------------------------------------- inputs from chat
@pytest.mark.parametrize("text,name", [
    ("upload this folder as a github repo called weather-app", "weather-app"),
    ("push it to GitHub as a repository named 'demo-site', public", "demo-site"),
    ("upload this folder as a github repo", None),
    ("publish the repo \"my tools\" please", "my tools"),
])
def test_repository_name_from_plain_words(text, name):
    assert gh.infer_repo_name(text) == name


def test_private_unless_the_user_says_public():
    assert gh.wants_private({}, "upload this folder as a github repo") is True
    assert gh.wants_private({}, "make it a public repo") is False
    assert gh.wants_private({}, "it should not be public") is True
    assert gh.wants_private({"private": False}, "private please") is False


# ------------------------------------------------------------------------------------------- step search
def _forget_site_flows() -> None:
    from sqlalchemy import delete

    from app.db.session import get_sessionmaker
    from app.models.memory import KnowledgeItem

    async def go():
        async with get_sessionmaker()() as db:
            await db.execute(delete(KnowledgeItem).where(KnowledgeItem.domain == gh.SITE_FLOW_DOMAIN))
            await db.commit()

    run(go())


def test_steps_are_searched_summarised_stored_and_reused(client, fake_llm, monkeypatch):
    from app.models.memory import KnowledgeItem
    from app.services.browser import websearch

    _forget_site_flows()
    searches: list[str] = []
    fetched: list[str] = []

    async def search(query, limit=8):
        searches.append(query)
        return {"ok": True, "results": [
            {"title": "Adding a file to a repository - GitHub Docs", "snippet": "Above the list of files, select "
             "Add file, then click Upload files.", "url": "https://docs.github.com/en/repositories/adding-a-file"},
            {"title": "Create a repo", "snippet": "Click New repository, name it, choose visibility.",
             "url": "https://example.com/blog/create-repo"}]}

    async def fetch(url, *, offset=0, limit=6000):
        fetched.append(url)
        return {"ok": True, "text": "Drag and drop the folder, then click Commit changes. " * 20}

    monkeypatch.setattr(websearch, "web_search", search)
    monkeypatch.setattr(websearch, "web_fetch", fetch)
    fake_llm.reply = "\n".join(f"{n}. Step {n}: " + "click the right button carefully " * 8 for n in range(1, 7))
    first = asyncio.run(gh.search_steps(ToolContext(user_id=1)))
    assert first["source"] == "web" and searches and fetched == ["https://docs.github.com/en/repositories/adding-a-file"]
    assert len(first["summary"].split()) <= gh.SITE_FLOW_MAX_WORDS and first["steps"]
    assert "github" in json.dumps(fake_llm.calls[-1]).lower()  # the model summarised the search material

    async def stored():
        from sqlalchemy import select

        from app.db.session import get_sessionmaker

        async with get_sessionmaker()() as db:
            stmt = select(KnowledgeItem).where(KnowledgeItem.domain == gh.SITE_FLOW_DOMAIN)
            return (await db.execute(stmt)).scalars().all()

    [item] = run(stored())
    assert item.title == gh.SITE_FLOW_TITLE and item.status == "pending" and item.indicators["steps"] == first["steps"]
    assert item.source_ref.startswith("https://docs.github.com/")
    searches.clear()
    second = asyncio.run(gh.search_steps(ToolContext(user_id=1)))
    assert second["source"] == "knowledge" and second["steps"] == first["steps"] and searches == []
    _forget_site_flows()


def test_without_a_model_the_snippets_are_summarised(client, monkeypatch):
    from app.services.browser import websearch

    _forget_site_flows()

    async def search(query, limit=8):
        return {"ok": True, "results": [{"title": f"r{i}", "snippet": "word " * 60, "url": f"https://ex.com/{i}"}
                                        for i in range(5)]}

    async def fetch(url, *, offset=0, limit=6000):
        return {"ok": False}

    monkeypatch.setattr(websearch, "web_search", search)
    monkeypatch.setattr(websearch, "web_fetch", fetch)
    flow = asyncio.run(gh.search_steps(ToolContext(user_id=1)))  # the test LLM endpoint is unreachable
    assert flow["source"] == "web" and len(flow["summary"].split()) <= 120
    _forget_site_flows()


# ------------------------------------------------------------------------------------------- browser flow
@pytest.fixture
def fake_service(monkeypatch):
    calls: list[tuple] = []
    state = {"confidence": 0.9, "approve": False, "login": False}

    async def open_tab(url, *, owner="user", user_id=None):
        calls.append(("open_tab", url))
        return {"id": "tab-1"}

    async def screenshot(tab_id, *, grid_overlay=True, save_to_workspace=False, user_id=None):
        calls.append(("screenshot", grid_overlay))
        return {"ok": True, "numbered": 12, "url": "/shots/x.png",
                "artifacts": [{"type": "image", "url": "/shots/x.png", "title": "Screenshot (numbered boxes + grid)"}]}

    async def needs_login(tab_id):
        calls.append(("needs_login",))
        return state["login"]

    async def wait_for_login(tab_id, *, site, ctx=None, timeout=600, user_id=None):
        calls.append(("wait_for_login", timeout))
        return False

    async def locate(tab_id, target, *, purpose="click", ctx=None, **kw):
        calls.append(("locate", target, purpose))
        return {"ok": True, "confidence": state["confidence"], "element_id": 7, "box": [10, 10, 80, 20],
                "point": [50, 20], "text": target, "how": "DOM only", "sources": ["dom"]}

    async def approve_input(tab_id, *, kind, title, summary, items, box=None, label="", risk="medium", ctx=None):
        calls.append(("ask_user", title, box))
        return state["approve"]

    async def click(tab_id, **kw):
        calls.append(("click", kw.get("element_id"), kw.get("approve", True)))
        return {"ok": True, "clicked": "x"}

    for fn in (open_tab, screenshot, needs_login, wait_for_login, locate, approve_input, click):
        monkeypatch.setattr(gh.service, fn.__name__, fn)
    return calls, state


def test_gridded_screenshot_right_after_the_page_opens(fake_service):
    calls, state = fake_service
    state["login"] = True
    token = gh._DEADLINE.set(time.monotonic() + gh.RUN_BUDGET_S)
    try:
        res = asyncio.run(gh.via_browser(ToolContext(user_id=1), name="demo", private=True, description="",
                                         files=[("projects/x/a.txt", "a.txt", 1)], message="m"))
    finally:
        gh._DEADLINE.reset(token)
    assert calls[0] == ("open_tab", "https://github.com/new")
    assert calls[1] == ("screenshot", True)  # gridded, before anything else is looked at
    assert calls[2] == ("needs_login",) and calls[3] == ("wait_for_login", gh.LOGIN_WAIT_S)
    assert res["login_required"] and res["artifacts"][0]["url"] == "/shots/x.png"


def test_unsure_locate_asks_the_user_instead_of_clicking(fake_service):
    calls, state = fake_service
    ctx = ToolContext(user_id=1)
    state["confidence"] = 0.42
    res = asyncio.run(gh.click_target(ctx, "tab-1", "Create repository"))
    assert res["ok"] is False and res["unsure"] and res["declined"]
    assert ("ask_user", "Is this 'Create repository'?", [10, 10, 80, 20]) in calls
    assert not [c for c in calls if c[0] == "click"]  # nothing clicked on a guess
    calls.clear()
    state["approve"] = True
    res = asyncio.run(gh.click_target(ctx, "tab-1", "Create repository"))
    assert res["ok"] and calls[-1] == ("click", 7, False)  # the user approved exactly this element
    calls.clear()
    state["confidence"] = 0.93
    res = asyncio.run(gh.click_target(ctx, "tab-1", "Create repository"))
    assert res["ok"] and [c[0] for c in calls] == ["locate", "click"] and calls[-1] == ("click", 7, True)
    assert pytest.approx(0.6) == gh.LOCATE_MIN_CONFIDENCE


# ------------------------------------------------------------------------------------------- manifest
def test_manifest_inputs_timeouts_and_lock():
    import app.skills.core_tools  # noqa: F401  (registers the core tools for the dry runs)
    from app.skills import integrity

    path = ROOT / "skills" / "builtin" / "github-repo-upload.md"
    report = integrity.verify(path.read_bytes(), filename=path.name, builtin=True)
    assert report.ok, report.to_dict()["errors"]
    manifest = report.manifest
    assert manifest["version"].count(".") == 2
    inputs = manifest["inputs"]
    assert inputs["required"] == [] and {"goal", "file_ids", "repo", "folder"} <= set(inputs["properties"])
    runtime = manifest["limits"]["max_runtime_s"]
    assert runtime > gh.LOGIN_WAIT_S and gh.LOGIN_WAIT_S < gh.RUN_BUDGET_S < runtime
    from app.services.agent import chat_turn  # noqa: F401  (registers chat.turn)
    from app.services.queue import _HANDLERS

    assert runtime < _HANDLERS["chat.turn"].timeout_s  # the skill ends before the chat turn's own limit
    lock = json.loads((ROOT / "app" / "skills" / "builtin.lock.json").read_text(encoding="utf-8"))
    entry = lock["skills"]["github-repo-upload"] if "skills" in lock else lock["github-repo-upload"]
    assert entry == {"version": manifest["version"], "sha256": report.checksum}
