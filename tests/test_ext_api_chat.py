"""The chat of an API key inside the app: an ordinary row of the chat list with its key and policy, not deletable
until the key is revoked, live in the app when the external app writes, and answered by the admin in the app."""

from __future__ import annotations

import pytest

from tests.conftest import api_headers, drain_jobs
from tests.ext_api_support import (  # noqa: F401 - fixtures
    BASE,
    PNG,
    clam,
    fresh_limits,
    make_key,
    rows,
    set_policy,
)

pytestmark = pytest.mark.usefixtures("fresh_limits")


def listed(client, **params) -> dict[int, dict]:
    return {c["id"]: c for c in client.get("/api/chats", params={"limit": 100, **params}).json()["items"]}


def test_creating_a_key_creates_its_chat_in_the_normal_list(auth_client):
    h = api_headers(auth_client)
    made = auth_client.post("/api/settings/api-keys", json={"name": "Garden app"}, headers=h).json()["item"]
    chats = [c for c in listed(auth_client).values() if (c.get("api") or {}).get("key_id") == made["id"]]
    assert len(chats) == 1
    chat = chats[0]
    assert chat["title"] == "Garden app" and chat["api"]["name"] == "Garden app" and chat["api"]["deletable"] is False
    assert chat["api"]["policy"] == "no global memory, chat only, no tools"
    assert chat["id"] in listed(auth_client, q="garden")  # search, pin and open like any chat
    pinned = auth_client.patch(f"/api/chats/{chat['id']}", json={"pinned": True}, headers=api_headers(auth_client))
    assert pinned.status_code == 200 and listed(auth_client)[chat["id"]]["pinned"] is True
    auth_client.patch(f"/api/chats/{chat['id']}", json={"pinned": False}, headers=api_headers(auth_client))
    assert auth_client.get(f"/chat/{chat['id']}", headers={"accept": "text/html"}).status_code == 200
    assert auth_client.get(f"/api/chats/{chat['id']}").json()["api"]["name"] == "Garden app"


def test_the_chat_cannot_be_deleted_until_the_key_is_revoked(auth_client):
    from app.models.api_models import ApiChat, ApiTurn

    auth, key_id, chat_id = make_key()
    second = auth_client.post(f"{BASE}/chats", json={"title": "Orders"}, headers=auth).json()["id"]
    auth_client.post(f"{BASE}/messages", json={"text": "hi"}, headers=auth)
    for chat in (chat_id, second):
        refused = auth_client.delete(f"/api/chats/{chat}", headers=api_headers(auth_client))
        assert refused.status_code == 409 and "Phone app" in refused.json()["detail"]
        assert "Revoke the key" in refused.json()["detail"]
    revoked = auth_client.post(f"/api/settings/api-keys/{key_id}/revoke", json={}, headers=api_headers(auth_client))
    assert revoked.status_code == 200 and listed(auth_client)[chat_id]["api"]["deletable"] is True
    for chat in (chat_id, second):
        assert auth_client.delete(f"/api/chats/{chat}", headers=api_headers(auth_client)).status_code == 200
    assert not rows(ApiTurn, ApiTurn.chat_id == chat_id)
    assert not [c for c in (chat_id, second) if c in listed(auth_client)]
    drain_jobs()
    assert ApiChat.__tablename__ == "api_chats"


def test_deleting_a_project_keeps_the_chat_of_an_active_key(auth_client):
    _, _, chat_id = make_key()
    h = api_headers(auth_client)
    project = auth_client.post("/api/projects", json={"name": "Shop launch"}, headers=h).json()["id"]
    moved = auth_client.patch(f"/api/chats/{chat_id}", json={"move_to_project": True, "project_id": project},
                              headers=api_headers(auth_client))
    assert moved.status_code == 200
    gone = auth_client.post(f"/api/projects/{project}/delete", json={}, headers=api_headers(auth_client))
    assert gone.status_code == 200 and gone.json()["chats_deleted"] == 0
    assert listed(auth_client)[chat_id]["project_id"] is None


