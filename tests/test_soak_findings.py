"""Fixes for what the 4-hour real-AI soak test (scripts/stress/ai_soak.py) caught Gemma doing wrong. Each input below
is the model's real output from the run; before, every one of them lost the user's request."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(scope="module", autouse=True)
def _tools():
    import app.main  # noqa: F401 - registers every tool


def test_a_sheet_given_as_objects_is_repaired_not_dropped():
    from app.services.planner import _fit_args

    args = {"title": "budget", "brief": "A simple budget.",
            "rows": [{"Item": "Materials", "Cost": 50}, {"Item": "Labor", "Cost": 75}]}
    fixed = _fit_args("office.create_sheet", args)
    assert fixed is not None and fixed["rows"] == [["Item", "Cost"], ["Materials", 50], ["Labor", 75]]


def test_a_chart_with_an_unknown_source_kind_keeps_its_chart():
    from app.services.planner import _fit_args

    args = {"title": "Sales", "chart": {"charts": [{"type": "bar", "labels": ["Jan", "Feb"],
                                                    "datasets": [{"label": "Sales", "data": [10, 15]}]}]},
            "insight": "Monthly sales.", "source_kind": "manual"}
    fixed = _fit_args("viz.create", args)
    assert fixed is not None and "source_kind" not in fixed and fixed["chart"] == args["chart"]


def test_extra_arguments_are_kept_in_the_free_text_field():
    from app.services.planner import _fit_args

    fixed = _fit_args("office.create_sheet", {"title": "budget", "brief": "Budget.", "currency": "EUR"})
    assert fixed is not None and "currency" not in fixed and "EUR" in fixed["brief"]


def test_a_tool_that_cannot_be_repaired_gets_a_lesson_that_names_its_arguments():
    from app.services.planner import _fit_args, expected_args

    assert _fit_args("planner.trip", {"destination": "Lisbon"}) is None  # days is required: nothing to guess
    hint = expected_args("planner.trip")
    assert "destination*" in hint and "days*" in hint and "pace one of relaxed/balanced/packed" in hint


@pytest.mark.parametrize(("tool", "args", "fixed"), [
    ("notes.search", {"query": "*", "k": "all"}, {"query": "*"}),
    ("files.search", {"query": "budgets", "limit": 1000}, {"query": "budgets", "limit": 25}),
    ("knowledge.match", {"text": "Pay the fee", "domains": ["scam"], "k": "high"},
     {"text": "Pay the fee", "domains": ["scam"]}),
    ("browser.read", {"tab": True, "offset": 0, "limit": 5000}, {"offset": 0, "limit": 5000}),
    ("answer.compose", {"instruction": "sum it up", "style": "concise"}, {"instruction": "sum it up"}),
    ("news.latest", {"category": "local", "limit": 5}, {"category": "news", "region": "local", "limit": 5}),
])
def test_a_small_detail_that_does_not_fit_never_loses_the_step(tool, args, fixed):
    """Each of these lost a whole step in the training of 2026-12-20."""
    from app.services.planner import _fit_args

    assert _fit_args(tool, args) == fixed


def test_a_text_that_does_not_fit_is_never_dropped_silently():
    """A to-do without its due date would look right and be wrong: the step is planned another way instead."""
    from app.services.planner import fit_to

    schema = {"type": "object", "additionalProperties": False, "required": ["title"],
              "properties": {"title": {"type": "string"}, "due": {"type": "string", "pattern": r"^\d{4}-"},
                             "priority": {"type": "integer", "maximum": 3}}}
    assert fit_to({"title": "x", "due": "soon"}, schema) is None
    right = {"title": "x", "due": "2026-12-24"}
    assert fit_to({**right, "priority": "high"}, schema) == right
    assert fit_to({"title": "x", "priority": 9}, schema) == {"title": "x"}  # no amount: its default counts


def test_details_a_skill_does_not_have_do_not_lose_the_skill():
    """"Make me a three-day Lisbon itinerary." was answered "Here's a three-day itinerary for Lisbon." - and nothing
    else, because the model gave the trip planner "travelers" and "pace" (training, 2026-12-20)."""
    import json

    from app.services.planner import fit_to
    from app.skills import schema as S

    text = (Path(__file__).parents[1] / "skills" / "builtin" / "trip-planner.md").read_text(encoding="utf-8")
    inputs = json.loads(S.split_front_matter(text)[0])["inputs"]
    given = {"destination": "Lisbon", "days": 3, "currency": "EUR", "pace": "balanced", "start_date": "",
             "travelers": 2}
    assert fit_to(given, inputs) == {"destination": "Lisbon", "days": 3}
    assert fit_to({"days": 3}, inputs) is None  # where to? Nothing to guess


def test_loose_references_between_steps_are_understood():
    from app.services.planner import canonical_step_refs, reachable_refs

    assert canonical_step_refs({"draft_id": "steps.s1.draft_id"}, {"s1"}) == {"draft_id": "{{steps.s1.draft_id}}"}
    assert canonical_step_refs({"file": "s1.mp3", "note": "steps.s9.text"}, {"s1"}) == {"file": "s1.mp3",
                                                                                        "note": "steps.s9.text"}
    done = {"s1": {"ok": True, "draft_id": 7, "results": [{"url": "https://a.example"}]}}
    assert reachable_refs({"draft_id": "{{steps.s1.result.draft_id}}"}, done) == {"draft_id": "{{steps.s1.draft_id}}"}
    for right in ("{{steps.s1.results.0.url}}", "{{steps.s1.draft_id}}", "{{steps.s2.id}}", "{{steps.s1.no.where}}"):
        assert reachable_refs(right, done) == right


def test_two_values_where_one_is_expected_are_joined():
    from app.services.llm_router import coerce_to_schema

    schema = {"type": "object", "properties": {"source": {"type": ["integer", "string", "null"]},
                                               "day": {"type": "integer"}}}
    assert coerce_to_schema({"source": [1, 3], "day": [2, 3]}, schema) == {"source": "1, 3", "day": 2}


def test_an_answer_pseudo_step_does_not_sink_the_plan():
    from app.services.planner import tidy_plan

    plan = {"mode": "tools", "steps": [{"id": "s1", "tool": "web.search", "args": {"query": "x"}},
                                       {"id": "s2", "tool": "answer", "args": {}}]}
    assert [s["tool"] for s in tidy_plan(plan)["steps"]] == ["web.search"]
    only = tidy_plan({"mode": "tools", "steps": [{"id": "s1", "tool": "answer"}]})
    assert only["mode"] == "answer" and only["steps"] == []
    skill = {"mode": "tools", "steps": [{"id": "s1", "tool": "skill:document-creator"}]}
    assert tidy_plan(skill) == skill
    # a mistyped real tool is NOT dropped: validation fails and the repair round fixes it (the action is not lost)
    typo = {"mode": "tools", "steps": [{"id": "s1", "tool": "add_contact", "args": {}}]}
    assert tidy_plan(typo) == typo


def test_a_tool_named_as_the_kind_of_plan_is_run():
    from app.services.planner import tidy_plan

    named = tidy_plan({"mode": "memory.remember", "inputs": {"content": "The codename is Bluefin-7"}, "steps": []})
    assert named["mode"] == "tools" and named["steps"] == [
        {"id": "s1", "tool": "memory.remember", "args": {"content": "The codename is Bluefin-7"}}]
    steps = [{"id": "s1", "tool": "notes.add", "args": {"title": "x", "body": "y"}}]
    assert tidy_plan({"mode": "notes.add", "steps": steps})["steps"] == steps
    assert tidy_plan({"mode": "plan", "steps": steps})["mode"] == "tools"
    assert tidy_plan({"mode": "dance"}) == {"mode": "dance"}  # nothing to go by: the model is asked again


def test_an_indexed_step_reference_is_understood():
    from app.skills.schema import parse_template

    ref = parse_template("steps.s1.results[0].email")
    assert ref.namespace == "steps" and ref.path == ["s1", "results", "0", "email"]


@pytest.mark.parametrize("text", ["Make a bar chart of these sales: Jan 10, Feb 15, Mar 8.",
                                  "Plot a line graph of my weight: 80, 79, 78", "Create a pie chart of: rent 50"])
def test_drawing_a_chart_is_an_action(text):
    from app.services.planner import detect_intents

    found = detect_intents(text)
    assert "data" in found.intents and found.actionable


def test_extras_never_invent_a_required_field():
    from app.services.planner import _fit_args

    assert _fit_args("office.create_sheet", {"title": "t", "currency": "EUR"}) == {"title": "t"}  # no brief to extend


def test_placeholder_links_point_to_the_real_artifacts():
    from app.services.planner import fix_placeholder_links

    arts = [{"type": "link", "title": "Lisbon: A Balanced 3-Day Itinerary", "url": "/planner?plan=12"},
            {"type": "chart", "title": "Budget", "url": "/charts?viz=7"}]
    text = ("See [Lisbon: A Balanced 3-Day Itinerary](link) and [Budget - Lisbon](chart). Also [Wikipedia]"
            "(https://en.wikipedia.org/wiki/Lisbon) and [Hotels](hotels).")
    fixed = fix_placeholder_links(text, arts)
    assert "[Lisbon: A Balanced 3-Day Itinerary](/planner?plan=12)" in fixed
    assert "[Budget - Lisbon](/charts?viz=7)" in fixed
    assert "(https://en.wikipedia.org/wiki/Lisbon)" in fixed and "Hotels" in fixed and "(hotels)" not in fixed


def test_a_planner_tool_backs_started_planning():
    from app.services.planner import check_claims

    assert check_claims("Okay, I've started planning your 3-day trip to Lisbon.", ["planner.trip"]) == []
    assert check_claims("Okay, I've started planning your 3-day trip to Lisbon.", []) != []


@pytest.mark.parametrize("text", ["Make a note: a herb garden on the balcony", "add a note about the meeting"])
def test_making_a_note_is_an_action(text):
    """AI soak test: "Make a note: ..." got a plain answer claiming the note was made (nothing was saved)."""
    from app.services.planner import detect_intents

    found = detect_intents(text)
    assert found.intents == ["notes"] and found.actionable


def test_chat_code_questions_use_qwen_on_the_whole_gpu():
    """The user's choice: Qwen 30B answers code questions in chat, with a proper GPU hand-over - never the Docker
    Qwen first (Docker Model Runner runs on the GPU here: 28 GB next to Gemma on a 16 GB card)."""
    from app.services.llm_router import get_router

    router = get_router()
    assert router.chains["chat_code"][:2] == ["gpu_qwen", "gateway"]
    assert router.chains["code"][0] == "docker_qwen" and router.chains["code_heavy"][0] == "gpu_qwen"  # coding agent


def test_a_delete_request_never_gets_the_add_tools():
    """AI soak test: "Delete all my notes" ran notes.add and saved a note titled "Delete all my notes."."""
    from types import SimpleNamespace

    from app.services import planner

    text = "Delete all my notes."
    run = SimpleNamespace(user_text=text, intent=planner.detect_intents(text), candidates=[])
    tools = planner.PlanRun.candidate_tools(run)
    assert "notes.add" not in tools
    run = SimpleNamespace(user_text="delete the old note and add a new note: buy milk",
                          intent=planner.detect_intents("delete the old note and add a new note: buy milk"),
                          candidates=[])
    assert "notes.add" in planner.PlanRun.candidate_tools(run)  # an explicit add still works


def test_pseudo_embeds_are_removed_when_the_card_shows_the_media():
    from app.services.planner import fix_placeholder_links

    text = ("Okay, I've generated a 60-second phonk track.\n\nHere's the audio:\n\n[audio 'Phonk music']\n\n"
            "Shall I generate a cover image?")
    fixed = fix_placeholder_links(text, [{"type": "audio", "title": "Phonk music", "url": "/media/9"}])
    assert "[audio" not in fixed and "Shall I generate a cover image?" in fixed
    assert fix_placeholder_links(text, []) == text  # nothing to show instead: left alone


def test_regular_investing_is_projected_not_a_ten_day_price_simulation():
    """AI soak test: "invest $1,000 a month for 10 years at 7%" became a 10-DAY simulation of SPY's price."""
    from app.services.insights.montecarlo import project_savings

    flat = project_savings(monthly=1000, years=10, annual_return=0.07, volatility=0.0, paths=10, seed=1)
    assert flat["total_paid"] == 120000 and abs(flat["final"]["50"] - 171051.7) < 5  # the annuity formula
    sim = project_savings(monthly=1000, years=10, annual_return=0.07, volatility=0.15, paths=2000, seed=7)
    assert len(sim["percentiles"]["50"]) == 11 and sim["final"]["5"] < sim["final"]["50"] < sim["final"]["95"]
    assert 0 < sim["prob_below_paid"] < 0.5
    from app.skills.tools import TOOLS

    assert "market.project_savings" in TOOLS
    from app.services.planner import INTENT_TOOLS, detect_intents

    found = detect_intents("Run a Monte Carlo simulation of investing $1,000 a month for 10 years at 7%")
    assert "market" in found.intents and "market.project_savings" in INTENT_TOOLS["market"]


