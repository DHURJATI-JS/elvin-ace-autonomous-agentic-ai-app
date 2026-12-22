"""The failure playbook (app/services/playbook.py): failures are stored with a signature that holds no personal data,
the database concludes rules from what worked, the planner and scheduled actions follow them - through the same
approvals as any other step -, a rule that stops working is demoted, and the user can see and switch off every rule."""
# ruff: noqa: F811 - pytest fixtures are imported from the support modules

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select

from tests.conftest import api_headers, drain_jobs, run_db
from tests.test_chat_clarify import add_devices, answer
from tests.test_devices_support import clean_devices  # noqa: F401
from tests.test_planner_flow import assistants, new_chat, plan, send, step
from tests.test_scheduled_tasks import aware, clean_sched, tasks, tick  # noqa: F401
from tests.test_security_gates import approvals, llm, plan_run, rec, rec_step  # noqa: F401
from tests.test_skills_support import register_tool

TEXT = {"type": "object", "properties": {"text": {"type": "string", "maxLength": 500},
                                         "mode": {"enum": ["fast", "careful"]}}, "required": ["text"],
        "additionalProperties": False}
NO_DEVICE = "No device matches “{ref}”. Paired devices: Gaming PC. Browser sessions and tabs are not devices."


@pytest.fixture(autouse=True)
def clean_playbook(client):
    from app.models.memory import Memory
    from app.models.playbook_models import PlaybookRule, ToolFailure
    from app.services import playbook

    async def clean(db):
        for model in (ToolFailure, PlaybookRule, Memory):
            await db.execute(delete(model))
        await db.commit()

    run_db(client, clean)
    playbook._names_cache = (0.0, ())
    yield
    playbook._names_cache = (0.0, ())


def rules(client, *where: Any) -> list[Any]:
    from app.models.playbook_models import PlaybookRule

    async def q(db):
        rows = (await db.execute(select(PlaybookRule).where(*where).order_by(PlaybookRule.id))).scalars().all()
        await db.commit()
        return list(rows)

    return run_db(client, q)


def learned(client) -> list[Any]:
    return [r for r in rules(client) if r.origin != "builtin"]


def failures(client) -> list[Any]:
    from app.models.playbook_models import ToolFailure

    async def q(db):
        rows = (await db.execute(select(ToolFailure).order_by(ToolFailure.id))).scalars().all()
        await db.commit()
        return list(rows)

    return run_db(client, q)


def fail_and_fix(*, tool: str = "t.fail", error: str = "the window was not found", args: dict[str, Any] | None = None,
                 tried: list[tuple[str, str, dict[str, Any]]], worked: bool = True, chat_id: int | None = None,
                 times: int = 1) -> None:
    from app.services import playbook

    args = args or {"text": "open it"}

    async def go() -> None:
        for _ in range(times):
            await playbook.record_failure(tool=tool, error=error, args=args, chat_id=chat_id)
            await playbook.settle(tool=tool, error=error, args=args, chat_id=chat_id, worked=worked, tried=tried)

    asyncio.run(go())


# ------------------------------------------------------------------------------------------------- signatures
@pytest.mark.parametrize("error,signature", [
    ("No device matches “my pc everydat”. Paired devices: Gaming PC. Browser sessions are not devices.",
     "no device matches <value>"),
    ("No device matches 'office pc xyz'", "no device matches <value>"),
    ("Gaming PC is offline - start the Elvin agent on it.", "<name> is offline"),
    ("File not found (it may be in the recycle bin).", "file not found"),
    ("HTTP 403: Forbidden", "http403 forbidden"),
    ("timed out after 600s", "timed out after <n>"),
    ("couldn't open C:\\Users\\someone\\plans.txt on 192.168.1.7:80", "could not open <path> on <ip>"),
    ("ValueError: Zephyrine's birthday 1990", "valueerror <w> <n>"),
])
def test_signatures_keep_the_kind_of_error_and_none_of_its_values(error, signature):
    from app.services.playbook import signature_of

    assert signature_of(error) == signature


