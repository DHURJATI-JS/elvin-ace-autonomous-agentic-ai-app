"""Planner: trip plan job with web search + fake LLM (sources, links only from sources, totals, dates, open days,
budget visualization), editing (totals + chart recomputed), checklist toggles, Markdown / office export, delete
(with its chart), study plans, validation, pagination, pages, the trip-planner skill handler."""

from __future__ import annotations

import asyncio
import uuid

import pytest

from tests.conftest import api_headers, drain_jobs

RESULTS = [
    {
        "title": "Top 20 things to do in Lisbon",
        "url": "https://travel.example.com/lisbon-top-20",
        "snippet": "Belem Tower, Jeronimos Monastery, Alfama viewpoints and tram 28.",
    },
    {
        "title": "Getting around Lisbon by metro and tram",
        "url": "https://transit.example.org/lisbon",
        "snippet": "A Viva Viagem card costs 0.50 EUR; single rides about 1.80 EUR.",
    },
    {
        "title": "Where to stay in Lisbon",
        "url": "https://stay.example.net/lisbon-areas",
        "snippet": "Baixa and Chiado are central; mid-range hotels from 110 EUR a night.",
    },
]


def trip_reply(days: int = 3, with_day: list[int] | None = None) -> dict:
    wanted = with_day or list(range(1, days + 1))
    return {
        "title": "Three days in Lisbon",
        "summary": "Hills, trams and pasteis de nata.",
        "currency": "EUR",
        "days": [
            {
                "day": d,
                "theme": f"Theme {d}",
                "items": [
                    {
                        "time": "09:00",
                        "title": f"Sight {d}",
                        "description": "Walk the old town.",
                        "location": "Alfama",
                        "cost": "12 EUR",
                        "category": "sight",
                        "source": 1,
                    },
                    {
                        "time": "13:00",
                        "title": "Lunch",
                        "description": "Local tasca.",
                        "location": "Baixa",
                        "cost": 18,
                        "category": "food",
                        "source": None,
                        "link": "https://made-up.example/fake-restaurant",
                    },
                ],
            }
            for d in wanted
        ],
        "budget": [
            {"category": "Lodging", "amount": 330, "note": "3 nights"},
            {"category": "Food", "amount": "150", "note": ""},
            {"category": "Transport", "amount": 25.5, "note": "Viva Viagem"},
            {"category": "Broken", "amount": "n/a"},
        ],
        "packing": ["Comfortable shoes", "Light jacket", "comfortable shoes"],
        "locations": [
            {"name": "Belem Tower", "description": "Manueline landmark", "source": 1},
            {"name": "Miradouro da Graca", "description": "Sunset viewpoint", "source": 99},
        ],
        "transport": ["Buy a Viva Viagem card"],
        "lodging": [{"name": "Baixa", "area": "Centre", "price_per_night": "110", "source": 3}],
        "tips": ["Wear grippy shoes on the cobbles"],
        "done": True,
    }


@pytest.fixture
def fake_search(monkeypatch):
    from app.services.insights import net

    queries: list[str] = []

    async def search(query, *, limit=6, tool_ctx=None):
        queries.append(query)
        return [dict(r) for r in RESULTS]

    monkeypatch.setattr(net, "web_search", search)
    return queries


def make_trip(client, fake_llm, **body) -> dict:
    payload = {
        "destination": "Lisbon",
        "days": 3,
        "budget": 600,
        "currency": "EUR",
        "start_date": "2027-05-03",
        "interests": ["food", "history"],
        "travelers": 2,
        **body,
    }
    r = client.post("/api/plans/trip", json=payload, headers=api_headers(client))
    assert r.status_code == 200, r.text
    drain_jobs()
    job = client.get(f"/api/jobs/{r.json()['job_id']}", headers=api_headers(client)).json()
    assert job["status"] == "succeeded", job
    return client.get(f"/api/plans/{job['result']['plan_id']}", headers=api_headers(client)).json()