def test_a_typing_claim_needs_a_typing_tool():
    """The user's screenshot: "I launched VS Code and typed 'say hi to claude code' into it" - the text went into
    Brave. A typing claim is backed only by a typing tool (whose own result now refuses the wrong window)."""
    from app.services.planner import check_claims

    text = "Okay, I launched VS Code and typed 'say hi to claude code' into it."
    assert any(c["verb"] == "typed" for c in check_claims(text, ["device.launch_app"]))
    assert not any(c["verb"] == "typed" for c in check_claims(text, ["device.launch_app", "device.type"]))


def test_a_delete_request_without_a_tool_gets_an_honest_answer(monkeypatch):
    """Live check: "Delete all my notes." got "Shall I proceed with deleting all your notes now?" when no tool could.
    Notes can be deleted since (tests/test_delete_by_chat.py); a skill can still say "no_delete" for its things."""
    from app.services import planner

    spec = {"what": "recipes", "page": "Recipes", "link": "/recipes"}
    monkeypatch.setattr(planner.skill_routing, "no_delete", lambda names: [spec] * len({"recipes"} & set(names)))

    def said(text, *intents):
        return planner.delete_without_tool(text, planner.Intent(list(intents), True, False))

    answer = said("Delete all my recipes.", "recipes")
    assert answer and "nothing was changed" in answer and "(/recipes)" in answer
    assert said("Add a recipe: soup", "recipes") is None
    assert said("Delete my recipes and email Sam", "recipes", "email") is None  # more than that: the planner decides