def test_admin_and_client_write_in_the_same_chat(auth_client, clam, fake_llm):  # noqa: F811
    auth, _, chat_id = make_key()
    fake_llm.reply = "Hello!"
    sent = auth_client.post(f"{BASE}/messages", json={"text": "Is anyone there?"}, headers=auth).json()
    drain_jobs()
    up = auth_client.post("/api/files", files=[("files", ("menu.md", b"soup", "text/markdown"))],
                          headers=api_headers(auth_client))
    attachments = [f["id"] for f in up.json()["files"]] if up.status_code == 200 else []
    answered = auth_client.post(f"/api/chats/{chat_id}/messages", headers=api_headers(auth_client),
                                json={"content": "The owner here: yes.", "attachments": attachments})
    assert answered.status_code == 200, answered.text
    drain_jobs()
    got = auth_client.get(f"{BASE}/chats/{chat_id}/messages?since_id={sent['message_id']}", headers=auth).json()
    assert [(m["author"], m["text"]) for m in got["messages"]] == [
        ("assistant", "Hello!"), ("admin", "The owner here: yes."), ("assistant", "Hello!")]
    if attachments:  # what the owner attached can be downloaded by the app
        shared = got["messages"][1]["files"][0]
        assert shared["name"] == "menu.md" and auth_client.get(shared["url"], headers=auth).content == b"soup"
    seen = auth_client.get(f"/api/chats/{chat_id}/messages").json()["items"]  # and the app shows both sides
    assert [m["meta"].get("via") for m in seen if m["role"] == "user"] == ["api", None]


def test_messages_of_the_app_arrive_live(auth_client, fake_llm, monkeypatch):
    from app.services import api_exchange

    events = []

    async def sync(user_id, entity, action, entity_id=None, data=None):
        events.append((user_id, entity, action, entity_id))

    monkeypatch.setattr(api_exchange, "sync", sync)
    auth, _, chat_id = make_key()
    sent = auth_client.post(f"{BASE}/messages", json={"text": "ping"}, headers=auth).json()
    assert (1, "message", "create", sent["message_id"]) in events and (1, "chat", "update", chat_id) in events


def test_payload_types_and_pages_hold_for_the_admin_too(auth_client, clam, fake_llm):  # noqa: F811
    import base64

    _, key_id, chat_id = make_key(receive_types=["text", "documents"])
    picture = "data:image/png;base64," + base64.b64encode(PNG).decode()
    body = {"content": "look", "images": [picture]}
    refused = auth_client.post(f"/api/chats/{chat_id}/messages", json=body, headers=api_headers(auth_client))
    assert refused.status_code == 403 and "may not receive images" in refused.json()["detail"]
    page = auth_client.post(f"/api/chats/{chat_id}/messages", headers=api_headers(auth_client),
                            json={"content": "this page?", "page": {"tab": "abcdef12"}})
    assert page.status_code == 403 and "pages of your browser" in page.json()["detail"]
    set_policy(key_id, receive_types=["text", "images"])
    ok = auth_client.post(f"/api/chats/{chat_id}/messages", json=body, headers=api_headers(auth_client))
    assert ok.status_code == 200, ok.text


def test_chat_details_in_the_app_for_any_chat(auth_client, fake_llm):
    h = api_headers(auth_client)
    chat = auth_client.post("/api/chats", json={"title": "Trip"}, headers=h).json()["id"]
    auth_client.post(f"/api/chats/{chat}/messages", json={"content": "Plan a trip to Oslo"},
                     headers=api_headers(auth_client))
    fake_llm.json_reply = {"topic": "Oslo trip", "summary": "Asked for a plan.", "open_points": []}
    got = auth_client.get(f"/api/chats/{chat}/details?context=1").json()
    assert got["topic"] == "Oslo trip" and got["requests"][0]["text"] == "Plan a trip to Oslo"
    assert auth_client.get("/api/chats/99999999/details").status_code == 404