def test_signatures_use_the_devices_and_contacts_names(client, clean_devices):
    from app.services import playbook

    add_devices("Priya Office")
    playbook._names_cache = (0.0, ())
    assert asyncio.run(playbook._signature("Priya Office cannot open the file")) == "<name> cannot open the file"


def test_a_failure_is_stored_with_its_signature_and_encrypted_values(client):
    from sqlalchemy import text

    from app.services import memory

    error = NO_DEVICE.format(ref="my pc everydat")
    asyncio.run(memory.record_error(where="tool:device.network_info", error=error, context={
        "args": {"device": "my pc everydat"}, "chat_id": None, "skill": None}))
    [row] = failures(client)
    assert (row.tool, row.signature, row.arg, row.outcome, row.origin) == (
        "device.network_info", "no device matches <value>", "device", "open", "user")
    assert row.raw == error and row.args == {"device": "my pc everydat"}

    async def raw(db):
        found = (await db.execute(text("SELECT raw, args FROM tool_failures"))).one()
        await db.commit()
        return found

    stored = run_db(client, raw)
    assert "everydat" not in stored[0] and "everydat" not in str(stored[1])


def test_the_same_failure_twice_is_two_failures_and_one_lesson(client):
    """Storing an identical lesson again used to fail (a deferred column read outside the async context)."""
    from app.models.memory import Memory
    from app.services import memory

    for _ in range(2):
        asyncio.run(memory.record_error(where="tool:web.fetch", error="the page was empty", context={"args": {}}))

    async def lessons(db):
        found = (await db.execute(select(Memory).where(Memory.kind == "error"))).scalars().all()
        await db.commit()
        return [(m.content, m.hits) for m in found]

    assert run_db(client, lessons) == [("tool:web.fetch: the page was empty", 1)] and len(failures(client)) == 2


# ------------------------------------------------------------------------------------------------- conclusions
def test_a_fix_that_keeps_working_becomes_an_exact_rule(client, monkeypatch):
    async def ok(ctx, **kw: Any) -> dict:
        return {"ok": True}

    register_tool(monkeypatch, "t.fail", ok, TEXT)
    tried = [("a1", "t.fail", {"text": "open it", "mode": "careful"})]
    fail_and_fix(tried=tried)
    assert learned(client) == []  # one success is a coincidence
    fail_and_fix(tried=tried)
    [rule] = learned(client)
    assert (rule.tool, rule.signature) == ("t.fail", "the window was not found")
    assert rule.action == {"do": "use", "steps": [{"tool": "$tool", "args": {"*": "$*", "mode": "careful"}}]}
    assert "`mode` = `\"careful\"`" in rule.instruction and rule.cause
    assert rule.evidence_successes == 2 and rule.confidence == 0.75 and rule.origin == "user"
    assert "open it" not in f"{rule.signature} {rule.cause} {rule.instruction} {rule.action}"


def test_a_fix_that_fails_too_often_is_no_rule(client, monkeypatch):
    async def ok(ctx, **kw: Any) -> dict:
        return {"ok": True}

    register_tool(monkeypatch, "t.fail", ok, TEXT)
    tried = [("a1", "t.fail", {"text": "open it", "mode": "fast"})]
    fail_and_fix(tried=tried, worked=False)
    fail_and_fix(tried=tried, times=2)
    assert learned(client) == []  # 2 of 3 is 67 %: not enough
    fail_and_fix(tried=tried)
    assert [(r.status, r.evidence_successes, r.evidence_tries) for r in learned(client)] == [("active", 3, 4)]
    fail_and_fix(tried=tried, worked=False, times=2)
    assert [r.status for r in learned(client)] == ["demoted"]  # 3 of 5: the conclusion is withdrawn