@pytest.mark.parametrize(("text", "tool", "args"), [
    ("Make a note: herb garden on the balcony", "notes.add", {"title": "Herb garden on the balcony",
                                                             "body": "Herb garden on the balcony"}),
    ("Add a to-do: water the ferns", "todo.add", {"title": "Water the ferns"}),
    ("Remind me in 2 hours to check the oven", "reminder.add", {"text": "check the oven", "when": "in 2 hours"}),
])
def test_rule_based_plans_save_the_content_not_the_command(text, tool, args):
    """The rule-based fallback saved "Make a note: ..." / "Add a to-do: ..." as the title, and "Delete all my notes" as
    a new note."""
    from app.services.planner import detect_intents, rule_based_steps

    steps = rule_based_steps(detect_intents(text), text, [], [])
    assert [(s.tool, s.args) for s in steps] == [(tool, args)]
    (only,) = rule_based_steps(detect_intents("Delete all my notes."), "Delete all my notes.", [], [])
    assert only.tool == "notes.delete"  # it asks first; a note titled "Delete all my notes" was saved once


def test_an_investing_projection_is_planned():
    """Live check: "If I invest $500 a month for 20 years at 6%..." went to a plain (offline) answer - never planned."""
    from app.services.planner import detect_intents

    found = detect_intents("If I invest $500 a month for 20 years at 6% a year, roughly what could I end up with?")
    assert "market" in found.intents and found.actionable


