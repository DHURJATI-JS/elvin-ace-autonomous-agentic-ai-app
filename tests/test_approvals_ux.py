"""Approval and notification endpoints behave for every device: "mark all read" works with an empty body, a decided
approval is never "approved" a second time (another device gets 409), and the typed CONFIRM is checked server-side."""

from __future__ import annotations

import asyncio

import pytest

from tests.conftest import ADMIN_PASS, api_headers, run_db
from tests.test_ui_paging import _no_pending_approvals, chromium, open_page  # noqa: F401  (chromium is a fixture)


def _approval(**kw):
    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval

    async def make():
        async with get_sessionmaker()() as db:
            appr = Approval(kind="test.noop", title="Test approval", summary="x", payload={}, risk="medium",
                            requires_password=kw.get("requires_password", False),
                            double_confirm=kw.get("double_confirm", False), status="pending")
            db.add(appr)
            await db.commit()
            return appr.id

    return asyncio.run(make())


def test_mark_all_read_accepts_an_empty_body_and_a_list_of_ids(auth_client):
    h = api_headers(auth_client)
    assert auth_client.post("/api/notifications/read", json={}, headers=h).status_code == 200
    by_ids = auth_client.post("/api/notifications/read", json={"ids": [1, 2]}, headers=api_headers(auth_client))
    assert by_ids.status_code == 200
    page = auth_client.get("/api/notifications?limit=5", headers={"accept": "application/json"}).json()
    assert page["unread"] == 0


def test_a_decided_approval_cannot_be_decided_again(auth_client):
    appr_id = _approval()
    first = auth_client.post(f"/api/approvals/{appr_id}", json={"approve": True}, headers=api_headers(auth_client))
    assert first.status_code == 200 and first.json()["status"] in ("approved", "executed")
    second = auth_client.post(f"/api/approvals/{appr_id}", json={"approve": True}, headers=api_headers(auth_client))
    assert second.status_code == 409 and "already" in second.json()["detail"]


def test_typed_confirm_and_password_are_checked_by_the_server(auth_client):
    appr_id = _approval(requires_password=True, double_confirm=True)

    def decide(password: str, typed: str):
        return auth_client.post(f"/api/approvals/{appr_id}", headers=api_headers(auth_client),
                                json={"approve": True, "password": password, "confirm_text": typed})

    assert decide("nope", "CONFIRM").status_code == 403
    assert decide(ADMIN_PASS, "").status_code == 400  # the browser no longer fills in CONFIRM by itself
    assert decide(ADMIN_PASS, "confirm").status_code == 200


def test_wrong_passwords_lock_password_protected_actions_and_are_audited(auth_client):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.productivity import AuditLog, Notification

    appr_id = _approval(requires_password=True)

    def decide(password: str):
        return auth_client.post(f"/api/approvals/{appr_id}", headers=api_headers(auth_client),
                                json={"approve": True, "password": password})

    assert [decide(f"wrong-{i}").status_code for i in range(5)] == [403] * 5
    locked = decide(ADMIN_PASS)  # even the right password is refused while locked
    assert locked.status_code == 429 and "locked" in locked.json()["detail"]

    async def evidence():
        async with get_sessionmaker()() as db:
            actions = [a.action for a in (await db.execute(select(AuditLog))).scalars()]
            titles = [n.title for n in (await db.execute(select(Notification))).scalars()]
            return actions, titles

    actions, titles = asyncio.run(evidence())
    assert actions.count("auth.step_up_failed") >= 5 and "auth.step_up_locked" in actions
    assert "Password checks locked" in titles


def test_the_right_password_clears_the_wrong_password_count(auth_client):
    appr_id = _approval(requires_password=True)
    other = _approval(requires_password=True)
    for i in range(4):
        assert auth_client.post(f"/api/approvals/{appr_id}", headers=api_headers(auth_client),
                                json={"approve": True, "password": f"x{i}"}).status_code == 403
    assert auth_client.post(f"/api/approvals/{appr_id}", headers=api_headers(auth_client),
                            json={"approve": True, "password": ADMIN_PASS}).status_code == 200
    for i in range(4):  # a fresh budget after the success
        assert auth_client.post(f"/api/approvals/{other}", headers=api_headers(auth_client),
                                json={"approve": True, "password": f"y{i}"}).status_code == 403


# ------------------------------------------------------------------------------- the dialog and the bell, in a browser
DIALOG = "#dialog-root .dialog"
WAITING = "#notif-waiting-list [data-waiting]"


def _only_waiting(client, count: int) -> list[int]:
    """``count`` requests that wait for a decision, and no others."""
    from app.models.approvals import Approval

    async def make(db):
        rows = [Approval(kind="test.noop", title=f"Test request {i}", summary="What it does.", payload={},
                         risk="medium", status="pending") for i in range(count)]
        db.add_all(rows)
        await db.commit()
        return [r.id for r in rows]

    run_db(client, _no_pending_approvals)
    return run_db(client, make)


def _statuses(client, ids: list[int]) -> list[str]:
    from sqlalchemy import select

    from app.models.approvals import Approval

    async def read(db):
        found = {a.id: a.status for a in (await db.execute(select(Approval).where(Approval.id.in_(ids)))).scalars()}
        return [found[i] for i in ids]

    return run_db(client, read)


