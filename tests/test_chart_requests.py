"""A chart of figures in the message, and savings with the figures in it, need no planning by the model. It had answered
"I lack the ability to generate charts", and simulated a share price for a savings plan (training, 2026-12-20)."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_security_gates.py

from __future__ import annotations

import copy

import pytest

from app.services.chart_requests import chart_steps
from tests.conftest import drain_jobs
from tests.test_planner_flow import assistants, new_chat, plan, send, step
from tests.test_security_gates import llm, rec  # noqa: F401


@pytest.mark.parametrize("text,kind,title,labels,data", [
    ("Make a bar chart of these sales: Jan 10, Feb 15, Mar 8.", "bar", "Sales", ["Jan", "Feb", "Mar"], [10, 15, 8]),
    ("Create a pie chart of: rent 50, food 30 and fun 20", "pie", "Chart", ["rent", "food", "fun"], [50, 30, 20]),
    ("Plot a line graph of my weight: 80, 79, 78.5", "line", "Weight", ["1", "2", "3"], [80, 79, 78.5]),
    ("plot my weight: 80, 79, 78", "line", "Weight", ["1", "2", "3"], [80, 79, 78]),
    ("column chart of visitors: Mon 120, Tue 95", "bar", "Visitors", ["Mon", "Tue"], [120, 95]),
])
def test_the_figures_of_the_message_become_the_chart(text, kind, title, labels, data):
    [(tool, args, _why)] = chart_steps(text)
    chart = args["chart"]
    assert tool == "viz.create" and (chart["type"], args["title"], chart["labels"]) == (kind, title, labels)
    assert chart["datasets"][0]["data"] == data


@pytest.mark.parametrize("text", ["make a chart of my sales", "what is a bar chart?", "make a pie chart: rent 50", "",
                                  "Make a bar chart of this: sales went up a lot last year"])
def test_without_figures_there_is_no_chart_to_draw(text):
    assert chart_steps(text) == []


def test_the_chart_is_made_without_a_plan(auth_client, llm, fake_llm):
    llm.plan = RuntimeError("no plan is needed")
    fake_llm.reply = "Here is your chart."
    cid = new_chat(auth_client)
    send(auth_client, cid, "Make a bar chart of these sales: Jan 10, Feb 15, Mar 8.")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert a["meta"]["tools"] == ["viz.create"] and a["meta"]["artifacts"][0]["type"] == "chart"


@pytest.mark.parametrize("text,args", [
    ("Run a Monte Carlo simulation of investing $1,000 a month for 10 years at an average 7% return.",
     {"monthly": 1000, "years": 10, "annual_return": 7}),
    ("If I save 200 euros per month for 5 years at 4.5%, what do I end up with?",
     {"monthly": 200, "years": 5, "annual_return": 4.5}),
])
def test_savings_are_projected_with_the_figures_of_the_message(auth_client, llm, rec, text, args):
    rec.install("market.project_savings", {"ok": True, "median": 159678})
    llm.plan = RuntimeError("no plan is needed")
    cid = new_chat(auth_client)
    send(auth_client, cid, text)
    drain_jobs()
    assert rec.of("market.project_savings") == [args]


def test_a_request_to_make_something_is_not_answered_with_words(auth_client, monkeypatch, fake_llm, rec):
    from app.services import llm_router

    chart = {"type": "bar", "labels": ["a", "b"], "datasets": [{"label": "x", "data": [1, 2]}]}
    asked, plans = [], [plan(mode="answer"), plan(step("s1", "viz.create", {"title": "Sales", "chart": chart}))]

    async def json_call(self, messages, **kw):
        if "planner of Elvin Ace" not in str(messages[0]["content"]):
            raise ValueError("no scripted reply")
        asked.append(str(messages[-1]["content"]))
        return copy.deepcopy(plans[min(len(asked), len(plans)) - 1])

    monkeypatch.setattr(llm_router.LLMRouter, "json", json_call)
    rec.install("viz.create", {"ok": True, "viz_id": 5})
    cid = new_chat(auth_client)
    send(auth_client, cid, "make a chart that compares apples and pears, one and two")
    drain_jobs()
    assert len(asked) == 2 and "the tools above can make it" in asked[1]
    assert assistants(auth_client, cid)[-1]["meta"]["tools"] == ["viz.create"]
    # words after all ("make up a name for my chart"): asked once more, then taken as they are
    asked.clear()
    plans[1] = plan(mode="answer")
    send(auth_client, cid, "make up a funny name for my chart")
    drain_jobs()
    assert len(asked) == 2 and not assistants(auth_client, cid)[-1]["meta"].get("tools")


def test_html_around_a_picture_is_not_shown_as_text():
    from app.services.planner import fix_placeholder_links

    said = 'Here it is:\n\n<center>\n<img src="/charts/71" alt="Monte Carlo - SPY">\n</center>\n\nNot financial advice.'
    assert fix_placeholder_links(said, []).split() == ["Here", "it", "is:", "Not", "financial", "advice."]
    code = "```html\n<center><img src='a.png'></center>\n```\nUse `<div>` here; 3 < 5 and a <b> tag."
    assert fix_placeholder_links(code, []) == code