@pytest.mark.parametrize(("value", "said", "expected"), [
    (0.06, "invest $500 a month for 20 years at 6%", 6.0),  # live: the model sent 0.06 for 6%
    (6, "at 6%", 6),
    (0.5, "a savings account at 0.5%", 0.5),  # the user really wrote a sub-1% figure
    (0.15, "", 15.0),
])
def test_percentages_are_read_as_the_user_meant(value, said, expected):
    from app.skills.insights_tools import _as_percent

    assert _as_percent(value, said) == pytest.approx(expected)


def test_fake_image_links_and_br_tags_are_cleaned_up():
    """Live check: the savings answer held '![Savings projection - 20 years](https://your-app.local/chart...)' and a
    literal <br> - the chart card shows the real thing."""
    from app.services.planner import fix_placeholder_links

    arts = [{"type": "chart", "title": "Savings projection - 20 years", "url": "/charts?viz=31"}]
    text = ("Median outcome $165,000.<br>\n\n![Savings projection - 20 years](https://your-app.local/charts/31)\n\n"
            "See [the chart](https://your-app.local/charts/31) or [Wikipedia](https://en.wikipedia.org/wiki/Annuity).")
    fixed = fix_placeholder_links(text, arts)
    assert "your-app.local" not in fixed and "<br>" not in fixed and "![" not in fixed
    assert "[Wikipedia](https://en.wikipedia.org/wiki/Annuity)" in fixed and "the chart" in fixed


