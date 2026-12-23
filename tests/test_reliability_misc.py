"""Smaller reliability fixes: a failed health probe counts toward the model's circuit breaker, media failures carry
their reason under "error", an explicit video/music query is searched as given (mood only for mood-based picks),
enforce_count is race-free on PostgreSQL (advisory lock) and still works on SQLite, and the notes / to-dos /
reminders / contacts / projects pages plus data.analyze_sheet / viz.create results carry a disclaimer."""

# ruff: noqa: F811 - pytest fixtures are imported from tests/test_media_mood.py
from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.core import limits
from app.models.memory import Memory
from tests.test_media_mood import fake_youtube, feel, fresh  # noqa: F401  (fixtures + helper)


# ------------------------------------------------------------------------------------------ probe breaker (6)
def test_failed_probes_open_the_breaker_like_failed_calls():
    from app.services.llm_router import LLMRouter

    router = LLMRouter()
    state = {"up": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if not state["up"]:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json={"object": "list", "data": []})

    async def scenario() -> dict[str, Any]:
        await router._client.aclose()
        router._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        p = router.providers["gateway"]
        out: dict[str, Any] = {"first": await router.probe("gateway")}
        out["after_one"] = (p.failures, p.available())
        out["second"] = await router.probe("gateway")
        out["after_two"] = (p.failures, p.available(), p.public()["available"], p.last_error)
        state["up"] = True
        p.open_until = time.monotonic() - 1  # the cool-down has passed
        out["third"] = await router.probe("gateway")
        out["after_three"] = (p.failures, p.available())
        await router.close()
        return out

    out = asyncio.run(scenario())
    assert out["first"]["ok"] is False and out["first"]["detail"] == "ConnectError"
    assert out["after_one"] == (1, True)  # one failure: like a failed call, not open yet
    failures, available, public, last_error = out["after_two"]
    assert failures == 2 and available is False and public is False and "probe: ConnectError" in last_error
    assert out["third"]["ok"] is True and out["after_three"] == (0, True)  # healthy again once it answers


# ------------------------------------------------------------------------------------- media failure reason (5)
def test_a_media_failure_says_why_under_error(client):
    from app.services.media import intent
    from app.services.media.common import Reporter

    plan = intent.plan_from_rules("make an image of a red fox at dawn", {})
    plan.mode = "image"
    res = asyncio.run(intent.run_plan(plan, Reporter()))
    assert res["ok"] is False and res["unavailable"]
    assert res["error"] == res["message"] and res["error"].startswith("Nothing could be generated: ")
    assert len(res["error"]) > len("Nothing could be generated: ") + 5  # the real reason (FLUX is off in tests)
    play = intent.plan_from_rules("play my lofi playlist", {})
    play.mode = "none"
    none = asyncio.run(intent.run_plan(play, Reporter()))
    assert none["ok"] is False and none["error"] == none["message"]


# -------------------------------------------------------------------------------------- mood video query (12)
def _search_query(url: str) -> str:
    return parse_qs(urlsplit(url).query)["search_query"][0]


def test_an_explicit_query_is_searched_exactly_as_given(fresh, fake_youtube):
    from app.services.media import mood

    feel("I'm so stressed out.")
    res = asyncio.run(mood.suggestions(query="Bohemian Rhapsody", kind="video", youtube_limit=2))
    assert _search_query(fake_youtube[-1]) == "Bohemian Rhapsody"  # no "calming" appended
    assert res["why"] == "you asked for “Bohemian Rhapsody”" and res["query"] == "Bohemian Rhapsody"
    mood_only = asyncio.run(mood.suggestions(query="something calming", kind="video", youtube_limit=2))
    assert _search_query(fake_youtube[-1]) == mood.TARGETS["calm"]["queries"][0]  # mood-based: the mood query
    assert mood_only["query"] is None


def test_library_mood_items_never_replace_an_explicit_request(fresh, fake_youtube):
    from app.services.media import common, mood

    row = asyncio.run(common.store_bytes(b"ID3" + b"\x00" * 500, folder="music", stem="rain", ext="mp3",
                                         mime="audio/mpeg"))
    calm = asyncio.run(common.create_item(kind="music", title="Soft rain", file_id=row.id, moods=["calm"]))
    feel("I'm so tense today.")
    asked = asyncio.run(mood.play(query="Bohemian Rhapsody"))
    assert asked["ok"] and asked["source"] == "youtube" and asked["item"]["id"] != calm.id
    assert _search_query(fake_youtube[-1]) == "Bohemian Rhapsody"
    assert asked["item"]["moods"] == []  # the requested song is not tagged with today's mood
    assert "Bohemian Rhapsody" in asked["why"]
    suggested = asyncio.run(mood.play())  # no request: mood-based pick from the library
    assert suggested["source"] == "library" and suggested["item"]["id"] == calm.id


def test_explicit_query_detection():
    from app.services.media.mood import explicit_query

    assert explicit_query("Bohemian Rhapsody") == "Bohemian Rhapsody"
    assert explicit_query("calm piano") == "calm piano"
    for moody in ("something calming", "mind altering", "relaxing music", "lofi", "", None):
        assert explicit_query(moody) is None, moody


# -------------------------------------------------------------------------------------------- limits (13)
class _Result:
    def __init__(self, value: int) -> None:
        self.value = value

    def scalar_one(self) -> int:
        return self.value


