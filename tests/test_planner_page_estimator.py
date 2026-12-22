"""Cost estimator: clarifying questions first, answers -> priced low/likely/high ranges with sources (totals computed
here), force mode, receipts -> spreadsheet (all-or-nothing), helpers, the cost-estimator skill with chat grants."""

from __future__ import annotations

import asyncio
import io
import uuid

import pytest

from tests.conftest import api_headers, drain_jobs

UNDERSTAND_Q = {
    "understood": False,
    "drawing_type": "machined part",
    "title": "Bracket assembly",
    "summary": "An L-bracket with two bolts.",
    "components": [
        {
            "name": "L-bracket",
            "quantity": 1,
            "material": "",
            "dimensions": "120x80x6 mm",
            "process": "CNC machining",
            "notes": "",
        }
    ],
    "questions": ["Which material is the bracket made of?", "What surface finish is required?"],
    "done": True,
}
UNDERSTAND_OK = {
    "understood": True,
    "drawing_type": "machined part",
    "title": "Bracket assembly",
    "summary": "An aluminium L-bracket with two M8 bolts.",
    "components": [
        {
            "name": "L-bracket",
            "quantity": 1,
            "material": "aluminium 6061",
            "dimensions": "120x80x6 mm",
            "process": "CNC machining",
            "notes": "anodised",
        },
        {
            "name": "M8 bolt",
            "quantity": "2 pcs",
            "material": "stainless steel",
            "dimensions": "M8x30",
            "process": "purchased",
            "notes": "",
        },
    ],
    "questions": [],
    "done": True,
}
ESTIMATE = {
    "currency": "USD",
    "items": [
        {"name": "L-bracket", "low": 45, "likely": 30, "high": "80", "basis": "CNC quotes", "sources": [1, "2", 99]},
        {"name": "M8 bolt", "low": 0.5, "likely": 0.8, "high": 1.5, "basis": "hardware store", "sources": [3]},
        {"name": "Nothing", "low": None, "likely": "?", "high": None},
    ],
    "assumptions": ["Batch of 10"],
    "labor_note": "Includes setup.",
    "done": True,
}
SEARCH = [
    {
        "title": "CNC aluminium bracket price",
        "url": "https://cnc.example.com/bracket",
        "snippet": "Typical small brackets cost $35 - $70 each in small batches.",
    },
    {"title": "Anodising cost guide", "url": "https://finish.example.com/anodise", "snippet": "From $5 per part"},
    {"title": "M8 bolts", "url": "https://bolts.example.com/m8", "snippet": "Pack of 10 for 6.99 USD"},
]


def png(text: str = "") -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (400, 300), "white")
    d = ImageDraw.Draw(img)
    d.rectangle([60, 60, 300, 120], outline="black", width=3)
    d.text((70, 200), text or "120 x 80", fill="black")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def add_file(name: str, purpose: str = "drawing") -> int:
    from app.db.session import get_sessionmaker
    from app.services.insights import files_io

    async def run():
        async with get_sessionmaker()() as db:
            return (await files_io.save_upload(db, name, png(name), purpose)).id

    return asyncio.run(run())


class Script:
    """LLM double that answers by schema (understanding / estimate / receipt)."""

    def __init__(self, monkeypatch, understand=None, estimate=None, receipts=None):
        from app.services import llm_router

        self.understand = list(understand or [])
        self.estimate = estimate
        self.receipts = list(receipts or [])
        self.calls: list[tuple[str, list]] = []
        outer = self

        async def fake_json(
            router, messages, *, schema=None, route="general", effort="medium", retries=1, max_tokens=None, log=None
        ):
            props = (schema or {}).get("properties", {})
            if "understood" in props:
                outer.calls.append(("understand", list(messages)))
                return outer.understand.pop(0) if len(outer.understand) > 1 else outer.understand[0]
            if "merchant" in props:
                outer.calls.append(("receipt", list(messages)))
                return outer.receipts.pop(0)
            outer.calls.append(("estimate", list(messages)))
            return outer.estimate

        monkeypatch.setattr(llm_router.LLMRouter, "json", fake_json)


@pytest.fixture
def offline(monkeypatch):
    from app.services.insights import net, ocr

    async def search(query, *, limit=6, tool_ctx=None):
        return [dict(s) for s in SEARCH]

    async def read(image):
        return [
            {"text": "120", "conf": 0.9, "box": [0.1, 0.1, 0.2, 0.15]},
            {"text": "M8 x 30", "conf": 0.9, "box": [0.5, 0.5, 0.7, 0.55]},
        ]

    monkeypatch.setattr(net, "web_search", search)
    monkeypatch.setattr(ocr, "read", read)


def run_job(client, url, body) -> dict:
    r = client.post(url, json=body, headers=api_headers(client))
    assert r.status_code == 200, r.text
    drain_jobs()
    return client.get(f"/api/jobs/{r.json()['job_id']}", headers=api_headers(client)).json()