def _connected(page) -> None:
    """What the page does when its live connection stands: it opens everything that waits for a decision."""
    page.evaluate("""async () => {
      const { emitLocal } = await import('/static/js/core/realtime.js');
      emitLocal('connection', { connected: true });
    }""")


def test_a_request_can_wait_and_is_opened_again_from_the_bell(chromium, auth_client):  # noqa: F811
    """Later (or Esc) decides nothing; the request does not cover the next page; the bell counts, lists and opens it."""
    auth_client.post("/api/notifications/read", json={}, headers=api_headers(auth_client))
    ids = _only_waiting(auth_client, 2)
    page, errors = open_page(chromium, auth_client, "/reminders", approvals=True)
    page.wait_for_function("document.querySelector('#notif-count').textContent === '2'")
    _connected(page)
    page.locator(DIALOG).get_by_role("button", name="Later").click()
    page.wait_for_function("document.querySelectorAll('#toasts > *').length === 1")
    page.wait_for_selector(DIALOG)  # the second one, after the first
    page.mouse.click(5, 5)  # a click beside it does not close it
    assert page.locator(DIALOG).count() == 1
    page.keyboard.press("Escape")
    page.wait_for_function("!document.querySelector('#dialog-root .dialog')")
    assert _statuses(auth_client, ids) == ["pending", "pending"]

    page.reload()
    page.wait_for_function("document.querySelector('#notif-count').textContent === '2'")
    _connected(page)
    page.wait_for_timeout(600)
    assert page.locator(DIALOG).count() == 0  # put off: it does not open by itself again
    assert "2 requests wait" in page.get_attribute("#notif-button", "title")

    page.click("#notif-button")
    page.wait_for_selector(WAITING)
    assert page.locator(WAITING).count() == 2
    page.locator(f"#notif-waiting-list [data-waiting='{ids[1]}']").click()
    page.locator(DIALOG).get_by_role("button", name="Decline").click()
    page.wait_for_function("document.querySelector('#notif-count').textContent === '1'")
    assert _statuses(auth_client, ids) == ["pending", "declined"] and not errors


def test_the_bell_is_not_covered_by_the_away_summary(chromium, auth_client):  # noqa: F811
    _only_waiting(auth_client, 1)
    page, errors = open_page(chromium, auth_client, "/reminders", approvals=True)
    page.evaluate("""async () => {
      const { showSummary } = await import('/static/js/away.js');
      showSummary({ away_s: 900, approvals: { pending: 1, items: [{ title: 'Test', risk: 'low' }] } });
    }""")
    page.wait_for_selector("#away-tray")
    page.click("#notif-button")
    page.wait_for_selector(WAITING)
    assert page.locator("#away-tray").count() == 0 and not errors
    run_db(auth_client, _no_pending_approvals)


@pytest.mark.parametrize("size", [(1280, 800), (375, 667), (740, 360)])
def test_the_bell_stays_on_the_screen_with_many_requests(chromium, auth_client, size):  # noqa: F811
    ids = _only_waiting(auth_client, 13)
    page, errors = open_page(chromium, auth_client, "/reminders", size, approvals=True)
    page.click("#notif-button")
    page.wait_for_selector(WAITING)
    page.wait_for_timeout(300)  # the opening animation
    box = page.locator("#notif-panel").bounding_box()
    assert box["x"] >= 0 and box["y"] >= 0
    assert box["x"] + box["width"] <= size[0] and box["y"] + box["height"] <= size[1]
    assert page.locator("#notif-list").bounding_box()["height"] >= 60  # room for the notifications below
    from tests.test_ui_paging import scroll_to_the_end

    keys = scroll_to_the_end(page, "#notif-waiting-list", WAITING, 13)
    assert sorted(map(int, keys)) == ids and not errors
    run_db(auth_client, _no_pending_approvals)


def test_the_dialog_offers_later_first(chromium, auth_client):  # noqa: F811
    """Enter on a dialog that just opened decides nothing: Later has the focus. Every button says what it does."""
    ids = _only_waiting(auth_client, 1)
    page, errors = open_page(chromium, auth_client, "/reminders", (320, 640), approvals=True)
    _connected(page)
    page.wait_for_selector(DIALOG)
    page.wait_for_function("document.activeElement.textContent === 'Later'")
    buttons = page.locator(f"{DIALOG} .dialog-foot button")
    assert buttons.all_inner_texts() == ["Later", "Decline", "Approve"]
    # the focused button shows its title as the app's own tooltip (core/tooltips.js keeps it in data-tip-title)
    assert all(b.get_attribute("title") or b.get_attribute("data-tip-title") for b in buttons.all())
    tops = {round(b.bounding_box()["y"]) for b in buttons.all()}
    assert len(tops) == 1  # one row, also on a small phone
    page.keyboard.press("Enter")
    page.wait_for_function("!document.querySelector('#dialog-root .dialog')")
    assert _statuses(auth_client, ids) == ["pending"] and not errors
    run_db(auth_client, _no_pending_approvals)