def test_values_of_the_request_never_get_into_a_rule(client):
    """A fix that depends on the request (a search text) is kept as "use this tool", without the text."""
    from app.services.playbook import fix_of

    tried = [("a1", "web.search", {"query": "Zephyrine's birthday"}), ("a2", "browser.open", {"url": "https://y.example"})]
    assert fix_of("web.fetch", {"url": "https://x.example"}, tried) == {"do": "hint",
                                                                       "tools": ["web.search", "browser.open"]}
    assert fix_of("web.fetch", {"url": "https://x.example"}, [
        ("a1", "browser.open", {"url": "https://x.example"}), ("a2", "browser.read", {"tab": "{{steps.a1.tab}}"})]) == {
        "do": "use", "steps": [{"tool": "browser.open", "args": {"url": "$url"}},
                               {"tool": "browser.read", "args": {"tab": "{{alt1.tab}}"}}]}


def test_the_users_answers_lead_to_that_question(client):
    from app.services import playbook

    error = "the recipient 'the team' is unknown"

    async def teach() -> None:
        for who in ("ana@example.com", "bo@example.com"):
            await playbook.record_failure(tool="t.mail", error=error, args={"to": "the team"})
            await playbook.learn_from_answer(tool="t.mail", error=error, args={"to": "the team"},
                                             answer={"to": who}, worked=True)

    asyncio.run(teach())
    [rule] = learned(client)
    assert rule.action == {"do": "ask", "arg": "to"} and "Who should get it?" in rule.instruction
    found = asyncio.run(playbook.prescribe("t.mail", error, {"to": "the team"}))
    assert found.kind == "ask" and found.question == "Who should get it?"
    assert [o["value"]["set"]["to"] for o in found.options] == ["bo@example.com", "ana@example.com"]


# ------------------------------------------------------------------------------------------------- the planner
def install_failing(monkeypatch, name: str, results: list[dict[str, Any]], calls: list[tuple[str, dict[str, Any]]],
                    **spec: Any) -> None:
    """The real tool's schema with scripted results (the last one repeats)."""
    from app.skills.tools import TOOLS, Tool

    real = TOOLS[name]

    async def fn(ctx, **args: Any) -> dict:
        calls.append((name, args))
        return dict(results[min(sum(n == name for n, _ in calls), len(results)) - 1])

    monkeypatch.setitem(TOOLS, name, Tool(name, real.description, fn, real.params, real.risk, real.confirm, None,
                                          real.category, **spec))


class Ctx:
    """What a job context needs for a planner run outside a job."""

    job_id, user_id = None, 1

    def __init__(self) -> None:
        self.lines: list[str] = []

    async def log(self, message: str, **kw: Any) -> None:
        self.lines.append(message)

    step = progress = delta = log

    def check_cancel(self) -> None:
        return None


def run_and_adapt(client, steps: list[Any], *, text: str, chat_id: int, intents: tuple[str, ...] = ("device",)) -> Any:
    """The planner's steps run, then PlanRun.adapt tries another way - without a chat turn around it."""
    run_ = plan_run(intents, steps=steps)
    run_.ctx, run_.chat_id, run_.user_text = Ctx(), chat_id, text

    async def go() -> None:
        await run_.run_steps()
        await run_.adapt()

    client.portal.call(go)
    return run_