def test_questions_then_answers_then_estimate(auth_client, offline, monkeypatch):
    script = Script(monkeypatch, understand=[UNDERSTAND_Q, UNDERSTAND_OK], estimate=ESTIMATE)
    fid = add_file(f"bracket-{uuid.uuid4().hex[:6]}.png")
    job = run_job(auth_client, "/api/estimates", {"file_id": fid, "currency": "usd", "quantity": 10})
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert res["status"] == "needs_clarification" and len(res["questions"]) == 2
    assert [c[0] for c in script.calls] == ["understand"]  # no pricing before the questions are answered
    first_msg = script.calls[0][1][1]["content"]
    assert first_msg[1]["type"] == "image_url" and "M8 x 30" in first_msg[0]["text"]  # vision + OCR text
    eid = res["estimate_id"]
    h = api_headers(auth_client)
    stored = auth_client.get(f"/api/plans/{eid}", headers=h).json()
    assert stored["kind"] == "estimate" and stored["plan"]["status"] == "needs_clarification"
    assert stored["url"] == f"/estimator?estimate={eid}"
    assert auth_client.post(f"/api/estimates/{eid}/answers", json={"answers": {}}, headers=h).status_code == 400
    job = run_job(
        auth_client,
        f"/api/estimates/{eid}/answers",
        {
            "answers": {
                "Which material is the bracket made of?": "Aluminium 6061",
                "What surface finish is required?": "Clear anodised",
            }
        },
    )
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert res["status"] == "ready" and res["estimate_id"] == eid and res["currency"] == "USD"
    bracket, _bolt = res["items"]
    assert (bracket["low"], bracket["likely"], bracket["high"]) == (30.0, 45.0, 80.0)  # sorted low<=likely<=high
    assert bracket["sources"] == [1, 2] and bracket["links"][0] == SEARCH[0]["url"]  # unknown source 99 dropped
    assert res["per_assembly"] == {"low": 30.5, "likely": 45.8, "high": 81.5}
    assert res["totals"] == {"low": 305.0, "likely": 458.0, "high": 815.0}  # x quantity 10, computed here
    answers_prompt = script.calls[1][1][1]["content"][0]["text"]
    assert "Aluminium 6061" in answers_prompt  # the answers reached the model
    estimate_prompt = script.calls[-1][1][1]["content"]
    assert "[1] (L-bracket) CNC aluminium bracket price" in estimate_prompt and "$35 - $70" in estimate_prompt
    viz = auth_client.get(f"/api/viz/{res['viz_id']}", headers=h).json()
    assert viz["source_kind"] == "estimate" and [d["label"] for d in viz["chart"]["charts"][0]["datasets"]] == [
        "Low",
        "Likely",
        "High",
    ]
    assert "not quotes" in viz["insight"]
    listing = auth_client.get("/api/plans?kind=estimate", headers=h).json()["items"]
    assert any(p["id"] == eid and p["totals"]["likely"] == 458.0 for p in listing)
    assert all(p["kind"] != "estimate" for p in auth_client.get("/api/plans", headers=h).json()["items"])
    page = auth_client.get("/estimator", headers={"accept": "text/html"})
    assert page.status_code == 200 and "they are not quotes" in page.text.lower()
    assert (
        auth_client.get(f"/planner/{eid}", headers={"accept": "text/html"}, follow_redirects=False).headers["location"]
        == f"/estimator?estimate={eid}"
    )


def test_force_estimate_and_failure_saves_nothing(auth_client, offline, monkeypatch):
    Script(
        monkeypatch,
        understand=[UNDERSTAND_Q],
        estimate={**ESTIMATE, "items": [{"name": "x", "low": None, "likely": None, "high": None}]},
    )
    fid = add_file(f"plate-{uuid.uuid4().hex[:6]}.png")
    job = run_job(auth_client, "/api/estimates", {"file_id": fid})
    eid = job["result"]["estimate_id"]
    job = run_job(auth_client, f"/api/estimates/{eid}/answers", {"answers": {}, "force": True})
    assert job["status"] == "failed" and "no usable cost figures" in job["error"]
    plan = auth_client.get(f"/api/plans/{eid}", headers=api_headers(auth_client)).json()
    assert plan["plan"]["status"] == "needs_clarification"  # unchanged: nothing was saved


