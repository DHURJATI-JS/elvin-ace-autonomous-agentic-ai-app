"""Charts found in images: OCR heuristic, strict JSON extraction (done=true required, all-or-nothing), table
alignment, "no chart" answers, re-plotting as a visualization, real RapidOCR smoke test."""

from __future__ import annotations

import asyncio
import io
import uuid

import pytest

from tests.conftest import api_headers, drain_jobs

OCR_LINES = [
    {"text": "Quarterly sales", "conf": 0.98, "box": [0.30, 0.02, 0.70, 0.08]},
    {"text": "40", "conf": 0.95, "box": [0.02, 0.10, 0.06, 0.14]},
    {"text": "30", "conf": 0.95, "box": [0.02, 0.30, 0.06, 0.34]},
    {"text": "20", "conf": 0.95, "box": [0.02, 0.50, 0.06, 0.54]},
    {"text": "10", "conf": 0.95, "box": [0.02, 0.70, 0.06, 0.74]},
    {"text": "Q1", "conf": 0.97, "box": [0.15, 0.92, 0.20, 0.97]},
    {"text": "Q2", "conf": 0.97, "box": [0.40, 0.92, 0.45, 0.97]},
    {"text": "Q3", "conf": 0.97, "box": [0.65, 0.92, 0.70, 0.97]},
]
GOOD = {
    "is_chart": True,
    "chart_type": "bar",
    "title": "Quarterly sales",
    "x_title": "Quarter",
    "y_title": "Units",
    "units": "k units",
    "labels": ["Q1", "Q2", "Q3"],
    "series": [{"name": "2025", "values": [12, 28.5, 37]}, {"name": "2026", "values": [15, 30]}],
    "horizontal": False,
    "stacked": False,
    "confidence": 0.82,
    "notes": "Read against the 10-unit grid.",
    "done": True,
}


def chart_png() -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (480, 320), "white")
    d = ImageDraw.Draw(img)
    for i, h in enumerate((60, 140, 190)):
        d.rectangle([90 + i * 120, 290 - h, 150 + i * 120, 290], fill=(37, 125, 224))
    d.line([60, 20, 60, 290, 460, 290], fill="black", width=2)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def add_image(name: str) -> int:
    from app.db.session import get_sessionmaker
    from app.services.insights import files_io

    async def run():
        async with get_sessionmaker()() as db:
            return (await files_io.save_upload(db, name, chart_png(), "image")).id

    return asyncio.run(run())


@pytest.fixture
def fake_ocr(monkeypatch):
    from app.services.insights import ocr

    async def read(image):
        return list(OCR_LINES)

    monkeypatch.setattr(ocr, "read", read)


def count_viz() -> int:
    from sqlalchemy import func, select

    from app.db.session import get_sessionmaker
    from app.models.insights import Visualization

    async def run():
        async with get_sessionmaker()() as db:
            return (await db.execute(select(func.count()).select_from(Visualization))).scalar_one()

    return asyncio.run(run())


def test_heuristic_detects_aligned_ticks():
    from app.services.insights.chart_image import chart_heuristic

    h = chart_heuristic(OCR_LINES)
    assert h["likely_chart"] is True and h["aligned_y_ticks"] >= 4 and h["numeric_tokens"] == 4
    prose = [{"text": "Dear John, thanks for the lovely dinner", "conf": 0.9, "box": [0.1, 0.1, 0.9, 0.15]}]
    assert chart_heuristic(prose)["likely_chart"] is False


def test_chart_from_image_job_replots_with_table(auth_client, fake_llm, fake_ocr):
    fid = add_image(f"chart-{uuid.uuid4().hex[:6]}.png")
    fake_llm.json_reply = GOOD
    h = api_headers(auth_client)
    r = auth_client.post("/api/data/chart-from-image", json={"file_id": fid}, headers=h)
    assert r.status_code == 200, r.text
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=h).json()
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert res["is_chart"] and res["chart_type"] == "bar" and res["series"] == 2 and res["points"] == 3
    assert res["table"]["columns"] == ["label", "2025", "2026"]
    assert res["table"]["rows"][2] == ["Q3", 37, None]  # the short series was aligned to the labels
    assert res["warnings"] and "aligned" in res["warnings"][0]
    viz = auth_client.get(f"/api/viz/{res['viz_id']}", headers=h).json()
    assert viz["source_kind"] == "image" and "approximate" in viz["insight"]
    chart = viz["chart"]["charts"][0]
    assert chart["type"] == "bar" and chart["labels"] == ["Q1", "Q2", "Q3"] and len(chart["datasets"]) == 2
    # the vision model got the picture and the OCR positions, labelled as data
    user_msg = fake_llm.calls[-1][1]["content"]
    assert user_msg[1]["type"] == "image_url" and user_msg[1]["image_url"]["url"].startswith("data:image/")
    assert "Q2 @(" in user_msg[0]["text"]
    # Q&A works on the re-plotted chart
    fake_llm.reply = "Q3 is highest at about 37."
    auth_client.post(
        f"/api/viz/{res['viz_id']}/questions",
        json={"question": "Which quarter is highest?"},
        headers=api_headers(auth_client),
    )
    drain_jobs()
    answers = auth_client.get(f"/api/viz/{res['viz_id']}/questions", headers=h).json()["items"]
    assert answers[0]["answer"] == "Q3 is highest at about 37."