def test_a_device_name_with_leftover_words_is_fixed_by_the_rule(auth_client, monkeypatch, clean_devices):
    """ "Run ipconfig on my pc everydat": the rule names the device the words name and the same step runs again."""
    calls: list[tuple[str, dict[str, Any]]] = []
    install_failing(monkeypatch, "device.network_info", [
        {"ok": False, "error": NO_DEVICE.format(ref="my pc everydat"), "retryable": False},
        {"ok": True, "summary": "IPv4 192.0.2.10"}], calls)
    run_ = run_and_adapt(auth_client, [rec_step("s1", "device.network_info", {"device": "my pc everydat"})],
                         text="run ipconfig on my pc everydat", chat_id=new_chat(auth_client))
    assert [a["device"] for _, a in calls] == ["my pc everydat", "my pc"]
    assert [(st.status, st.alt_of) for st in run_.steps] == [("failed", None), ("ok", "s1")]
    assert any(line.startswith("Seen before: The device name") for line in run_.ctx.lines)
    [rule] = [r for r in rules(auth_client) if r.key == "builtin:device-name-words"]
    assert (rule.uses, rule.tries, rule.successes) == (1, 1, 1) and rule.confidence > 0.7
    [failure] = failures(auth_client)
    assert failure.outcome == "fixed" and failure.via == "rule" and failure.intent == "device"


def test_a_rule_never_skips_the_approval_of_a_risky_step(auth_client, monkeypatch, clean_devices):
    """ "Run it as administrator" is the right fix - and still waits for the user's approval."""
    calls: list[tuple[str, dict[str, Any]]] = []
    install_failing(monkeypatch, "device.run_console", [
        {"ok": False, "error": "Access is denied. Run it as administrator.", "retryable": True}, {"ok": True}], calls)
    args = {"device": "this device", "command": "netstat -ano"}
    run_ = run_and_adapt(auth_client, [rec_step("s1", "device.run_console", args)], text="run netstat on this device",
                         chat_id=new_chat(auth_client))
    assert calls == [("device.run_console", args)]  # the elevated run has not happened
    assert run_.gated and run_.steps[-1].status == "pending_approval"
    card = next(a for a in approvals(auth_client) if a["id"] == run_.steps[-1].approval_id)
    assert "administrator" in card["summary"] and "elevated" in card["summary"]


def test_a_device_is_never_taken_from_elsewhere_in_the_request(client, clean_devices):
    from app.services import playbook

    add_devices("Gaming PC")

    def derived(ref: str, request: str) -> Any:
        return asyncio.run(playbook._derive("device", ref, request))

    assert derived("the gaming pc over there", "check the gaming pc over there") == "Gaming PC"
    assert derived("the fridge", "check the fridge, not the gaming pc") is None


def test_a_missing_file_is_found_by_its_name_and_confirmed_by_the_user(auth_client, monkeypatch, rec):
    """A guessed file number: the file the user named is looked up, the user confirms it, then it is read."""
    from app.services import file_index

    async def search(db, query, **kw: Any) -> list[dict[str, Any]]:
        assert query == "budget 2026.xlsx"
        return [{"id": 41, "name": "Budget 2026.xlsx"}, {"id": 7, "name": "notes.txt"}]

    monkeypatch.setattr(file_index, "search_files", search)
    calls: list[tuple[str, dict[str, Any]]] = []
    install_failing(monkeypatch, "files.read", [
        {"ok": False, "error": "File not found (it may be in the recycle bin)."}, {"ok": True, "content": "x"}], calls)
    rec.install("files.request_access", {"ok": True, "granted": True})
    run_ = run_and_adapt(auth_client, [rec_step("s1", "files.read", {"file_id": 999})], intents=("files",),
                         text="open the budget 2026.xlsx and tell me the total", chat_id=new_chat(auth_client))
    assert [a["file_id"] for a in rec.of("files.request_access")] == [41]
    assert [a for _, a in calls] == [{"file_id": 999}, {"file_id": 41}]
    assert run_.steps[-1].status == "ok"


def test_a_failure_nothing_could_fix_is_kept_with_its_context(auth_client, monkeypatch):
    async def strange(ctx, text: str, mode: str = "fast") -> dict:
        return {"ok": False, "error": f"the text '{text}' is too long for this window"}

    register_tool(monkeypatch, "t.fail", strange, TEXT)
    run_ = plan_run(("notes", "web"), steps=[rec_step("s1", "t.fail", {"text": "my shopping list"})])
    run_.ctx, run_.chat_id, run_.user_text, run_.offline = Ctx(), new_chat(auth_client), "write it down", True

    async def go() -> None:
        await run_.run_steps()
        await run_.adapt()

    auth_client.portal.call(go)
    assert len(run_.steps) == 1  # no rule and no model: nothing else was tried
    [row] = failures(auth_client)
    assert (row.intent, row.arg, row.outcome) == ("notes,web", "text", "open")
    assert row.signature == "the text <value> is too long for this window"


