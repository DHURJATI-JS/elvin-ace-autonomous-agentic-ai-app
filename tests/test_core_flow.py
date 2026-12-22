"""Core flows: env login, legal gate, chats, double-submit + spam guards, queue back-pressure, chat turn via the
queue (fake LLM), memory scope invalidation, approvals with password, crypto, SSRF rules."""

from __future__ import annotations

import asyncio

import pytest

from tests.conftest import ADMIN_PASS, api_headers, drain_jobs, get_csrf, login


def test_login_wrong_password_and_no_signup(client):
    token = get_csrf(client)
    r = client.post("/auth/login", data={"username": "admin", "password": "nope", "csrf_token": token})
    assert r.status_code == 400
    assert client.get("/auth/register").status_code == 404


def _reset_legal() -> None:
    from sqlalchemy import update

    from app.db.session import get_sessionmaker
    from app.models.user import User

    async def run():
        async with get_sessionmaker()() as db:
            await db.execute(update(User).values(legal_accepted=None))
            await db.commit()

    asyncio.run(run())


def test_legal_gate_then_chat_page(client):
    _reset_legal()  # other tests may already have accepted the notice (shared test database)
    token = get_csrf(client)
    r = client.post("/auth/login", data={"username": "admin", "password": ADMIN_PASS, "csrf_token": token},
                    follow_redirects=False)
    assert r.status_code == 303
    r = client.get("/chat", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/legal"
    login(client)
    r = client.get("/chat", headers={"accept": "text/html"})
    assert r.status_code == 200 and 'data-ai-send' in r.text
    # strict CSP with nonce on every script
    csp = r.headers["content-security-policy"]
    assert "nonce-" in csp and "strict-dynamic" in csp


def test_chat_crud_double_submit_and_sync(auth_client):
    h = api_headers(auth_client, "same-key")
    r1 = auth_client.post("/api/chats", json={"title": "A"}, headers=h)
    assert r1.status_code == 200
    r2 = auth_client.post("/api/chats", json={"title": "A"}, headers=h)
    assert r2.status_code == 409  # double-submit guard
    cid = r1.json()["id"]
    h = api_headers(auth_client)
    assert auth_client.patch(f"/api/chats/{cid}", json={"pinned": True}, headers=h).json()["pinned"] is True
    page = auth_client.get("/api/chats?limit=5", headers=h).json()
    assert page["items"][0]["id"] == cid and "next_offset" in page
    assert auth_client.delete(f"/api/chats/{cid}", headers=h).status_code == 200


def test_chat_turn_runs_through_queue(auth_client, fake_llm):
    fake_llm.reply = "Sure - I can plan and do multi-step work."
    h = api_headers(auth_client)
    cid = auth_client.post("/api/chats", json={}, headers=h).json()["id"]
    r = auth_client.post(f"/api/chats/{cid}/messages", json={"content": "hello there, I'm feeling very tense today",
                                                             "effort": "low"}, headers=api_headers(auth_client, "m1"))
    assert r.status_code == 200, r.text
    ran = drain_jobs()
    assert ran
    msgs = auth_client.get(f"/api/chats/{cid}/messages", headers=h).json()["items"]
    assistant = next(m for m in msgs if m["role"] == "assistant")
    assert assistant["status"] == "done"
    assert "multi-step" in assistant["content"]
    assert assistant["meta"]["provider"] == "gateway"


def test_duplicate_message_is_refused(auth_client, fake_llm):
    h = api_headers(auth_client)
    cid = auth_client.post("/api/chats", json={}, headers=h).json()["id"]
    body = {"content": "exactly the same text", "effort": "low"}
    url = f"/api/chats/{cid}/messages"
    assert auth_client.post(url, json=body, headers=api_headers(auth_client)).status_code == 200
    assert auth_client.post(url, json=body, headers=api_headers(auth_client)).status_code == 409
    drain_jobs()


def test_queue_full_refuses_and_reports(auth_client, fake_llm, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "QUEUE_SEND_LIMIT", 1)
    h = api_headers(auth_client)
    cid = auth_client.post("/api/chats", json={}, headers=h).json()["id"]
    assert auth_client.post(f"/api/chats/{cid}/messages", json={"content": "one"},
                            headers=api_headers(auth_client)).status_code == 200
    r = auth_client.post(f"/api/chats/{cid}/messages", json={"content": "two"}, headers=api_headers(auth_client))
    assert r.status_code == 429
    assert auth_client.get("/api/queue", headers=h).json()["accepting"] is False
    drain_jobs()
    assert auth_client.get("/api/queue", headers=h).json()["accepting"] is True


def test_scope_memory_invalidated_when_mood_improves():
    from app.db.session import get_sessionmaker
    from app.services import memory

    async def run():
        await memory.process_user_message("I'm so stressed about the deadline", chat_id=1, message_id=1)
        async with get_sessionmaker()() as db:
            mood = await memory.current_mood(db)
        assert mood and mood["polarity"] == "negative"
        await memory.process_user_message("Update: I'm feeling much better now", chat_id=2, message_id=2)
        async with get_sessionmaker()() as db:
            mood2 = await memory.current_mood(db)
            assert mood2 and mood2["polarity"] == "positive"
            scope = await memory.active_scope(db)
            assert all((m.meta or {}).get("polarity") != "negative" for m in scope if m.kind == "emotion")

    asyncio.run(run())


def test_third_person_and_negation_not_stored():
    from app.services.memory import extract_signals

    assert not [s for s in extract_signals("My friend is sick with the flu") if s["kind"] == "health"]
    sig = [s for s in extract_signals("I'm not stressed at all") if s["kind"] == "emotion"]
    assert sig and sig[0]["polarity"] == "positive"


def test_approval_requires_password(auth_client):
    from app.services.approvals import approval_executor, create_approval

    done = {}

    @approval_executor("test.purge")
    async def _purge(db, appr):
        done["ran"] = True
        return {"ok": True}

    appr = asyncio.run(create_approval("test.purge", "Purge", "test", requires_password=True))
    h = api_headers(auth_client)
    bad = auth_client.post(f"/api/approvals/{appr.id}", json={"approve": True, "password": "wrong"}, headers=h)
    assert bad.status_code == 403 and "ran" not in done
    ok = auth_client.post(f"/api/approvals/{appr.id}", json={"approve": True, "password": ADMIN_PASS}, headers=h)
    assert ok.status_code == 200 and ok.json()["status"] == "executed" and done["ran"]


def test_crypto_roundtrip_and_tamper():
    from app.core.crypto import CryptoError, decrypt_text, encrypt_text

    ct = encrypt_text("secret note", "notes.body")
    assert ct.startswith("enc1:") and "secret" not in ct
    assert decrypt_text(ct, "notes.body") == "secret note"
    with pytest.raises(CryptoError):
        decrypt_text(ct, "emails.body")  # AAD bound to the column


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost:8080/", "http://169.254.169.254/latest",
                                 "http://10.0.0.5/", "file:///etc/passwd", "http://2130706433/", "http://0x7f.1/",
                                 "http://user:pw@example.com/", "http://example.com:6379/"])
def test_ssrf_rules(url):
    from app.services.safe_http import UnsafeURL, validate_public_url

    with pytest.raises(UnsafeURL):
        asyncio.run(validate_public_url(url))
