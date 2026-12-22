"""AI creation and editing in the office suite (fake LLM): a complete spec with done=true saves version 1; a spec
without done=true or failing the strict schema saves nothing; edit batches are all-or-nothing; the agent tools run
inline inside a job and queue otherwise; the document-creator skill routes requests; FLUX unavailable gives a clear
error while everything else keeps working; FLUX (mocked) stores backgrounds/pictures and places them."""

from __future__ import annotations

import asyncio
import copy
import io
import uuid

import pytest
from sqlalchemy import func, select

from app.services.office import ai, flux, formula, model
from tests.conftest import api_headers, drain_jobs


@pytest.fixture
def office(auth_client):
    from app.core.access import INTEGRITY

    INTEGRITY["blocked"] = False
    yield auth_client
    INTEGRITY["blocked"] = False


def uid() -> str:
    return uuid.uuid4().hex[:8]


def run(coro):
    return asyncio.run(coro)


def png_bytes(size=(64, 36)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, (30, 60, 200)).save(buf, "PNG")
    return buf.getvalue()


async def _count_files() -> int:
    from app.db.session import get_sessionmaker
    from app.models.files import WorkspaceFile

    async with get_sessionmaker()() as db:
        return int((await db.execute(select(func.count()).select_from(WorkspaceFile)
                                     .where(WorkspaceFile.deleted.is_(False)))).scalar_one())


async def _versions(file_id: int) -> list:
    from app.db.session import get_sessionmaker
    from app.models.files import FileVersion

    async with get_sessionmaker()() as db:
        return list((await db.execute(select(FileVersion).where(FileVersion.file_id == file_id)
                                      .order_by(FileVersion.version_no))).scalars().all())