def test_nothing_is_derived_from_private_data(client):
    """The words of a private address are not turned into a web search (the data-flow rules could not see it)."""
    from app.services import playbook

    args = {"url": "https://www.example.com/guides/setup-guide.html"}
    found = asyncio.run(playbook.prescribe("web.fetch", "HTTP 404", args))
    assert found.steps[0] == ("web.search", {"query": "example guides setup guide"})
    assert asyncio.run(playbook.prescribe("web.fetch", "HTTP 404", args, tainted=True)) is None


def test_refusals_are_never_worked_around_by_a_rule(client):
    from app.services import playbook

    for error in ("The user did not approve (declined) - nothing was done.", "refused: private address",
                  "Office PC is blocked", "needs your approval first"):
        assert asyncio.run(playbook.prescribe("web.fetch", error, {"url": "https://x.example"})) is None, error


def test_a_rule_that_asks_goes_on_with_the_answer_and_learns_from_it(auth_client, llm, monkeypatch):
    """Two answers taught that this failure needs the user: the third time Elvin asks at once, with what worked."""
    from app.services import playbook

    calls: list[str] = []

    async def share(ctx, to: str, text: str) -> dict:
        calls.append(to)
        return {"ok": True} if "@" in to else {"ok": False, "error": f"the recipient '{to}' is unknown"}

    register_tool(monkeypatch, "t.share", share, {
        "type": "object", "additionalProperties": False, "required": ["to", "text"],
        "properties": {"to": {"type": "string"}, "text": {"type": "string"}}})

    async def teach() -> None:
        for who in ("ana@example.com", "bo@example.com"):
            error = "the recipient 'the crew' is unknown"
            await playbook.record_failure(tool="t.share", error=error, args={"to": "the crew"})
            await playbook.learn_from_answer(tool="t.share", error=error, args={"to": "the crew"},
                                             answer={"to": who}, worked=True)

    asyncio.run(teach())
    llm.plan = plan(step("s1", "t.share", {"to": "the team", "text": "lunch at noon"}))
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the web and share lunch at noon with the team")
    drain_jobs()
    asked = assistants(auth_client, cid)[-1]
    question = asked["meta"]["question"]
    assert question["text"] == "Who should get it?" and "the team" in question["why"]
    assert [o["label"] for o in question["options"]] == ["bo@example.com", "ana@example.com"]
    answer(auth_client, cid, asked["id"], option=question["options"][1]["id"])
    drain_jobs()
    assert calls == ["the team", "ana@example.com"]
    done = assistants(auth_client, cid)[-1]["meta"]["plan"]["steps"][0]
    assert done["status"] == "ok" and "error" not in done  # the old failure is settled, not shown as one
    assert failures(auth_client)[-1].outcome == "fixed" and failures(auth_client)[-1].fix["value"] == "ana@example.com"
    [rule] = learned(auth_client)
    assert (rule.uses, rule.successes) == (1, 1)


def test_without_a_rule_the_planner_works_as_before(auth_client, llm, monkeypatch, rec):
    """An unknown kind of failure: the code's own alternative runs - and teaches the playbook."""
    calls: list[tuple[str, dict[str, Any]]] = []
    install_failing(monkeypatch, "web.fetch", [{"ok": False, "error": "the page was empty"}], calls)
    rec.install("browser.open", {"ok": True, "tab": "t1"})
    rec.install("browser.read", {"ok": True, "text": "hello"})
    llm.plan = plan(step("s1", "web.fetch", {"url": "https://example.com/a"}))
    cid = new_chat(auth_client)
    for again in ("", " please"):
        send(auth_client, cid, f"read https://example.com/a{again}")
        drain_jobs()
    assert rec.of("browser.open") == [{"url": "https://example.com/a"}] * 2
    [rule] = learned(auth_client)
    assert rule.signature == "the page was empty" and rule.action["steps"][0] == {
        "tool": "browser.open", "args": {"url": "$url"}}