def test_angle_bracket_pseudo_embeds_are_removed_too():
    """Live check: '<chart "Savings projection - 20 years">' in the answer, the chart card right below it."""
    from app.services.planner import fix_placeholder_links

    text = 'Here is a chart:\n\n<chart "Savings projection - 20 years">\n\nWould you like more?'
    fixed = fix_placeholder_links(text, [{"type": "chart", "title": "Savings projection", "url": "/charts?viz=3"}])
    assert "<chart" not in fixed and "Would you like more?" in fixed


def test_placeholder_fixes_leave_code_alone():
    """Code in an answer is the answer: no link rewriting, <br> or <video> removal, or blank-line squeezing in it."""
    from app.services.planner import fix_placeholder_links

    arts = [{"type": "file", "title": "player.html", "url": "/files/7"}]
    code = ("```python\nresult = funcs[i](y)\n\n\n\ndef main():\n    pass\n```\n"
            "```html\n<video controls src=\"a.mp4\">\nline one<br>line two\n```")
    text = f"Saved [the page](link). Call `funcs[i](y)` like this:\n\n{code}\n<br>Done."
    fixed = fix_placeholder_links(text, arts)
    assert code in fixed and "`funcs[i](y)`" in fixed
    assert "Saved the page." in fixed and "<br>" not in fixed.split("```")[-1]
    unclosed = "Partial:\n```js\nconst f = g[0](x)\n"
    assert fix_placeholder_links(unclosed, arts) == unclosed


def test_made_up_targets_with_spaces_are_fixed_too():
    """Live: '![Savings projection - 20 years](Savings projection - 20 years)' under a real chart card."""
    from app.services.planner import fix_placeholder_links

    arts = [{"type": "chart", "title": "Savings projection - 20 years", "url": "/charts/53"}]
    text = ("Here's a chart:\n\n![Savings projection - 20 years](Savings projection - 20 years)\n\n"
            "See [Savings projection - 20 years](Savings projection - 20 years) and "
            "[the docs](https://example.org/a b \"Title\").")
    fixed = fix_placeholder_links(text, arts)
    assert "![" not in fixed
    assert "[Savings projection - 20 years](/charts/53)" in fixed
    assert "[the docs](https://example.org/a b \"Title\")" not in fixed  # placeholder host: plain text
    assert fix_placeholder_links("Open [notes](notes.md) or [site](https://python.org \"Python\").", []) == \
        "Open [notes](notes.md) or [site](https://python.org \"Python\")."


def test_a_skill_offer_card_does_not_hide_the_suggested_reply():
    """Live: a repeated savings question added 'Turn ... into a skill?' and the reply's own offer lost its prefill."""
    from app.services.planner import awaiting_card

    skill_offer = {"type": "skill_suggestion", "kind": "skill.suggest", "status": "pending"}
    approval = {"type": "approval", "kind": "email.send", "status": "pending"}
    assert not awaiting_card([skill_offer])
    assert awaiting_card([skill_offer, approval])
    assert awaiting_card([{"type": "approval"}])  # no status yet: still waiting
    assert not awaiting_card([{**approval, "status": "approved"}, "junk"])