def test_trip_plan_job(auth_client, fake_llm, fake_search):
    fake_llm.json_reply = trip_reply()
    plan = make_trip(auth_client, fake_llm)
    p = plan["plan"]
    assert plan["kind"] == "trip" and plan["title"] == "Three days in Lisbon" and plan["destination"] == "Lisbon"
    assert len(fake_search) == 3 and "Lisbon" in fake_search[0]
    assert [s["url"] for s in plan["sources"]] == [r["url"] for r in RESULTS]
    assert [d["date"] for d in p["days"]] == ["2027-05-03", "2027-05-04", "2027-05-05"]
    assert p["days"][0]["weekday"] == "Monday" and p["days"][0]["cost"] == 30.0
    first, lunch = p["days"][0]["items"]
    assert first["link"] == RESULTS[0]["url"] and first["source"] == 1 and first["cost"] == 12.0
    assert lunch["link"].startswith("https://duckduckgo.com/?q=")  # the invented link was not kept
    assert p["budget_total"] == 505.5 and [b["category"] for b in p["budget"]] == ["Lodging", "Food", "Transport"]
    assert p["user_budget"] == 600 and p["over_budget"] is False
    assert [c["text"] for c in p["packing"]] == ["Comfortable shoes", "Light jacket"]  # de-duplicated checklist
    assert p["locations"][0]["link"] == RESULTS[0]["url"]
    assert p["locations"][1]["link"].startswith("https://duckduckgo.com/")  # unknown source number
    assert p["lodging"][0]["price_per_night"] == 110.0 and p["missing_days"] == []
    viz = auth_client.get(f"/api/viz/{p['viz_id']}", headers=api_headers(auth_client)).json()
    assert viz["source_kind"] == "plan" and [c["id"] for c in viz["chart"]["charts"]] == ["budget", "daily"]
    prompt = fake_llm.calls[-1][1]["content"]
    assert "[1] Top 20 things to do in Lisbon" in prompt and "Budget: 600 EUR total" in prompt
    page = auth_client.get(f"/planner/{plan['id']}", headers={"accept": "text/html"})
    assert page.status_code == 200 and "Plans are AI-generated" in page.text
    md = auth_client.get(f"/api/plans/{plan['id']}/markdown", headers=api_headers(auth_client))
    assert md.status_code == 200 and md.headers["content-disposition"].startswith("attachment")
    assert (
        md.text.startswith("# Three days in Lisbon") and "## Day 1 - 2027-05-03" in md.text and "## Sources" in md.text
    )


def test_missing_days_are_marked_not_invented(auth_client, fake_llm, fake_search):
    fake_llm.json_reply = trip_reply(with_day=[1, 2])
    p = make_trip(auth_client, fake_llm, start_date=None)["plan"]
    assert len(p["days"]) == 3 and p["missing_days"] == [3]
    assert p["days"][2]["items"] == [] and "did not plan" in p["days"][2]["note"]


def test_edit_toggle_export_delete(auth_client, fake_llm, fake_search, monkeypatch):
    from app.skills import tools as registry

    fake_llm.json_reply = trip_reply()
    plan = make_trip(auth_client, fake_llm)
    pid, p = plan["id"], plan["plan"]
    h = api_headers(auth_client)
    # edit: new title, an extra paid item, a removed budget line -> totals + chart recomputed
    p["days"][0]["items"].append({"time": "20:00", "title": "Fado show", "cost": 40, "location": "Alfama"})
    p["budget"] = [b for b in p["budget"] if b["category"] != "Transport"]
    r = auth_client.patch(f"/api/plans/{pid}", json={"title": "Lisbon, edited", "plan": p}, headers=h)
    assert r.status_code == 200, r.text
    edited = r.json()
    assert edited["title"] == "Lisbon, edited" and edited["plan"]["days"][0]["cost"] == 70.0
    assert edited["plan"]["budget_total"] == 480.0 and edited["plan"]["edited_at"]
    viz = auth_client.get(f"/api/viz/{edited['viz_id']}", headers=h).json()
    assert viz["chart"]["charts"][0]["datasets"][0]["data"] == [330.0, 150.0]
    # checklist toggle alone
    packing = edited["plan"]["packing"]
    packing[0]["done"] = True
    r = auth_client.patch(f"/api/plans/{pid}", json={"plan": {"packing": packing}}, headers=api_headers(auth_client))
    assert r.json()["plan"]["packing"][0]["done"] is True and r.json()["plan"]["days"][0]["cost"] == 70.0
    assert (
        auth_client.patch(f"/api/plans/{pid}", json={"title": "  "}, headers=api_headers(auth_client)).status_code
        == 400
    )
    # export 1: the office suite converts the plan's Markdown into an editable document (faithful, no AI)
    from app.services.insights import trips

    if trips.office_service() is not None:
        r = auth_client.post(f"/api/plans/{pid}/export", json={}, headers=api_headers(auth_client))
        assert r.status_code == 200, r.text
        drain_jobs()
        job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=h).json()
        assert job["status"] == "succeeded", job
        assert job["result"]["url"] == f"/office/doc/{job['result']['file_id']}"
        assert job["result"]["artifacts"][0]["type"] == "doc"
    # export 2: no office service and no tool -> 409 (the page offers the Markdown download instead)
    monkeypatch.setattr(trips, "office_service", lambda: None)
    monkeypatch.delitem(registry.TOOLS, "office.create_document", raising=False)
    assert auth_client.post(f"/api/plans/{pid}/export", json={}, headers=api_headers(auth_client)).status_code == 409
    # export 3: only the office.create_document tool -> it gets the plan as its brief (max 4000 chars)
    got: dict = {}

    @registry.tool(
        "office.create_document",
        "test double",
        params={
            "type": "object",
            "properties": {"title": {"type": "string"}, "brief": {"type": "string", "maxLength": 4000}},
            "required": ["title", "brief"],
        },
    )
    async def fake_doc(ctx, title, brief):
        got.update(title=title, brief=brief)
        return {"ok": True, "file_id": 1, "artifacts": [{"type": "doc", "url": "/files/1/preview", "title": title}]}

    try:
        r = auth_client.post(f"/api/plans/{pid}/export", json={}, headers=api_headers(auth_client))
        assert r.status_code == 200
        drain_jobs()
        job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=h).json()
        assert job["status"] == "succeeded" and job["result"]["artifacts"][0]["type"] == "doc"
        assert got["title"] == "Lisbon, edited" and "Fado show" in got["brief"] and len(got["brief"]) <= 4000
    finally:
        registry.TOOLS.pop("office.create_document", None)
    # delete removes the plan and its budget chart
    viz_id = edited["viz_id"]
    assert auth_client.delete(f"/api/plans/{pid}", headers=api_headers(auth_client)).json()["viz_deleted"] == viz_id
    assert auth_client.get(f"/api/plans/{pid}", headers=h).status_code == 404
    assert auth_client.get(f"/api/viz/{viz_id}", headers=h).status_code == 404