# ------------------------------------------------------------------------------------------------- demotion
def test_a_rule_that_stops_working_is_demoted_until_it_works_again(client, monkeypatch):
    from app.services import playbook

    async def ok(ctx, **kw: Any) -> dict:
        return {"ok": True}

    register_tool(monkeypatch, "t.fail", ok, TEXT)
    tried = [("a1", "t.fail", {"text": "open it", "mode": "careful"})]
    fail_and_fix(tried=tried, times=2)
    error, args = "the window was not found", {"text": "open it"}

    async def use(worked: bool) -> Any:
        await playbook.record_failure(tool="t.fail", error=error, args=args)
        found = await playbook.prescribe("t.fail", error, args)
        if found is not None:
            await playbook.applied(found, tool="t.fail", error=error, chat_id=None)
            await playbook.settle(tool="t.fail", error=error, args=args, chat_id=None, worked=worked, tried=tried)
        return found

    assert asyncio.run(use(True)).steps == [("t.fail", {"text": "open it", "mode": "careful"})]
    for _ in range(3):
        asyncio.run(use(False))
    [rule] = learned(client)
    assert rule.status == "demoted" and rule.confidence < 0.45
    assert asyncio.run(use(False)) is None  # no longer used
    fail_and_fix(tried=tried, times=2)  # the same fix works again: two new successes bring it back
    [rule] = learned(client)
    assert rule.status == "active" and asyncio.run(use(True)) is not None


# ------------------------------------------------------------------------------------------------- scheduled actions
def test_a_failed_scheduled_step_gets_one_more_try_by_the_rule(auth_client, fake_llm, monkeypatch, clean_sched,
                                                               clean_devices):
    add_devices("Gaming PC")
    calls: list[tuple[str, dict[str, Any]]] = []
    install_failing(monkeypatch, "device.network_info", [
        {"ok": False, "error": NO_DEVICE.format(ref="gaming pc everydat"), "retryable": False},
        {"ok": True, "device": "Gaming PC", "summary": "IPv4 192.0.2.10", "text": "ok"}], calls)
    _schedule(auth_client, [{"tool": "device.network_info", "args": {"device": "gaming pc everydat"}}])
    [task] = tasks(auth_client)
    _repoint(auth_client, task.id, "gaming pc everydat")
    tick(auth_client, aware(task.run_at) + timedelta(seconds=1))
    drain_jobs()
    assert [a["device"] for _, a in calls] == ["gaming pc everydat", "Gaming PC"]
    [task] = tasks(auth_client)
    assert task.status == "done" and any("One more try" in line["text"] for line in task.log)
    [failure] = failures(auth_client)
    assert failure.intent == "scheduled" and failure.outcome == "fixed"


def test_an_approved_scheduled_step_is_never_changed_without_a_new_yes(client, clean_devices):
    from app.services import playbook

    add_devices("Gaming PC")
    args = {"device": "gaming pc everydat", "command": "sfc /scannow"}
    fix = asyncio.run(playbook.scheduled_fix("device.run_console", NO_DEVICE.format(ref="gaming pc everydat"), args,
                                             approved=True))
    assert isinstance(fix, playbook.ScheduledQuestion) and fix.question == "Did you mean “Gaming PC”?"
    assert [o["value"] for o in fix.options] == [
        {"set": {"arg": "device", "from": "gaming pc everydat", "to": "Gaming PC"}}, {"go": False}]
    # and a fix that would need an approval is not run either
    fix = asyncio.run(playbook.scheduled_fix("device.run_console", "Access is denied. Run it as administrator.",
                                             {"device": "Gaming PC", "command": "netstat -ano"}, approved=False))
    assert isinstance(fix, playbook.ScheduledQuestion) and "administrator" in fix.question