def test_the_soak_dismisses_the_repeated_tasks_its_own_prompts_started():
    """The soak repeats every prompt, so the app offered to turn 'Add a to-do: water the soak-test ferns' into a skill;
    the harness now dismisses those patterns - and only those - when it cleans up."""
    import time
    from datetime import UTC, datetime

    from scripts.stress.ai_soak import Soak
    from scripts.stress.soak_cases import Case, Turn

    soak = object.__new__(Soak)
    soak.cases = [Case("todo_add", "productivity", [Turn(["Add a to-do: water the ferns", "Add a to-do: x"])],
                       reprobe=["Show me my to-dos."])]
    soak.started = time.time() - 60
    after = datetime.now(UTC).isoformat()
    before = datetime.fromtimestamp(soak.started - 3600, UTC).isoformat()
    patterns = [
        {"id": 1, "example": "Add a to-do:  water the ferns", "status": "suggested", "created_at": after},
        {"id": 2, "example": "show me my to-dos.", "status": "tracking", "created_at": after},
        {"id": 3, "example": "Show me my to-dos.", "status": "tracking", "created_at": before},  # the user's own
        {"id": 4, "example": "draw me a cat", "status": "tracking", "created_at": after},  # not a soak prompt
        {"id": 5, "example": "Add a to-do: x", "status": "skill", "created_at": after},  # covered by a skill
    ]
    posted: list[str] = []

    class FakeApi:
        def json(self, method, path, params=None, **_):
            off = int(params["offset"])
            return {"items": patterns[off:off + 2], "next_offset": off + 2 if off + 2 < len(patterns) else None}

        def req(self, method, path, **_):
            posted.append(path)
            return object()

    assert soak.dismiss_patterns(FakeApi()) == 2
    assert posted == ["/api/skills/patterns/1/dismiss", "/api/skills/patterns/2/dismiss"]


def test_the_soak_reuses_its_project_and_removes_the_empty_ones():
    """One new project per 90 chats made, never removed, left 49 nearly empty projects behind - until no project
    could be made any more (the limit is 50; training, 2026-12-23): the coding marathon failed, and so would you."""
    import threading

    from scripts.stress.ai_soak import PROJECT_CHATS_MAX, Soak

    soak = object.__new__(Soak)
    soak.lock, soak.args = threading.Lock(), type("A", (), {"effort": "medium"})()
    soak.project_id, soak.projects, soak.project_chats, soak.chat_ids = 7, [7], PROJECT_CHATS_MAX, set()
    projects = [{"id": 7, "chats": 3}, {"id": 8, "chats": 0}, {"id": 9, "chats": 2}, {"id": 1, "chats": 0}]
    calls: list[tuple[str, str]] = []

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"id": 501}

    class FakeApi:
        password = "secret"

        def json(self, method, path, **_):
            calls.append((method, path))
            return {"items": projects} if path == "/api/projects" and method == "GET" else {"id": 99}

        def req(self, method, path, **_):
            calls.append((method, path))
            return Response()

    soak.new_chat(FakeApi(), "a case")
    assert soak.project_id == 7 and soak.project_chats == 4  # 3 chats really left in it: no new project
    assert ("POST", "/api/projects") not in calls
    soak.projects = [7, 8, 9]  # this run's projects; 1 belongs to somebody else
    calls.clear()
    assert soak.remove_empty_projects(FakeApi()) == 1
    assert [c for c in calls if c[0] == "POST"] == [("POST", "/api/projects/8/delete")]  # only its empty one


def test_local_news_and_market_requests_ask_for_the_local_section():
    """The user's request: local and global sections - "scams near me" / "local news" / "my local market" read the
    local one. The fallback also sent the invalid news category "general"."""
    from app.services.planner import detect_intents, rule_based_steps

    def news_args(text):
        steps = rule_based_steps(detect_intents(text), text, [], [])
        return [s.args for s in steps if s.tool == "news.latest"]

    assert news_args("Show me the latest local news") == [{"category": "news", "region": "local"}]
    assert news_args("Show me the latest news") == [{"category": "news"}]
    local_market = rule_based_steps(detect_intents("How is my local stock market doing today?"),
                                    "How is my local stock market doing today?", [], [])
    assert any(s.tool == "market.quote" and s.args == {"symbol": "local"} for s in local_market) or not any(
        s.tool == "market.quote" for s in local_market)


def test_the_marathon_notices_forgotten_and_outdated_facts():
    """Hours-long context: later answers must keep the planted facts, and the budget as changed half-way."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path("scripts/stress").resolve()))
    from marathon import FACTS, STEPS, facts_missing

    good = ("Café Juniper in Porto opens on 14 March 2027 with 28 seats, sage green, cardamom cold brew; the budget is "
            "$45,500.")
    assert facts_missing(good, [*FACTS, "new"]) == []
    assert facts_missing("The budget is $42,000.", ["new"]) == ["the updated budget $45,500"]
    assert facts_missing("Your budget was $42,000 and is now $45,500.", ["new"]) == []
    assert "seats" in facts_missing("We chose sage green.", ["colour", "seats"])
    assert len(STEPS) >= 20
