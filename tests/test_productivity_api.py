"""Notes, to-dos, reminders and contacts over HTTP: pages, CRUD, validation, limits, AJAX pagination, semantic
search, auth + CSRF, and live sync events to every device."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.limits import LIMITS
from tests.conftest import api_headers, login


@pytest.fixture(scope="module")
def c(app) -> TestClient:
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        yield client


@pytest.fixture
def h(c) -> dict[str, str]:
    return api_headers(c)


@pytest.fixture
def events(monkeypatch) -> list[tuple[str, Any]]:
    """Every Socket.IO emit (sync / notify / approval ...) as (event, data)."""
    from app.services import realtime

    seen: list[tuple[str, Any]] = []

    async def fake_emit(event, data=None, **kwargs):
        seen.append((event, data))

    monkeypatch.setattr(realtime.sio, "emit", fake_emit)
    return seen


def _syncs(events, entity: str) -> list[tuple[str, Any]]:
    return [(d["action"], d["id"]) for e, d in events if e == "sync" and d.get("entity") == entity]


def test_pages_render_with_nav_disclaimer_and_scripts(c):
    for path, script, disclaimer in (("/notes", "notes.js", "Semantic search ranks by meaning"),
                                     ("/todos", "todos.js", "check the preview for important deadlines"),
                                     ("/reminders", "reminders.js", "Keep a separate alarm for anything critical"),
                                     ("/contacts", "contacts.js", "always asks for your approval")):
        r = c.get(path, headers={"accept": "text/html"})
        assert r.status_code == 200, path
        assert f"js/pages/{script}" in r.text and 'nonce="' in r.text
        assert disclaimer in r.text, path
        for label in ("Notes", "To-dos", "Reminders", "Contacts", "Mail"):
            assert f">{label}<" in r.text  # nav group "Life"
        main = r.text.split('id="main"', 1)[1].split("</main>", 1)[0]
        assert ' style="' not in main and " onclick=" not in main  # strict CSP: no inline styles/handlers


def test_anonymous_requests_are_refused(app):
    with TestClient(app, base_url="http://testserver") as anon:
        assert anon.get("/api/notes", headers={"accept": "application/json"}).status_code == 401
        assert anon.get("/api/reminders", headers={"accept": "application/json"}).status_code == 401
        r = anon.get("/reminders", headers={"accept": "text/html"}, follow_redirects=False)
        assert r.status_code in (302, 303, 307) and "/auth/login" in r.headers["location"]


def test_csrf_is_required(c):
    r = c.post("/api/notes", json={"title": "x", "body": "y"},
               headers={"Origin": "http://testserver", "Accept": "application/json"})
    assert r.status_code == 403


def test_notes_crud_semantic_search_and_sync(c, h, events):
    tag = f"t{uuid.uuid4().hex[:8]}"
    bodies = {"Kyoto trip": "Book the ryokan in Kyoto and the shinkansen tickets from Tokyo",
              "Groceries": "milk, eggs, bread, coffee beans",
              "Tax return": "collect receipts, pension statement and send the tax return to the accountant"}
    ids = {}
    for title, body in bodies.items():
        r = c.post("/api/notes", json={"title": title, "body": body, "tags": [tag, "Mixed Case"]}, headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["tags"] == [tag, "mixed-case"]
        ids[title] = r.json()["id"]
    r = c.get("/api/notes", params={"q": "japan train ryokan tokyo", "limit": 5}, headers=h).json()
    assert r["items"] and r["items"][0]["id"] == ids["Kyoto trip"] and "score" in r["items"][0]
    r = c.get("/api/notes", params={"q": "accountant receipts", "tag": tag}, headers=h).json()
    assert r["items"][0]["id"] == ids["Tax return"]
    nid = ids["Groceries"]
    r = c.patch(f"/api/notes/{nid}", json={"body": "milk, eggs, oat milk", "pinned": True}, headers=h)
    assert r.status_code == 200 and r.json()["pinned"] is True and "oat milk" in r.json()["body"]
    first = c.get("/api/notes", params={"limit": 1}, headers=h).json()["items"][0]
    assert first["pinned"] is True  # pinned notes come first
    assert c.patch(f"/api/notes/{nid}", json={"title": ""}, headers=h).status_code == 400
    assert c.delete(f"/api/notes/{nid}", headers=h).status_code == 200
    assert c.get(f"/api/notes/{nid}", headers=h).status_code == 404
    syncs = _syncs(events, "note")
    assert ("create", ids["Kyoto trip"]) in syncs and ("update", nid) in syncs and ("delete", nid) in syncs


def test_notes_pagination(c, h):
    tag = f"p{uuid.uuid4().hex[:8]}"
    for i in range(5):
        r = c.post("/api/notes", json={"title": f"page {i}", "body": "x", "tags": [tag]}, headers=h)
        assert r.status_code == 200
    p1 = c.get("/api/notes", params={"tag": tag, "limit": 2}, headers=h).json()
    assert len(p1["items"]) == 2 and p1["next_offset"] == 2
    p3 = c.get("/api/notes", params={"tag": tag, "limit": 2, "offset": 4}, headers=h).json()
    assert len(p3["items"]) == 1 and p3["next_offset"] is None
    seen = {i["id"] for i in p1["items"]} | {i["id"] for i in p3["items"]}
    assert len(seen) == 3


def test_limits_are_enforced(c, h, monkeypatch):
    for key, url, body in (("notes_total", "/api/notes", {"title": "over", "body": "limit"}),
                           ("todos_total", "/api/todos", {"title": "over the limit"}),
                           ("reminders_total", "/api/reminders", {"text": "over", "when": "in 1 hour"}),
                           ("contacts_total", "/api/contacts", {"name": "Over Limit"})):
        monkeypatch.setitem(LIMITS, key, 0)
        r = c.post(url, json=body, headers=api_headers(c))
        assert r.status_code == 409 and "Limit reached" in r.json()["detail"], (url, r.text)


def test_todos_natural_due_priorities_filters_and_sync(c, h, events):
    title = f"file taxes {uuid.uuid4().hex[:6]}"
    r = c.post("/api/todos", json={"title": title, "due": "tomorrow 5pm", "priority": "high",
                                   "tz": "Europe/Berlin"}, headers=h)
    assert r.status_code == 200, r.text
    todo = r.json()
    assert todo["priority"] == 1 and todo["due_at"] and not todo["done"] and not todo["overdue"]
    late = c.post("/api/todos", json={"title": f"{title} (late)", "due": "2020-01-01T10:00:00Z"}, headers=h).json()
    assert late["overdue"] is True
    overdue = c.get("/api/todos", params={"due": "overdue", "limit": 100}, headers=h).json()["items"]
    assert late["id"] in [t["id"] for t in overdue] and todo["id"] not in [t["id"] for t in overdue]
    assert c.post("/api/todos", json={"title": "bad", "due": "someday maybe"}, headers=h).status_code == 400
    assert c.post("/api/todos", json={"title": "bad", "priority": 7}, headers=h).status_code == 400
    r = c.patch(f"/api/todos/{todo['id']}", json={"done": True}, headers=h)
    assert r.json()["done"] is True and r.json()["done_at"]
    done_ids = [t["id"] for t in c.get("/api/todos", params={"done": "true", "limit": 100}, headers=h).json()["items"]]
    assert todo["id"] in done_ids
    open_page = c.get("/api/todos", params={"q": title}, headers=h).json()
    assert [t["id"] for t in open_page["items"]] == [late["id"]] and open_page["open"] >= 1
    r = c.patch(f"/api/todos/{late['id']}", json={"clear_due": True}, headers=h)
    assert r.json()["due_at"] is None
    assert c.post("/api/todos/clear-done", json={}, headers=h).json()["deleted"] >= 1
    assert c.delete(f"/api/todos/{late['id']}", headers=h).status_code == 200
    assert ("create", todo["id"]) in _syncs(events, "todo") and ("delete", late["id"]) in _syncs(events, "todo")


def test_reminders_api_flow(c, h, events):
    marker = uuid.uuid4().hex[:8]
    p = c.post("/api/reminders/parse", json={"sentence": f"remind me to call mom {marker} tomorrow at 9am",
                                             "tz": "Europe/Berlin"}, headers=h).json()
    assert p["ok"] and p["text"] == f"call mom {marker}" and p["repeat"] == "none" and "09:00" in p["description"]
    assert c.post("/api/reminders/parse", json={"when": "whenever"}, headers=h).json()["ok"] is False
    r = c.post("/api/reminders", json={"sentence": f"remind me to call mom {marker} tomorrow at 9am",
                                       "tz": "Europe/Berlin"}, headers=h)
    assert r.status_code == 200, r.text
    rem1 = r.json()
    assert rem1["text"] == f"call mom {marker}" and rem1["status"] == "upcoming"
    rem2 = c.post("/api/reminders", json={"text": f"water plants {marker}", "when": "every monday 8:00"},
                  headers=h).json()
    assert rem2["repeat"] == "weekly" and "Monday" in rem2["repeat_label"]
    assert c.post("/api/reminders", json={"text": "x", "when": "last tuesday"}, headers=h).status_code == 400
    assert c.post("/api/reminders", json={"text": "x", "when": "in 1 hour", "repeat": "every:1m"},
                  headers=h).status_code == 400
    listing = c.get("/api/reminders", params={"status": "upcoming", "limit": 100}, headers=h).json()
    assert {rem1["id"], rem2["id"]} <= {i["id"] for i in listing["items"]} and listing["counts"]["upcoming"] >= 2
    r = c.post(f"/api/reminders/{rem1['id']}/snooze", json={"minutes": 30}, headers=h).json()
    assert r["snoozed_until"] and r["status"] in ("snoozed", "upcoming")
    r = c.patch(f"/api/reminders/{rem1['id']}", json={"when": "in 2 hours", "text": f"call dad {marker}"},
                headers=h).json()
    assert r["text"] == f"call dad {marker}" and r["snoozed_until"] is None
    r = c.post(f"/api/reminders/{rem1['id']}/done", json={}, headers=h).json()
    assert r["done"] is True and r["status"] == "done"
    done = c.get("/api/reminders", params={"status": "done", "limit": 100}, headers=h).json()
    done_ids = {i["id"] for i in done["items"]}
    assert rem1["id"] in done_ids
    up = c.get("/api/upcoming", params={"hours": 24 * 8}, headers=h).json()
    assert rem2["id"] in {i["id"] for i in up["reminders"]}
    assert c.delete(f"/api/reminders/{rem2['id']}", headers=h).status_code == 200
    assert c.post("/api/reminders/clear-done", json={}, headers=h).json()["deleted"] >= 1
    syncs = _syncs(events, "reminder")
    assert ("create", rem1["id"]) in syncs and ("delete", rem2["id"]) in syncs


def test_contacts_crud_validation_search_and_pagination(c, h, events):
    marker = uuid.uuid4().hex[:6]
    r = c.post("/api/contacts", json={"name": f"Priya Sharma {marker}", "email": "Priya.Sharma@Example.COM",
                                      "phone": "+49 170 1234567", "handles": {"whatsapp": "+49 170 1234567"},
                                      "tags": ["work"], "favorite": True}, headers=h)
    assert r.status_code == 200, r.text
    priya = r.json()
    assert priya["email"] == "priya.sharma@example.com" and priya["handles"]["whatsapp"]
    assert c.post("/api/contacts", json={"name": "Bad", "email": "not-an-email"}, headers=h).status_code == 400
    assert c.post("/api/contacts", json={"name": "Bad", "handles": {"myspace": "x"}}, headers=h).status_code == 400
    assert c.post("/api/contacts", json={"name": "Bad", "phone": "call me maybe"}, headers=h).status_code == 400
    bob = c.post("/api/contacts", json={"name": f"Bob Builder {marker}", "email": "bob@example.org"}, headers=h).json()
    found = c.get("/api/contacts", params={"q": f"priya sharma {marker}"}, headers=h).json()
    assert found["items"][0]["id"] == priya["id"]
    assert c.get("/api/contacts", params={"q": "1234567"}, headers=h).json()["items"]
    page = c.get("/api/contacts", params={"q": marker, "limit": 1}, headers=h).json()
    assert len(page["items"]) == 1 and page["next_offset"] == 1 and page["total"] == 2
    fav_first = c.get("/api/contacts", params={"q": marker}, headers=h).json()["items"][0]
    assert fav_first["id"] == priya["id"]
    r = c.patch(f"/api/contacts/{bob['id']}", json={"favorite": True, "notes": "builds things"}, headers=h).json()
    assert r["favorite"] is True and r["notes"] == "builds things"
    assert c.delete(f"/api/contacts/{bob['id']}", headers=h).status_code == 200
    assert c.get(f"/api/contacts/{bob['id']}", headers=h).status_code == 404
    assert ("create", priya["id"]) in _syncs(events, "contact") and ("delete", bob["id"]) in _syncs(events, "contact")


def test_timezone_preference(c, h):
    r = c.post("/api/prefs/timezone", json={"tz": "Asia/Kolkata"}, headers=h)
    assert r.status_code == 200 and r.json()["now"].endswith("+05:30")
    assert c.post("/api/prefs/timezone", json={"tz": "Mars/Olympus_Mons"}, headers=h).status_code == 400
    assert c.post("/api/prefs/timezone", json={"tz": "../../etc"}, headers=h).status_code == 400
    c.post("/api/prefs/timezone", json={"tz": "Europe/Berlin"}, headers=h)