def run_and_get_the_question(client, monkeypatch, tool: str, error: str, args: dict[str, Any],
                             calls: list[Any]) -> tuple[int, Any]:
    """A due action fails with ``error``; returns (chat id, the one question that was asked about it)."""
    install_failing(monkeypatch, tool, [{"ok": False, "error": error, "retryable": False},
                                        {"ok": True, "device": "Office PC", "summary": "fine", "text": "ok"}], calls)
    cid = new_chat(client)
    _schedule(client, [{"tool": "device.network_info", "args": {"device": "Office PC"}}], chat_id=cid)
    [task] = tasks(client)
    _repoint(client, task.id, args.pop("device"), tool=tool, args=args)
    tick(client, aware(task.run_at) + timedelta(seconds=1))
    drain_jobs()
    assert tasks(client)[0].status == "failed" and len(calls) == 1
    messages = assistants(client, cid)
    assert any("Scheduled action failed" in m["content"] for m in messages)
    [asked] = [m for m in messages if m["meta"].get("question")]
    return cid, asked


def test_the_answer_about_a_scheduled_action_runs_it_again_and_teaches(auth_client, fake_llm, monkeypatch, clean_sched,
                                                                      clean_devices):
    add_devices("Office PC", "Gaming PC")
    calls: list[tuple[str, dict[str, Any]]] = []
    cid, asked = run_and_get_the_question(auth_client, monkeypatch, "device.network_info",
                                          NO_DEVICE.format(ref="the fridge"), {"device": "the fridge"}, calls)
    option = next(o for o in asked["meta"]["question"]["options"] if o["label"] == "Office PC")
    answer(auth_client, cid, asked["id"], option=option["id"])
    drain_jobs()
    again = tasks(auth_client)[-1]
    assert again.status == "scheduled" and not again.needs_approval and len(calls) == 1
    tick(auth_client, aware(again.run_at) + timedelta(seconds=1))
    drain_jobs()
    assert len(calls) == 2 and "Scheduled action finished" in assistants(auth_client, cid)[-1]["content"]
    [failure] = failures(auth_client)
    assert failure.outcome == "fixed" and failure.fix["value"] == "Office PC"  # the answer taught the playbook


def test_a_fix_that_needs_rights_is_asked_about_and_still_approved(auth_client, fake_llm, monkeypatch, clean_sched,
                                                                  clean_devices):
    """ "Shall I run it as administrator?" - Yes: the approval dialog comes next, and nothing has run."""
    add_devices("Office PC")
    calls: list[tuple[str, dict[str, Any]]] = []
    cid, asked = run_and_get_the_question(
        auth_client, monkeypatch, "device.run_console", "Access is denied. Run it as administrator.",
        {"device": "Office PC", "command": "netstat -ano"}, calls)
    question = asked["meta"]["question"]
    assert "administrator" in question["text"] and [o["label"] for o in question["options"]] == ["Yes", "No, leave it"]
    answer(auth_client, cid, asked["id"], option="1")
    drain_jobs()
    assert "needs your approval first" in assistants(auth_client, cid)[-1]["content"]
    again = tasks(auth_client)[-1]
    assert again.status == "pending_approval" and again.steps[0]["args"]["elevated"] is True
    assert [a for a in approvals(auth_client) if a["id"] == again.approval_id]
    tick(auth_client, aware(again.run_at) + timedelta(seconds=1))
    drain_jobs()
    assert len(calls) == 1  # nothing ran without the approval


def _schedule(client, steps: list[dict[str, Any]], chat_id: int | None = None) -> None:
    from app.services import scheduled_tasks as sched

    client.portal.call(lambda: sched.create_task(steps=steps, when="in 5 minutes", title="Check the network",
                                                 chat_id=chat_id, user_id=1))