def test_receipts_to_sheet_all_or_nothing(auth_client, offline, monkeypatch):
    from openpyxl import load_workbook
    from sqlalchemy import func, select

    from app.db.session import get_sessionmaker
    from app.models.files import WorkspaceFile
    from app.services import workspace

    r1 = add_file(f"receipt-a-{uuid.uuid4().hex[:6]}.png", "receipt")
    r2 = add_file(f"receipt-b-{uuid.uuid4().hex[:6]}.png", "receipt")
    good = [
        {
            "merchant": "Cafe Uno",
            "date": "12/11/2026",
            "currency": "eur",
            "items": [
                {"description": "Coffee", "quantity": 2, "unit_price": 2.5, "total": None},
                {"description": "Croissant", "quantity": 1, "unit_price": "3,00", "total": 3},
            ],
            "subtotal": 8,
            "tax": 0.64,
            "tip": None,
            "total": "8.64",
            "payment_method": "card",
            "category": "Dining",
            "done": True,
        },
        {
            "merchant": "Fuel Stop",
            "date": "2026-12-12",
            "currency": "EUR",
            "items": [],
            "subtotal": None,
            "tax": None,
            "total": 52.1,
            "category": "fuel",
            "done": True,
        },
    ]

    async def count_files():
        async with get_sessionmaker()() as db:
            return (await db.execute(select(func.count()).select_from(WorkspaceFile))).scalar_one()

    before = asyncio.run(count_files())
    Script(monkeypatch, receipts=[good[0], {**good[1], "done": False}])
    job = run_job(auth_client, "/api/receipts/sheet", {"file_ids": [r1, r2]})
    assert job["status"] == "failed" and "done=true" in job["error"]
    assert asyncio.run(count_files()) == before  # all-or-nothing: no spreadsheet

    Script(monkeypatch, receipts=[good[0], {**good[1], "total": None}])
    job = run_job(auth_client, "/api/receipts/sheet", {"file_ids": [r1, r2]})
    assert job["status"] == "failed" and "total could not be read" in job["error"]
    assert asyncio.run(count_files()) == before

    Script(monkeypatch, receipts=list(good))
    job = run_job(auth_client, "/api/receipts/sheet", {"file_ids": [r1, r2, r1]})
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert res["receipts"] == 2 and res["total"] == 60.74 and asyncio.run(count_files()) == before + 1
    assert res["rows"][0] == {
        "date": "2026-11-12",
        "merchant": "Cafe Uno",
        "category": "dining",
        "total": 8.64,
        "currency": "EUR",
    }
    path = workspace.resolve(res["path"])
    wb = load_workbook(path)
    assert wb.sheetnames == ["Receipts", "Items", "Summary"]
    rows = list(wb["Receipts"].iter_rows(values_only=True))
    assert rows[1][2] == "Cafe Uno" and rows[1][9] == 8.64 and rows[3][9] == "=SUM(J2:J3)"
    items = list(wb["Items"].iter_rows(values_only=True))
    assert items[1][3] == "Coffee" and items[1][6] == 5.0  # line total computed from quantity x unit price
    dl = auth_client.get(res["file"]["download_url"], headers=api_headers(auth_client))
    assert dl.status_code == 200 and dl.content[:2] == b"PK"
    assert (
        auth_client.post("/api/receipts/sheet", json={"file_ids": []}, headers=api_headers(auth_client)).status_code
        == 422
    )


def test_helpers():
    from app.services.insights.costs import clean_estimate_items, extract_prices, parse_date

    assert extract_prices("Brackets cost $35 - $70; bolts 6.99 USD, or EUR 4.50") == [
        "$35 - $70",
        "6.99 USD",
        "EUR 4.50",
    ]
    items = clean_estimate_items([{"name": "a", "low": "10", "likely": 5, "high": None, "sources": []}], [])
    assert (items[0]["low"], items[0]["likely"], items[0]["high"]) == (5.0, 7.5, 10.0)
    assert parse_date("Dec 3, 2026") == "2026-12-03" and parse_date("31.12.2026") == "2026-12-31"
    assert parse_date("not a date") is None and parse_date("1899-01-01") is None


def test_cost_estimator_skill_uses_granted_drawing(client, offline, monkeypatch):
    from app.db.session import get_sessionmaker
    from app.models.chat import Chat
    from app.skills.handlers.cost_estimator import run_cost_estimator
    from app.skills.registry import get_handler
    from app.skills.tools import ToolContext

    Script(monkeypatch, understand=[UNDERSTAND_OK], estimate=ESTIMATE)
    fid = add_file(f"granted-{uuid.uuid4().hex[:6]}.png")

    async def chat_with(ids):
        async with get_sessionmaker()() as db:
            chat = Chat(title="estimate", granted_file_ids=ids)
            db.add(chat)
            await db.commit()
            return chat.id

    assert get_handler("cost-estimator") is run_cost_estimator
    none = asyncio.run(run_cost_estimator(ToolContext(chat_id=asyncio.run(chat_with([]))), {"request": "price this"}))
    assert none["ok"] is False and none["needs"] == "file"
    res = asyncio.run(
        run_cost_estimator(
            ToolContext(chat_id=asyncio.run(chat_with([fid])), user_id=1),
            {"request": "how much would this drawing cost to make?"},
        )
    )
    assert res["ok"] and res["status"] == "ready" and res["totals"]["likely"] == 45.8
    assert res["artifacts"][0]["url"].startswith("/estimator?estimate=") and "disclaimer" in res