def test_done_true_is_required(auth_client, fake_llm, fake_ocr):
    fid = add_image(f"chart-{uuid.uuid4().hex[:6]}.png")
    before = count_viz()
    fake_llm.json_reply = {**GOOD, "done": False}
    h = api_headers(auth_client)
    r = auth_client.post("/api/data/chart-from-image", json={"file_id": fid}, headers=h)
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=h).json()
    assert job["status"] == "failed" and "done=true" in job["error"]
    assert count_viz() == before  # all-or-nothing: nothing saved
    fake_llm.json_reply = {**GOOD, "series": "not a list"}
    r = auth_client.post("/api/data/chart-from-image", json={"file_id": fid}, headers=api_headers(auth_client))
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=h).json()
    assert job["status"] == "failed" and "invalid AI result" in job["error"]
    assert count_viz() == before


def test_no_chart_and_empty_values(client, fake_llm, fake_ocr):
    from app.services.insights.chart_image import chart_from_image
    from app.services.insights.common import AIResultInvalid, Reporter

    fid = add_image(f"photo-{uuid.uuid4().hex[:6]}.png")
    fake_llm.json_reply = {
        "is_chart": False,
        "chart_type": "none",
        "title": "",
        "labels": [],
        "series": [],
        "notes": "A photo of a cat.",
        "done": True,
    }
    res = asyncio.run(chart_from_image(Reporter.quiet(), fid))
    assert res["ok"] and res["is_chart"] is False and "cat" in res["reason"]
    fake_llm.json_reply = {**GOOD, "series": [{"name": "x", "values": [None, None, None]}]}
    with pytest.raises(AIResultInvalid):
        asyncio.run(chart_from_image(Reporter.quiet(), fid))


def test_chart_from_image_tool_respects_chat_grants(client, fake_llm, fake_ocr):
    from app.db.session import get_sessionmaker
    from app.models.chat import Chat
    from app.skills.tools import ToolContext, call

    fid = add_image(f"granted-{uuid.uuid4().hex[:6]}.png")

    async def make_chat(granted):
        async with get_sessionmaker()() as db:
            chat = Chat(title="img", granted_file_ids=granted)
            db.add(chat)
            await db.commit()
            return chat.id

    fake_llm.json_reply = GOOD
    denied = asyncio.run(
        call("data.chart_from_image", ToolContext(chat_id=asyncio.run(make_chat([]))), {"file_id": fid})
    )
    assert denied["ok"] is False and "granted" in denied["error"]
    ok = asyncio.run(
        call("data.chart_from_image", ToolContext(chat_id=asyncio.run(make_chat([fid])), user_id=1), {"file_id": fid})
    )
    assert ok["ok"] and ok["artifacts"][0]["type"] == "chart"


def test_real_rapidocr_reads_text(client):
    from PIL import Image, ImageDraw, ImageFont

    from app.services.insights import ocr

    available, reason = ocr.available()
    if not available:
        pytest.skip(f"RapidOCR unavailable: {reason}")
    img = Image.new("RGB", (640, 200), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 64)
    except OSError:
        font = ImageFont.load_default(size=64)
    draw.text((30, 60), "SALES 2026", fill="black", font=font)
    lines = asyncio.run(ocr.read(img))
    text = " ".join(line["text"] for line in lines).upper().replace(" ", "")
    assert "SALES" in text and "2026" in text
    assert all(0 <= v <= 1 for line in lines for v in line["box"])


def test_excel_analyst_skill_reads_chart_pictures_and_answers(client, fake_llm, fake_ocr):
    from app.db.session import get_sessionmaker
    from app.models.chat import Chat
    from app.skills.handlers.excel_analyst import run_excel_analyst
    from app.skills.tools import ToolContext

    fid = add_image(f"pic-{uuid.uuid4().hex[:6]}.png")

    async def chat_with(ids):
        async with get_sessionmaker()() as db:
            chat = Chat(title="pic", granted_file_ids=ids)
            db.add(chat)
            await db.commit()
            return chat.id

    fake_llm.json_reply = GOOD
    fake_llm.reply = "Q3 is the highest quarter."
    ctx = ToolContext(chat_id=asyncio.run(chat_with([fid])), user_id=1)
    res = asyncio.run(run_excel_analyst(ctx, {"question": "Which quarter is highest?"}))
    assert res["ok"] and res["is_chart"] and res["answer"] == "Q3 is the highest quarter."
    assert res["artifacts"][0]["type"] == "chart"