def _repoint(client, task_id: int, device: str, tool: str = "device.network_info",
             args: dict[str, Any] | None = None) -> None:
    """Scheduling resolves the device at once; the stored step gets the broken name back (as an older row had it)."""
    from app.models.scheduled_models import ScheduledTask
    from app.services import scheduled_tasks as sched

    async def change(db):
        row = await db.get(ScheduledTask, task_id)
        row.steps = [{**row.steps[0], "tool": tool, "args": {"device": device, **(args or {})}}]
        row.approved_hash = sched.steps_hash(row.steps)
        await db.commit()

    run_db(client, change)


# ------------------------------------------------------------------------------------------------- the view
def test_the_memory_page_lists_the_rules_and_switches_one_off(auth_client):
    page = auth_client.get("/memory", headers={"accept": "text/html"}).text
    assert 'id="playbook"' in page and "playbook.js" in page
    body = auth_client.get("/api/playbook/rules", headers=api_headers(auth_client)).json()
    assert body["stats"]["min_successes"] == 2
    rule = next(i for i in body["items"] if i["signature"] == "http403")
    assert rule["cause"] and rule["instruction"] and rule["uses"] == 0 and rule["success_rate"] is None
    from app.services import playbook

    url = {"url": "https://example.com/a"}
    assert asyncio.run(playbook.prescribe("web.fetch", "HTTP 403", url)).steps[0] == ("browser.open", url)
    r = auth_client.patch(f"/api/playbook/rules/{rule['id']}", json={"enabled": False},
                          headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert asyncio.run(playbook.prescribe("web.fetch", "HTTP 403", url)) is None
    assert auth_client.patch("/api/playbook/rules/999999", json={"enabled": True},
                             headers=api_headers(auth_client)).status_code == 404


def test_the_api_needs_a_login(client):
    assert client.get("/api/playbook/rules", headers={"accept": "application/json"}).status_code == 401


# ------------------------------------------------------------------------------------------------- training origin
def training_chat(client) -> int:
    from app.models.chat import Chat, Project
    from app.services import training_data as td

    async def make(db):
        project = Project(name=f"{td.TRAINING_PROJECT} {datetime.now(UTC):%f}", slug=f"soak-{datetime.now(UTC):%f}")
        db.add(project)
        await db.flush()
        chat = Chat(title="Anything", project_id=project.id)
        db.add(chat)
        await db.commit()
        return chat.id

    return run_db(client, make)


def test_rules_of_training_runs_are_marked_and_the_users_own_are_not(client, monkeypatch):
    async def ok(ctx, **kw: Any) -> dict:
        return {"ok": True}

    register_tool(monkeypatch, "t.fail", ok, TEXT)
    tried = [("a1", "t.fail", {"text": "open it", "mode": "careful"})]
    soak = training_chat(client)
    fail_and_fix(tried=tried, chat_id=soak)
    fail_and_fix(tried=tried, error="nothing was found")
    fail_and_fix(tried=tried, error="nothing was found", chat_id=soak)
    fail_and_fix(tried=tried, chat_id=soak)
    assert {r.signature: r.origin for r in learned(client)} == {
        "the window was not found": "training",  # two successes in training chats
        "nothing was found": "user"}  # one of its two came from the user's own chat
    assert {f.origin for f in failures(client)} == {"training", "user"}


def test_the_soak_test_uses_the_names_training_chats_are_recognised_by():
    import re

    from app.services import training_data as td
    from tests.test_publish_safe import ROOT

    source = (ROOT / "scripts" / "stress" / "ai_soak.py").read_text(encoding="utf-8")
    assert re.search(rf'"name": f"{re.escape(td.TRAINING_PROJECT)} ', source)
    assert f'"title": f"{td.TRAINING_CHAT} ' in source