def ai_create(client, **body) -> dict:
    r = client.post("/api/office/ai/create", json=body, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def job(client, job_id: str) -> dict:
    return client.get(f"/api/jobs/{job_id}", headers=api_headers(client)).json()


def get_file(client, file_id: int) -> dict:
    r = client.get(f"/api/office/files/{file_id}", headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def doc_spec(title: str) -> dict:
    return {"done": True, "title": title, "subtitle": "Prepared by Elvin", "theme": "elegant", "sections": [
        {"heading": "Overview", "level": 1, "paragraphs": ["Revenue grew **12%** in *Q3*."],
         "bullets": ["North up", "South flat"], "image_prompt": "a calm office at sunrise"},
        {"heading": "Numbers", "level": 2, "table": {"header": ["Region", "Sales"], "rows": [["North", 120]]},
         "numbered": ["Plan", "Act"], "quote": "Best quarter yet"}], "summary": "Q3 summary"}


def sheet_spec(title: str) -> dict:
    return {"done": True, "title": title, "sheets": [{
        "name": "Sales", "columns": ["Product", "Q1", "Q2", "Total"],
        "rows": [["Pens", 120, 135, "=SUM(B2:C2)"], ["Ink", 80, 95, "=SUM(B3:C3)"],
                 ["All", "=SUM(B2:B3)", "=SUM(C2:C3)", "=SUM(D2:D3)"]],
        "formats": {"B": "currency", "C": "currency", "D": "currency"}, "freeze_header": True,
        "charts": [{"type": "bar", "title": "Quarters", "range": "A1:C3", "trend": True},
                   {"type": "line", "range": "A1:C3", "series": "rows"}],
        "color_scale": "B2:C3"}]}


def slides_spec(title: str) -> dict:
    return {"done": True, "title": title, "theme": "ocean", "slides": [
        {"layout": "title", "title": title, "subtitle": "A recipe app", "notes": "Welcome everyone."},
        {"layout": "title-content", "title": "Problem", "bullets": ["Cooking is hard", "Apps are noisy"],
         "notes": "Explain the pain.", "image_prompt": "a messy kitchen", "transition": "zoom"},
        {"layout": "image-right", "title": "Solution", "bullets": ["Simple steps"], "image_prompt": "a phone",
         "notes": "Show the app."},
        {"layout": "chart", "title": "Growth", "chart": {"kind": "line", "labels": ["Q1", "Q2", "Q3"],
                                                         "series": [{"name": "Users", "data": [10, 25, 60]}]},
         "notes": "Numbers."},
        {"layout": "quote", "title": "Voices", "quote": "Finally dinner is easy", "author": "Ann", "notes": "Quote."},
        {"layout": "big-number", "title": "Retention", "stat": "87%", "caption": "after 30 days", "notes": "Wow."}]}


# --------------------------------------------------------------------------- AI create
def test_ai_create_document_saves_version_1_by_the_ai(office, fake_llm):
    title = f"AI report {uid()}"
    fake_llm.json_reply = doc_spec(title)
    started = ai_create(office, kind="doc", title=title, brief="Summarise the Q3 sales for the board")
    assert started["warnings"] == []
    drain_jobs()
    j = job(office, started["job_id"])
    assert j["status"] == "succeeded", j
    result = j["result"]
    assert result["ok"] is True and result["kind"] == "doc" and result["version"] == 1
    assert result["url"] == f"/office/doc/{result['file_id']}"
    data = get_file(office, result["file_id"])
    content = data["content"]
    assert content["theme"] == "elegant" and data["origin"] == "ai"
    types = [b["type"] for b in content["blocks"]]
    assert types[:3] == ["heading", "paragraph", "heading"] and "table" in types and "quote" in types
    bold = [r for b in content["blocks"] if b["type"] == "paragraph" for r in b["runs"] if r.get("b")]
    assert bold and bold[0]["t"] == "12%"
    versions = run(_versions(result["file_id"]))
    assert [(v.version_no, v.author) for v in versions] == [(1, "ai")]
    # the brief reached the model as DATA inside markers, the rules came first
    system, user = fake_llm.calls[-1][0]["content"], fake_llm.calls[-1][1]["content"]
    assert "DATA" in system and '"""\nSummarise the Q3 sales for the board\n"""' in user


def test_ai_create_sheet_with_formulas_and_charts(office, fake_llm):
    title = f"AI sales {uid()}"
    fake_llm.json_reply = sheet_spec(title)
    started = ai_create(office, kind="sheet", title=title, brief="Quarterly sales per product")
    drain_jobs()
    assert job(office, started["job_id"])["status"] == "succeeded"
    file_id = job(office, started["job_id"])["result"]["file_id"]
    sheet = get_file(office, file_id)["content"]["sheets"][0]
    values = formula.evaluate_sheet(sheet)
    assert values["D2"] == 255 and values["D3"] == 175 and values["D4"] == 430 and values["B4"] == 200
    assert sheet["cells"]["A1"] == {"v": "Product", "b": True} and sheet["freeze"] == 1
    assert sheet["cells"]["B2"]["fmt"] == "currency"
    assert [c["type"] for c in sheet["charts"]] == ["bar", "line"] and sheet["charts"][0]["trend"] is True
    assert sheet["cf"][0]["type"] == "scale" and sheet["cf"][0]["range"] == "B2:C3"


def test_ai_create_slides(office, fake_llm):
    title = f"AI pitch {uid()}"
    fake_llm.json_reply = slides_spec(title)
    started = ai_create(office, kind="slides", title=title, brief="Pitch deck for a recipe app", theme="dark")
    drain_jobs()
    result = job(office, started["job_id"])["result"]
    deck = get_file(office, result["file_id"])["content"]
    assert deck["theme"] == "midnight"  # the user's style word wins over the AI's choice
    assert [s["layout"] for s in deck["slides"]] == ["title", "title-content", "image-right", "chart", "quote",
                                                     "big-number"]
    assert all(s["notes"] for s in deck["slides"]) and deck["slides"][1]["transition"] == "zoom"
    texts = model.plain_text("slides", deck)
    assert "Cooking is hard" in texts and "87%" in texts and "- Ann" in texts
    chart = next(e for e in deck["slides"][3]["elements"] if e["type"] == "chart")["chart"]
    assert chart["labels"] == ["Q1", "Q2", "Q3"] and chart["series"][0]["data"] == [10, 25, 60]
    assert result["present_url"] == f"/office/slides/{result['file_id']}/present"


@pytest.mark.parametrize("done", ["missing", False, "yes", 1])
def test_spec_without_done_true_saves_nothing(office, fake_llm, done):
    title = f"Not done {uid()}"
    spec = doc_spec(title)
    if done == "missing":
        spec.pop("done")
    else:
        spec["done"] = done
    fake_llm.json_reply = spec
    before = run(_count_files())
    started = ai_create(office, kind="doc", title=title, brief="anything")
    drain_jobs()
    j = job(office, started["job_id"])
    assert j["status"] == "failed" and "done=true" in j["error"] and "nothing was saved" in j["error"]
    assert j["attempts"] == 1  # a refusal is never retried
    assert run(_count_files()) == before
    listed = office.get(f"/api/office/files?q={title.lower()}", headers=api_headers(office)).json()
    assert listed["items"] == []


@pytest.mark.parametrize(("kind", "breaker"), [
    ("doc", lambda s: s.update(sections="not a list")),
    ("doc", lambda s: s.update(extra_key=1)),
    ("slides", lambda s: s["slides"][1].update(layout="spiral")),
    ("slides", lambda s: s["slides"][3]["chart"]["series"][0].update(data=[1])),  # semantic: wrong length
    ("sheet", lambda s: s["sheets"][0]["rows"][0].__setitem__(3, "=NOPE(B2)")),  # semantic: unknown function
    ("sheet", lambda s: s["sheets"][0]["charts"][0].update(range="A1:Z99")),  # semantic: outside the data
])
def test_invalid_specs_are_rejected_after_one_repair(office, fake_llm, kind, breaker):
    title = f"Broken {uid()}"
    spec = {"doc": doc_spec, "sheet": sheet_spec, "slides": slides_spec}[kind](title)
    breaker(spec)
    fake_llm.json_reply = spec
    before = run(_count_files())
    calls = len(fake_llm.calls)
    started = ai_create(office, kind=kind, title=title, brief="anything")
    drain_jobs()
    j = job(office, started["job_id"])
    assert j["status"] == "failed" and "not valid" in j["error"] and "nothing was saved" in j["error"], j
    assert len(fake_llm.calls) - calls == 2  # the answer + one repair round
    assert run(_count_files()) == before


def test_repair_round_fixes_a_semantic_problem(monkeypatch):
    from app.services import llm_router

    good = sheet_spec("Fixed")
    bad = copy.deepcopy(good)
    bad["sheets"][0]["rows"][0][3] = "=TOTAL(B2:C2)"
    replies = [bad, good]
    seen: list[list] = []

    async def fake_json(self, messages, **kwargs):
        seen.append(list(messages))
        return copy.deepcopy(replies[len(seen) - 1])

    monkeypatch.setattr(llm_router.LLMRouter, "json", fake_json)
    spec = run(ai.generate_spec("sheet", title="Fixed", brief="sales"))
    assert spec["sheets"][0]["rows"][0][3] == "=SUM(B2:C2)" and len(seen) == 2
    assert "TOTAL" in seen[1][-1]["content"]  # the repair prompt names the problem
    replies[1] = bad
    seen.clear()
    with pytest.raises(ai.AiRejected):
        run(ai.generate_spec("sheet", title="Fixed", brief="sales"))


def test_prompts_fit_the_8k_context():
    from app.services.llm_router import get_router

    router = get_router()
    budget = router.budget("general")
    msgs = ai.create_messages("slides", title="T", brief="word " * 3000)
    used = sum(router.estimate_tokens(m["content"]) for m in msgs)
    assert used + ai.CREATE_MAX_TOKENS <= budget
    doc = model.new_content("doc", "Huge")
    doc["blocks"] += [{"id": f"p{i}", "type": "paragraph", "runs": [{"t": f"Paragraph {i} " + "text " * 60}]}
                      for i in range(3000)]
    msgs = ai.edit_messages("doc", doc, "Make it shorter")
    used = sum(router.estimate_tokens(m["content"]) for m in msgs)
    assert used + ai.EDIT_MAX_TOKENS <= budget
    assert "[p0]" in msgs[1]["content"] and "Make it shorter" in msgs[1]["content"]


# --------------------------------------------------------------------------- AI edit
def _new_doc(client, title: str) -> dict:
    r = client.post("/api/office/files", json={"kind": "doc", "title": title}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def test_ai_edit_valid_batch_creates_an_ai_version(office, fake_llm):
    f = _new_doc(office, f"Edit me {uid()}")
    blocks = get_file(office, f["id"])["content"]["blocks"]
    fake_llm.json_reply = {"done": True, "summary": "Added a conclusion", "ops": [
        {"op": "update_block", "id": blocks[1]["id"], "text": "An *updated* intro."},
        {"op": "insert_after", "id": "end", "blocks": [{"type": "heading", "text": "Conclusion", "level": 2},
                                                      {"type": "bullets", "items": ["Ship it", "Measure"]}]}]}
    r = office.post(f"/api/office/files/{f['id']}/ai-edit", json={"instruction": "add a conclusion",
                                                                  "base_version": 1}, headers=api_headers(office))
    assert r.status_code == 200, r.text
    drain_jobs()
    j = job(office, r.json()["job_id"])
    assert j["status"] == "succeeded" and j["result"]["version"] == 2 and j["result"]["ops"] == 2, j
    content = get_file(office, f["id"])["content"]
    assert model.runs_text(content["blocks"][1]["runs"]) == "An updated intro."
    assert [b["type"] for b in content["blocks"][-2:]] == ["heading", "list"]
    versions = run(_versions(f["id"]))
    assert versions[-1].author == "ai" and versions[-1].note == "AI edit: Added a conclusion"


def test_ai_edit_with_one_invalid_op_changes_nothing(office, fake_llm):
    f = _new_doc(office, f"Atomic {uid()}")
    fake_llm.json_reply = {"done": True, "summary": "x", "ops": [
        {"op": "set_title", "title": "Should not stick"}, {"op": "delete_block", "id": "no-such-block"}]}
    r = office.post(f"/api/office/files/{f['id']}/ai-edit", json={"instruction": "rename and delete"},
                    headers=api_headers(office))
    drain_jobs()
    j = job(office, r.json()["job_id"])
    assert j["status"] == "failed" and "unknown block id" in j["error"] and "nothing was changed" in j["error"]
    data = get_file(office, f["id"])
    assert data["version"] == 1 and data["content"]["title"] == f["title"]


def test_ai_edit_without_done_or_on_a_stale_version_changes_nothing(office, fake_llm):
    f = _new_doc(office, f"Stale {uid()}")
    fake_llm.json_reply = {"done": False, "summary": "x", "ops": [{"op": "set_title", "title": "Nope"}]}
    r = office.post(f"/api/office/files/{f['id']}/ai-edit", json={"instruction": "rename"},
                    headers=api_headers(office))
    drain_jobs()
    assert "done=true" in job(office, r.json()["job_id"])["error"]
    fake_llm.json_reply = {"done": True, "summary": "x", "ops": [{"op": "set_title", "title": "Nope"}]}
    r = office.post(f"/api/office/files/{f['id']}/ai-edit", json={"instruction": "rename it please",
                                                                  "base_version": 7}, headers=api_headers(office))
    assert r.status_code == 200, r.text
    drain_jobs()
    j = job(office, r.json()["job_id"])
    assert j["status"] == "failed" and "changed since" in j["error"]
    assert get_file(office, f["id"])["version"] == 1


def test_edit_batches_for_sheets_and_slides_are_atomic():
    book = ai.sheet_from_spec(sheet_spec("Book"))
    edited = ai.apply_edits("sheet", book, [
        {"op": "insert_rows", "at": 3, "count": 1},
        {"op": "set_cells", "cells": {"A3": "Paper", "B3": 10, "C3": 15, "D3": "=SUM(B3:C3)"}},
        {"op": "format", "range": "D2:D5", "bold": True},
        {"op": "add_chart", "type": "pie", "range": "A1:B4", "title": "Share"},
        {"op": "add_sheet", "name": "Notes", "rows": [["Key", "Value"], ["a", 1]]}])
    values = formula.evaluate_sheet(edited["sheets"][0])
    assert values["D5"] == 455 and values["B5"] == 210  # the total row grew to include the inserted row
    assert edited["sheets"][0]["cells"]["D5"]["b"] is True
    assert [s["name"] for s in edited["sheets"]] == ["Sales", "Notes"]
    assert book["sheets"][0]["cells"].get("A3", {}).get("v") == "Ink"  # the input is untouched
    with pytest.raises(ai.EditRejected, match="edit 2"):
        ai.apply_edits("sheet", book, [{"op": "set_cells", "cells": {"A1": "ok"}},
                                       {"op": "set_cells", "cells": {"B2": "=BOGUS(1)"}}])
    with pytest.raises(ai.EditRejected, match="unknown sheet"):
        ai.apply_edits("sheet", book, [{"op": "clear", "sheet": "Nope", "range": "A1:B2"}])
    deck, _ = ai.slides_from_spec(slides_spec("Deck"))
    out = ai.apply_edits("slides", deck, [
        {"op": "add_slide", "after": 1, "slide": {"layout": "title-content", "title": "Agenda", "bullets": ["a"]}},
        {"op": "update_slide", "slide": 3, "title": "The problem", "notes": "new notes"},
        {"op": "update_slide", "slide": 2, "layout": "section", "subtitle": "What we cover"},
        {"op": "set_theme", "theme": "neon"}, {"op": "set_transition", "transition": "push"},
        {"op": "move_slide", "from": 1, "to": 2}, {"op": "delete_slide", "slide": 7},
        {"op": "replace_text", "find": "Simple steps", "replace": "Three taps"}])
    assert [s["layout"] for s in out["slides"]][:3] == ["section", "title", "title-content"]
    assert out["theme"] == "neon" and {s["transition"] for s in out["slides"]} == {"push"}
    assert "Three taps" in model.plain_text("slides", out) and "The problem" in model.plain_text("slides", out)
    with pytest.raises(ai.EditRejected, match="no slide 99"):
        ai.apply_edits("slides", deck, [{"op": "set_theme", "theme": "paper"}, {"op": "set_notes", "slide": 99,
                                                                                "notes": "x"}])
    assert deck["theme"] == "ocean"


# --------------------------------------------------------------------------- tools + skill handler
def test_tools_run_inline_in_a_job_and_queue_outside(office, fake_llm):
    from app.skills.tools import ToolContext, call

    title = f"Tool doc {uid()}"
    fake_llm.json_reply = doc_spec(title)
    res = run(call("office.create_document", ToolContext(job_id="tool-job", user_id=1),
                   {"title": title, "brief": "A short report", "theme": "formal"}))
    assert res["ok"] is True and res["version"] == 1 and res["artifacts"][0] == {
        "type": "doc", "url": f"/office/doc/{res['file_id']}", "title": title}
    assert get_file(office, res["file_id"])["content"]["theme"] == "classic"
    queued = run(call("office.create_slides", ToolContext(user_id=1),
                      {"title": f"Queued {uid()}", "brief": "A deck about tea", "flux_backgrounds": False}))
    assert queued["ok"] is True and queued["queued"] is True
    fake_llm.json_reply = slides_spec("Queued deck")
    drain_jobs()
    j = job(office, queued["job_id"])
    assert j["status"] == "succeeded" and j["result"]["kind"] == "slides"
    rows = run(call("office.create_sheet", ToolContext(job_id="tool-job", user_id=1),
                    {"title": f"Receipts {uid()}", "rows": [["Shop", "Total"], ["Bakery", "12.50"], ["Grocer", 30],
                                                           ["Cafe", "$4"]]}))
    assert rows["ok"] is True
    sheet = get_file(office, rows["file_id"])["content"]["sheets"][0]
    assert sheet["cells"]["B2"]["v"] == 12.5 and sheet["cells"]["B4"] == {"v": 4.0, "fmt": "currency"}
    assert sheet["charts"][0]["range"] == "A1:B4" and sheet["cf"][0]["range"] == "B2:B4"
    empty = run(call("office.create_sheet", ToolContext(job_id="tool-job", user_id=1), {"title": "Nothing"}))
    assert empty["ok"] is False
    fake_llm.json_reply = {"title": "no done flag", "sections": [{"heading": "x"}]}
    refused = run(call("office.create_document", ToolContext(job_id="tool-job", user_id=1),
                       {"title": "Refused", "brief": "anything"}))
    assert refused["ok"] is False and "done=true" in refused["error"]


def test_tool_edit_needs_access_from_a_chat_and_export(office, fake_llm):
    from app.db.session import get_sessionmaker
    from app.services import file_ops
    from app.skills.tools import ToolContext, call

    f = _new_doc(office, f"Granted {uid()}")
    chat_id = office.post("/api/chats", json={"title": "office"}, headers=api_headers(office)).json()["id"]
    ctx = ToolContext(job_id="tool-job", user_id=1, chat_id=chat_id)
    fake_llm.json_reply = {"done": True, "summary": "Renamed", "ops": [{"op": "set_title", "title": "Granted!"}]}
    denied = run(call("office.edit", ctx, {"file_id": f["id"], "instruction": "rename it"}))
    assert denied["ok"] is False and denied["needs_access"] is True and "files.request_access" in denied["error"]
    assert run(call("office.export", ctx, {"file_id": f["id"], "format": "docx"}))["needs_access"] is True

    async def grant() -> None:
        async with get_sessionmaker()() as db:
            await file_ops.grant(db, chat_id, [f["id"]])

    run(grant())
    done = run(call("office.edit", ctx, {"file_id": f["id"], "instruction": "rename it"}))
    assert done["ok"] is True and done["version"] == 2 and done["summary"] == "Renamed"
    assert get_file(office, f["id"])["content"]["title"] == "Granted!"
    exported = run(call("office.export", ctx, {"file_id": f["id"], "format": "docx"}))
    assert exported["ok"] is True and exported["path"].endswith(".docx") and exported["artifacts"][0]["type"] == "file"
    wrong = run(call("office.export", ctx, {"file_id": f["id"], "format": "pptx"}))
    assert wrong["ok"] is False and "docx" in wrong["error"]
    missing = run(call("office.edit", ToolContext(job_id="tool-job", user_id=1),
                       {"file_id": 987654, "instruction": "x" * 5}))
    assert missing["ok"] is False


def test_document_creator_skill_routes_requests(office, fake_llm):
    from app.skills.handlers.document_creator import infer_kind
    from app.skills.registry import HANDLERS
    from app.skills.tools import ToolContext

    handler = HANDLERS["document-creator"]
    ctx = ToolContext(job_id="skill-job", user_id=1, skill="document-creator")
    assert infer_kind("auto", "build a pitch deck") == "slides" and infer_kind("auto", "wedding budget") == "sheet"
    assert infer_kind("document", "deck") == "doc" and infer_kind(None, "a letter to my landlord") == "doc"
    fake_llm.json_reply = slides_spec("Cats")
    deck = run(handler(ctx, {"kind": "auto", "title": f"Cats {uid()}", "brief": "make a slide deck about cats",
                             "theme": "bold", "flux_backgrounds": True}))
    assert deck["ok"] is True and deck["kind"] == "slides" and any("FLUX" in w for w in deck["warnings"])
    assert get_file(office, deck["file_id"])["content"]["theme"] == "sunset"
    calls = len(fake_llm.calls)
    sheet = run(handler(ctx, {"kind": "sheet", "title": f"Budget {uid()}", "brief": "wedding budget",
                              "rows": [["Item", "Cost"], ["Venue", 900], ["Food", 400]], "export": "xlsx"}))
    assert sheet["ok"] is True and len(fake_llm.calls) == calls  # rows need no model
    assert sheet["export"]["ok"] is True and sheet["artifacts"][-1]["title"].endswith(".xlsx")
    fake_llm.json_reply = {"done": True, "summary": "Retitled", "ops": [{"op": "set_title", "title": "Budget 2"}]}
    edit = run(handler(ToolContext(job_id="skill-job", user_id=1),
                       {"file_id": sheet["file_id"], "instruction": "retitle the budget"}))
    assert edit["ok"] is True and edit["version"] == 2
    assert run(handler(ctx, {}))["ok"] is False


# --------------------------------------------------------------------------- FLUX
def test_flux_unavailable_gives_a_clear_error_and_creation_still_works(office, fake_llm):
    h = api_headers(office)
    r = office.post("/api/office/background", json={"prompt": "soft blue waves", "aspect": "16:9"}, headers=h)
    assert r.status_code == 503 and "FLUX" in r.json()["detail"] and "unavailable" in r.json()["detail"]
    title = f"No flux {uid()}"
    fake_llm.json_reply = slides_spec(title)
    started = ai_create(office, kind="slides", title=title, brief="deck", flux_backgrounds=True)
    assert started["warnings"] and "FLUX is unavailable" in started["warnings"][0]
    drain_jobs()
    result = job(office, started["job_id"])["result"]
    deck = get_file(office, result["file_id"])["content"]
    assert all(not (s.get("bg") or {}).get("image") for s in deck["slides"])


@pytest.fixture
def flux_on(monkeypatch):
    calls: list[dict] = []

    async def render(prompt, *, aspect="16:9", purpose="background", seed=None, timeout_s=900):
        calls.append({"prompt": prompt, "aspect": aspect, "purpose": purpose})
        return png_bytes((48, 64) if aspect == "portrait" else (64, 36))

    monkeypatch.setattr(flux, "status", lambda: {"available": True, "reason": "", "state": "running"})
    monkeypatch.setattr(flux, "render", render)
    return calls


def test_flux_background_job_stores_a_picture(office, flux_on):
    h = api_headers(office)
    r = office.post("/api/office/background", json={"prompt": "soft blue waves", "aspect": "16:9"}, headers=h)
    assert r.status_code == 200, r.text
    drain_jobs()
    result = job(office, r.json()["job_id"])["result"]
    assert result["ok"] is True and result["path"].startswith("backgrounds/") and result["path"].endswith(".png")
    assert result["url"] == f"/api/office/media/{result['file_id']}" and result["width"] == 64
    got = office.get(result["url"], headers=h)
    assert got.status_code == 200 and got.content == png_bytes((64, 36))
    assert flux_on[-1]["purpose"] == "background"


def test_ai_slides_and_doc_get_flux_pictures(office, fake_llm, flux_on):
    title = f"Flux deck {uid()}"
    fake_llm.json_reply = slides_spec(title)
    started = ai_create(office, kind="slides", title=title, brief="deck", flux_backgrounds=True)
    assert started["warnings"] == []
    drain_jobs()
    result = job(office, started["job_id"])["result"]
    assert result["pictures"] == 2 and result["warnings"] == []
    deck = get_file(office, result["file_id"])["content"]
    bg = deck["slides"][1]["bg"]
    assert bg["image"].startswith("/api/office/media/") and bg["dim"] == 0.35
    image = next(e for e in deck["slides"][2]["elements"] if e.get("role") == "image")
    assert image["type"] == "image" and image["src"].startswith("/api/office/media/") and image["crop"]
    assert [c["aspect"] for c in flux_on[-2:]] == ["16:9", "portrait"]
    doc_title = f"Flux doc {uid()}"
    fake_llm.json_reply = doc_spec(doc_title)
    started = ai_create(office, kind="doc", title=doc_title, brief="report", images=True)
    drain_jobs()
    content = get_file(office, job(office, started["job_id"])["result"]["file_id"])["content"]
    images = [b for b in content["blocks"] if b["type"] == "image"]
    assert len(images) == 1 and images[0]["src"].startswith("/api/office/media/")
    heading_index = next(i for i, b in enumerate(content["blocks"]) if model.runs_text(b.get("runs")) == "Overview")
    assert content["blocks"][heading_index + 1]["type"] == "image"


def test_failed_save_removes_the_generated_pictures(office, fake_llm, flux_on, monkeypatch):
    from app.db.session import get_sessionmaker
    from app.models.files import WorkspaceFile
    from app.services.office import jobs, store

    saved_ids: list[int] = []
    real_save = flux.save

    async def tracking_save(db, png, prompt, **kwargs):
        wf = await real_save(db, png, prompt, **kwargs)
        saved_ids.append(wf.id)
        return wf

    async def refuse(*args, **kwargs):
        raise store.Rejected("simulated failure while saving")

    monkeypatch.setattr(flux, "save", tracking_save)
    monkeypatch.setattr(store, "create", refuse)
    fake_llm.json_reply = slides_spec(f"Rollback {uid()}")
    with pytest.raises(store.Rejected):
        run(jobs.create_from_brief(jobs.Reporter(None, user_id=1), kind="slides", title="Rollback",
                                   brief="deck", flux_backgrounds=True))
    assert len(saved_ids) == 2

    async def states() -> list[bool]:
        async with get_sessionmaker()() as db:
            return [(await db.get(WorkspaceFile, i)).deleted for i in saved_ids]

    assert run(states()) == [True, True]