class _FakePostgres:
    """Records statements like an AsyncSession bound to PostgreSQL."""

    def __init__(self, count: int) -> None:
        self.bind = type("Bind", (), {"dialect": type("Dialect", (), {"name": "postgresql"})()})()
        self.count = count
        self.statements: list[tuple[str, Any]] = []

    async def execute(self, stmt: Any, params: Any = None) -> _Result:
        self.statements.append((str(stmt), params))
        return _Result(self.count)


def test_enforce_count_holds_an_advisory_lock_on_postgres(monkeypatch):
    db = _FakePostgres(count=3)
    assert asyncio.run(limits.enforce_count(db, Memory, "memories_total")) == 3
    lock_sql, params = db.statements[0]
    assert "pg_advisory_xact_lock" in lock_sql and params == {"key": limits.advisory_key("memories")}
    assert "count" in db.statements[1][0].lower()  # the count runs after the lock is held
    assert limits.advisory_key("memories") == limits.advisory_key("memories") != limits.advisory_key("chats")
    monkeypatch.setitem(limits.LIMITS, "memories_total", 3)
    with pytest.raises(limits.LimitExceeded):
        asyncio.run(limits.enforce_count(_FakePostgres(count=3), Memory, "memories_total", what="memories"))


def test_enforce_count_works_on_sqlite(client):
    from app.db.session import get_sessionmaker

    async def scenario() -> int:
        async with get_sessionmaker()() as db:
            n = await limits.enforce_count(db, Memory, "memories_total")
            await db.commit()
            return n

    assert asyncio.run(scenario()) >= 0


# --------------------------------------------------------------------------------------------- disclaimers (14)
@pytest.mark.parametrize(("path", "page"), [("/notes", "notes"), ("/todos", "todos"), ("/reminders", "reminders"),
                                            ("/contacts", "contacts"), ("/projects", "projects")])
def test_pages_show_the_disclaimer_component(auth_client, path, page):
    r = auth_client.get(path, headers={"accept": "text/html"})
    assert r.status_code == 200
    html = r.text.split(f'id="{page}-disclaimer"', 1)
    assert len(html) == 2, path
    assert html[1].split("</p>", 1)[0].split(">", 1)[1].startswith("Disclaimer:")


def test_viz_create_and_analyze_sheet_results_carry_a_disclaimer(client, monkeypatch):
    from app.services import llm_router
    from app.services.insights import viz
    from app.services.insights.common import DISCLAIMERS, Reporter
    from app.services.insights.excel import analyze_sheet
    from tests.test_charts_excel import add_workspace_file

    saved = asyncio.run(viz.save_viz(title=f"Disclaimer {uuid.uuid4().hex[:6]}", source_kind="data",
                                     chart={"type": "bar", "labels": ["a"], "datasets": [{"data": [1]}]}))
    assert saved["disclaimer"] == DISCLAIMERS["charts"]
    market = asyncio.run(viz.save_viz(title="Market", source_kind="market",
                                      chart={"type": "line", "labels": ["d1"], "datasets": [{"data": [2]}]}))
    assert market["disclaimer"] == DISCLAIMERS["market"]

    async def down(self, *a, **kw):
        raise llm_router.LLMUnavailable("offline")

    monkeypatch.setattr(llm_router.LLMRouter, "json", down)
    csv = "month,visitors\n" + "\n".join(f"2026-{m:02d}-01,{100 + m}" for m in range(1, 7))
    fid = add_workspace_file(f"disclaimer-{uuid.uuid4().hex[:6]}.csv", csv.encode())
    res = asyncio.run(analyze_sheet(Reporter.quiet(), fid))
    assert res["ok"] and res["disclaimer"] == DISCLAIMERS["charts"]


@pytest.mark.parametrize("breaks", [1, 2])
def test_a_whole_answer_that_broke_off_is_asked_for_once_more(breaks):
    """The gateway closed the connection mid-answer and the trip planner crashed (training, 2026-12-22). Nobody saw the
    first half of a whole answer, so ``chat`` asks once more - and only once."""
    from app.services.llm_router import LLMResult, LLMRouter, StreamBroken

    router, calls = LLMRouter(), []

    async def stream(messages, *, on_provider=None, **kw):
        calls.append(1)
        if on_provider:
            on_provider(LLMResult("", "gateway", "gemma", 5))
        yield "half an "
        if len(calls) <= breaks:
            raise StreamBroken("half an ", "gateway", "RemoteProtocolError: peer closed connection")
        yield "answer"

    router.stream = stream  # type: ignore[method-assign]

    async def scenario() -> str:
        try:
            return (await router.chat([{"role": "user", "content": "plan a trip"}])).text
        finally:
            await router.close()

    if breaks == 1:
        assert asyncio.run(scenario()) == "half an answer" and len(calls) == 2
    else:
        with pytest.raises(StreamBroken):
            asyncio.run(scenario())
        assert len(calls) == 2


def test_a_tool_whose_model_broke_off_says_so_instead_of_crashing():
    from app.services.llm_router import StreamBroken
    from app.skills.insights_tools import _safe

    async def broken() -> dict[str, Any]:
        raise StreamBroken("", "gateway", "RemoteProtocolError")

    res = asyncio.run(_safe(broken()))
    assert res["ok"] is False and res["retryable"] is True and "stopped in the middle" in res["error"]