def test_study_plan_and_listing(auth_client, fake_llm, fake_search):
    fake_llm.json_reply = {
        "title": "Spanish in 8 weeks",
        "summary": "45 minutes a day.",
        "sections": [
            {
                "title": "Weeks 1-2",
                "when": "Mar 1-14",
                "items": [{"title": "Pronunciation", "duration": "15 min", "description": "Shadowing", "source": 2}],
            },
            {"title": "Weeks 3-4", "items": []},
        ],
        "checklist": ["Get a notebook"],
        "milestones": [{"title": "Order food in Spanish", "when": "Week 4"}],
        "tips": ["Speak daily"],
        "done": True,
    }
    r = auth_client.post(
        "/api/plans/generic",
        json={"kind": "study", "brief": "Learn Spanish for a trip", "days": 56},
        headers=api_headers(auth_client),
    )
    assert r.status_code == 200, r.text
    drain_jobs()
    h = api_headers(auth_client)
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=h).json()
    assert job["status"] == "succeeded", job
    plan = auth_client.get(f"/api/plans/{job['result']['plan_id']}", headers=h).json()
    assert plan["kind"] == "study" and plan["plan"]["sections"][0]["items"][0]["link"] == RESULTS[1]["url"]
    assert plan["plan"]["checklist"] == [{"text": "Get a notebook", "done": False}] and plan["viz_id"] is None
    listing = auth_client.get("/api/plans?kind=study&limit=1", headers=h).json()
    assert len(listing["items"]) == 1 and "next_offset" in listing
    assert auth_client.get("/api/plans?kind=nope", headers=h).status_code == 400


@pytest.mark.parametrize(
    "body",
    [
        {"destination": "Rome", "days": 0},
        {"destination": "Rome", "days": 31},
        {"destination": "Rome", "currency": "EURO"},
        {"destination": "Rome", "start_date": "05/03/2027"},
        {"destination": "R"},
    ],
)
def test_trip_validation(auth_client, body):
    assert auth_client.post("/api/plans/trip", json=body, headers=api_headers(auth_client)).status_code == 422


def test_plan_limit_and_auth(auth_client, client, fake_llm, fake_search, monkeypatch):
    from app.core import limits

    monkeypatch.setitem(limits.LIMITS, "plans_total", 0)
    fake_llm.json_reply = trip_reply()
    r = auth_client.post(
        "/api/plans/trip",
        json={"destination": f"Oslo {uuid.uuid4().hex[:4]}", "days": 2},
        headers=api_headers(auth_client),
    )
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=api_headers(auth_client)).json()
    assert job["status"] == "failed" and "Limit reached" in job["error"]
    auth_client.cookies.clear()
    assert client.get("/api/plans", headers={"Accept": "application/json"}).status_code == 401
    assert client.get("/planner", headers={"accept": "text/html"}, follow_redirects=False).status_code in (
        302,
        303,
        307,
    )


def test_trip_request_parsing_and_handler(client, fake_llm, fake_search):
    from app.skills.handlers.trip_planner import infer_kind, parse_trip_request, run_trip_planner
    from app.skills.registry import get_handler
    from app.skills.tools import ToolContext

    parsed = parse_trip_request(
        "Plan a 5 day trip to Kyoto, Japan for 2 people with a budget of $2,500 - temples "
        "and food please, starting 2027-04-02"
    )
    assert parsed["destination"] == "Kyoto, Japan" and parsed["days"] == 5 and parsed["budget"] == 2500.0
    assert parsed["currency"] == "USD" and parsed["travelers"] == 2 and parsed["start_date"] == "2027-04-02"
    assert set(parsed["interests"]) == {"food", "temples"}
    assert parse_trip_request("a weekend in Porto under 800 euros")["days"] == 2
    assert infer_kind("make me a study plan for calculus") == "study" and infer_kind("plan my day") == "day"
    assert get_handler("trip-planner") is run_trip_planner
    fake_llm.json_reply = trip_reply()
    res = asyncio.run(run_trip_planner(ToolContext(user_id=1), {"request": "3 days in Lisbon under €600"}))
    assert res["ok"] and res["artifacts"][0]["type"] == "link" and res["currency"] == "EUR"
    missing = asyncio.run(run_trip_planner(ToolContext(), {"request": "plan something nice"}))
    assert missing["ok"] is False and missing["needs"] == "destination"
