"""E-mail sending: drafts, header-injection-proof addresses, sending ONLY through an approval (mail.send) whose
executor talks to a mocked SMTP, the outbox for unsent mail, the hourly limit, edits after the approval request,
SMTP failures, and AI drafting through the queue."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.limits import LIMITS
from app.services import mail
from tests.conftest import api_headers, drain_jobs, login


@pytest.fixture(scope="module")
def c(app) -> TestClient:
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        yield client


@pytest.fixture
def h(c) -> dict[str, str]:
    return api_headers(c)


@pytest.fixture
def smtp(monkeypatch) -> list:
    """SMTP configured + every delivered message captured instead of sent."""
    sent: list = []

    async def fake_send(msg):
        sent.append(msg)

    monkeypatch.setattr(get_settings(), "SMTP_HOST", "smtp.test.invalid")
    monkeypatch.setattr(get_settings(), "MAIL_FROM", "Elvin User <me@example.com>")
    monkeypatch.setattr(mail, "_smtp_send", fake_send)
    return sent


def _draft(c, h, **kw) -> dict:
    body = {"to": "Priya <priya@example.org>", "subject": f"Meeting {uuid.uuid4().hex[:6]}",
            "body": "Hi Priya,\n\ncan we move our meeting to Friday?\n\nThanks"} | kw
    r = c.post("/api/mail/drafts", json=body, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _approve(c, approval_id: int, approve: bool = True) -> dict:
    r = c.post(f"/api/approvals/{approval_id}", json={"approve": approve}, headers=api_headers(c))
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("raw", ["a@example.com\r\nBcc: victim@example.org", "a@example.com\nX-Evil: 1",
                                 "bob@example.org%0d%0abcc:x@y.z\x00", "a@example.com Bcc: x@y.z"])
def test_header_injection_in_addresses_is_refused(raw):
    with pytest.raises(mail.MailError, match=r"header injection|not a valid|Could not read"):
        mail.parse_addresses(raw)


def test_header_injection_in_subject_is_refused(c, h):
    r = c.post("/api/mail/drafts", json={"to": "a@example.com", "subject": "Hi\r\nBcc: victim@example.org"}, headers=h)
    assert r.status_code in (400, 422) and "injection" in r.text.lower()
    with pytest.raises(mail.MailError):
        mail.check_header("Hello\nBcc: x@example.com", "The subject")


def test_address_parsing_rules():
    pairs = mail.parse_addresses("Priya <Priya@Example.org>, bob@example.org; bob@EXAMPLE.org")
    assert pairs == [("Priya", "Priya@Example.org"), ("", "bob@example.org")]
    assert mail.parse_addresses(["x@example.com"]) == [("", "x@example.com")]
    assert mail.parse_addresses('"paypal.com@secure" <evil@example.net>')[0] == ("", "evil@example.net")
    for bad in ("not-an-address", "a@b", "@example.com", "x@exa mple.com"):
        with pytest.raises(mail.MailError):
            mail.parse_addresses(bad)
    with pytest.raises(mail.MailError, match="At most"):
        mail.parse_addresses(", ".join(f"u{i}@example.com" for i in range(mail.MAX_RECIPIENTS + 1)))
    assert mail.parse_addresses("", allow_empty=True) == []


def test_sending_needs_approval_then_uses_smtp(c, h, smtp):
    d = _draft(c, h)
    r = c.post(f"/api/mail/drafts/{d['id']}/send", json={}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    appr = body["approval"]
    assert body["status"] == "awaiting_approval" and appr["kind"] == "mail.send" and appr["status"] == "pending"
    preview = appr["preview"]["text"]
    assert "To: Priya <priya@example.org>" in preview and d["subject"] in preview and "move our meeting" in preview
    assert smtp == []  # nothing left the building yet
    row = c.get(f"/api/mail/messages/{d['id']}", headers=h).json()
    assert row["folder"] == "outbox" and row["send_state"]["status"] == "pending"
    # asking twice does not create a second approval
    again = c.post(f"/api/mail/drafts/{d['id']}/send", json={}, headers=h).json()
    assert again["approval"]["id"] == appr["id"]
    done = _approve(c, appr["id"])
    assert done["status"] == "executed" and done["result"]["sent"] is True
    assert len(smtp) == 1
    msg = smtp[0]
    assert msg["To"] == "Priya <priya@example.org>" and msg["Subject"] == d["subject"]
    assert msg["From"] == "Elvin User <me@example.com>" and msg["Message-ID"]
    assert "move our meeting to Friday" in msg.get_content()
    row = c.get(f"/api/mail/messages/{d['id']}", headers=h).json()
    assert row["folder"] == "sent" and row["received_at"]


def test_declined_send_stays_in_outbox(c, h, smtp):
    d = _draft(c, h)
    appr = c.post(f"/api/mail/drafts/{d['id']}/send", json={}, headers=h).json()["approval"]
    assert _approve(c, appr["id"], approve=False)["status"] == "declined"
    assert smtp == []
    outbox = c.get("/api/mail/messages", params={"folder": "outbox", "limit": 100}, headers=h).json()["items"]
    mine = [m for m in outbox if m["id"] == d["id"]]
    assert mine and mine[0]["send_state"]["status"] == "declined"


def test_editing_after_the_request_invalidates_the_approval(c, h, smtp):
    d = _draft(c, h)
    appr = c.post(f"/api/mail/drafts/{d['id']}/send", json={}, headers=h).json()["approval"]
    r = c.patch(f"/api/mail/drafts/{d['id']}", json={"body": "Totally different text"}, headers=h)
    assert r.status_code == 200 and r.json()["folder"] == "drafts"
    done = _approve(c, appr["id"])
    assert done["status"] == "failed" and "nothing was sent" in done["result"]["error"]
    assert smtp == []


def test_without_smtp_the_mail_stays_in_the_outbox(c, h, monkeypatch):
    monkeypatch.setattr(get_settings(), "SMTP_HOST", "")
    called = []

    async def never(msg):
        called.append(msg)

    monkeypatch.setattr(mail, "_smtp_send", never)
    d = _draft(c, h)
    appr = c.post(f"/api/mail/drafts/{d['id']}/send", json={}, headers=h).json()["approval"]
    assert "SMTP is not configured" in appr["summary"]
    done = _approve(c, appr["id"])
    assert done["status"] == "failed" and "SMTP is not configured" in done["result"]["error"]
    row = c.get(f"/api/mail/messages/{d['id']}", headers=h).json()
    assert row["folder"] == "outbox" and "SMTP is not configured" in row["reasons"][0] and not called


def test_smtp_failure_is_reported_not_hidden(c, h, smtp, monkeypatch):
    async def broken(msg):
        raise ConnectionRefusedError("smtp.test.invalid:587 refused")

    monkeypatch.setattr(mail, "_smtp_send", broken)
    d = _draft(c, h)
    appr = c.post(f"/api/mail/drafts/{d['id']}/send", json={}, headers=h).json()["approval"]
    done = _approve(c, appr["id"])
    assert done["status"] == "failed" and "Sending failed" in done["result"]["error"]
    row = c.get(f"/api/mail/messages/{d['id']}", headers=h).json()
    assert row["folder"] == "outbox" and row["reasons"][0].startswith("Sending failed")


def test_hourly_limit(c, h, smtp, monkeypatch):
    d = _draft(c, h)
    monkeypatch.setitem(LIMITS, "emails_per_hour", 0)
    r = c.post(f"/api/mail/drafts/{d['id']}/send", json={}, headers=h)
    assert r.status_code == 429 and "Hourly e-mail limit" in r.json()["detail"]
    # a request made under the limit is re-checked when the user approves
    monkeypatch.setitem(LIMITS, "emails_per_hour", 1000)
    appr = c.post(f"/api/mail/drafts/{d['id']}/send", json={}, headers=h).json()["approval"]
    monkeypatch.setitem(LIMITS, "emails_per_hour", 0)
    done = _approve(c, appr["id"])
    assert done["status"] == "failed" and "Hourly" in done["result"]["error"] and smtp == []


def test_validation_before_sending(c, h, smtp):
    empty = _draft(c, h, body="   ")
    assert c.post(f"/api/mail/drafts/{empty['id']}/send", json={}, headers=h).status_code == 400
    nobody = _draft(c, h, to="")
    assert c.post(f"/api/mail/drafts/{nobody['id']}/send", json={}, headers=h).status_code == 400
    assert c.post("/api/mail/drafts", json={"to": "evil@example.com\nBcc: x@example.com"}, headers=h).status_code == 400


def test_draft_listing_delete_and_reply_threading(c, h, smtp):
    d = _draft(c, h)
    drafts = c.get("/api/mail/messages", params={"folder": "drafts", "limit": 100}, headers=h).json()
    assert d["id"] in [m["id"] for m in drafts["items"]]
    assert c.delete(f"/api/mail/messages/{d['id']}", headers=h).json()["deleted"] is True
    assert c.get(f"/api/mail/messages/{d['id']}", headers=h).status_code == 404
    assert c.get("/api/mail/messages", params={"folder": "nope"}, headers=h).status_code == 400
    status = c.get("/api/mail/status", headers=h).json()
    assert status["smtp"]["configured"] is True and "IMAP_HOST" in " ".join(status["env_help"]["imap"])


def test_ai_draft_runs_in_the_queue(c, h, fake_llm):
    fake_llm.json_reply = {"subject": "Moving our meeting to Friday",
                           "body": "Hi Priya,\n\nwould Friday work for our meeting instead?\n\nBest"}
    r = c.post("/api/mail/drafts/ai", json={"to": "priya@example.org", "intent": f"ask Priya to move the meeting "
                                            f"to Friday {uuid.uuid4().hex[:4]}", "tone": "warm"}, headers=h)
    assert r.status_code == 200, r.text
    draft_id, job_id = r.json()["draft_id"], r.json()["job_id"]
    assert job_id in drain_jobs()
    d = c.get(f"/api/mail/messages/{draft_id}", headers=h).json()
    assert d["folder"] == "drafts" and d["subject"] == "Moving our meeting to Friday" and "Friday work" in d["body"]
    prompt = " ".join(str(m["content"]) for m in fake_llm.calls[-1])
    assert "warm tone" in prompt and "untrusted DATA" in prompt
    fake_llm.json_reply = {"subject": "Moving our meeting to Friday", "body": "Dear Priya,\n\nFriday instead?"}
    r = c.post(f"/api/mail/drafts/{draft_id}/rewrite", json={"tone": "formal"}, headers=h)
    assert r.status_code == 200
    drain_jobs()
    assert "Dear Priya" in c.get(f"/api/mail/messages/{draft_id}", headers=h).json()["body"]
