"""NEURONYX parity of AI edits: insert_image / set_background_image ops (a FLUX picture or a workspace picture,
placed in documents, slides and sheets; all-or-nothing - pictures painted for a refused edit go to the recycle
bin), document themes / page colour ops, and spreadsheet ops that keep references to other sheets right (rows,
renames, checks)."""

from __future__ import annotations

import asyncio
import io
import uuid

import pytest

from app.services.office import ai, flux, model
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


def png_bytes(size=(64, 36), color=(30, 60, 200)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def new_file(client, kind: str, title: str, **extra) -> dict:
    r = client.post("/api/office/files", json={"kind": kind, "title": title, **extra}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def get_file(client, file_id: int) -> dict:
    r = client.get(f"/api/office/files/{file_id}", headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def job(client, job_id: str) -> dict:
    return client.get(f"/api/jobs/{job_id}", headers=api_headers(client)).json()


def ai_edit(client, file_id: int, instruction: str) -> dict:
    r = client.post(f"/api/office/files/{file_id}/ai-edit", json={"instruction": instruction},
                    headers=api_headers(client))
    assert r.status_code == 200, r.text
    drain_jobs()
    return job(client, r.json()["job_id"])


@pytest.fixture
def flux_on(monkeypatch):
    calls: list[dict] = []

    async def render(prompt, *, aspect="16:9", purpose="background", seed=None, timeout_s=900):
        calls.append({"prompt": prompt, "aspect": aspect, "purpose": purpose})
        return png_bytes((48, 64) if aspect in ("portrait", "a4") else (64, 36))

    monkeypatch.setattr(flux, "status", lambda: {"available": True, "reason": "", "state": "running"})
    monkeypatch.setattr(flux, "render", render)
    return calls


async def _deleted(ids: list[int]) -> list[bool]:
    from app.db.session import get_sessionmaker
    from app.models.files import WorkspaceFile

    async with get_sessionmaker()() as db:
        return [(await db.get(WorkspaceFile, i)).deleted for i in ids]


def upload(client, name: str, size=(40, 30)) -> dict:
    r = client.post("/api/office/media", files={"file": (name, png_bytes(size), "image/png")},
                    headers={k: v for k, v in api_headers(client).items() if k.lower() != "content-type"})
    assert r.status_code == 200, r.text
    return r.json()


# --------------------------------------------------------------------------- pure apply_edits
PIC = {"src": "/api/office/media/77", "w": 800, "h": 400}


def test_picture_ops_place_pictures_in_documents_slides_and_sheets():
    doc = model.new_content("doc", "Report")
    ops = [{"op": "insert_image", "after": doc["blocks"][0]["id"], "prompt": "a lighthouse at dusk", "caption": "Dusk"},
           {"op": "set_background_image", "image": "paper", "opacity": 0.3}, {"op": "set_theme", "theme": "arch-dark"},
           {"op": "set_background", "color": "#101820"}]
    out = ai.apply_edits("doc", doc, ops, media={0: PIC, 1: {"src": "/api/office/media/78", "w": 10, "h": 10}})
    img = out["blocks"][1]
    assert img["type"] == "image" and img["src"] == PIC["src"] and img["caption"] == "Dusk"
    assert img["w"] == 560 and img["h"] == 280 and img["alt"] == "Dusk"
    assert out["bg"] == {"color": "#101820", "image": "/api/office/media/78", "opacity": 0.3}
    assert out["theme"] == "arch-dark" and doc["blocks"][1]["type"] == "paragraph"  # the input is untouched
    removed = ai.apply_edits("doc", out, [{"op": "set_background_image", "none": True}])
    assert removed["bg"]["image"] is None

    deck = model.new_content("slides", "Deck", "minimal")
    deck["slides"].append(model.new_slide("image-right", title="Why", body=["Fast"]))
    ops = [{"op": "insert_image", "slide": 2, "image": "#77"},
           {"op": "insert_image", "slide": 1, "prompt": "fog", "position": "full"},
           {"op": "set_background_image", "prompt": "aurora sky", "dim": 0.4}]
    sky = {"src": "/api/office/media/79", "w": 16, "h": 9}
    out = ai.apply_edits("slides", deck, ops, media={0: PIC, 1: PIC, 2: sky})
    holder = next(e for e in out["slides"][1]["elements"] if e.get("role") == "image")
    assert holder["type"] == "image" and holder["src"] == PIC["src"] and holder["crop"]  # fills the placeholder
    full = out["slides"][0]["elements"][0]
    assert (full["x"], full["y"], full["w"], full["h"]) == (0, 0, 1280, 720) and full["type"] == "image"  # behind
    assert all(s["bg"] == {"image": "/api/office/media/79", "dim": 0.4} for s in out["slides"])
    model.validate("slides", out)

    book = model.new_content("sheet", "Book")
    out = ai.apply_edits("sheet", book, [{"op": "insert_image", "cell": "C4", "image": "logo", "width": 200}],
                         media={0: PIC})
    el = out["sheets"][0]["elements"][0]
    assert (el["x"], el["y"], el["w"], el["h"]) == (2 * 104 + 4, 3 * 26 + 4, 200, 100) and el["src"] == PIC["src"]


def test_picture_ops_are_all_or_nothing_and_checked_in_the_dry_run():
    doc = model.new_content("doc", "Report")
    first = doc["blocks"][0]["id"]
    with pytest.raises(ai.EditRejected, match="was not prepared"):
        ai.apply_edits("doc", doc, [{"op": "insert_image", "after": first, "prompt": "x y z"}], media={})
    with pytest.raises(ai.EditRejected, match="needs \"prompt\""):
        ai.apply_edits("doc", doc, [{"op": "insert_image", "after": first}], dry_run=True)
    with pytest.raises(ai.EditRejected, match="not both"):
        ai.apply_edits("doc", doc, [{"op": "insert_image", "after": first, "prompt": "abc", "image": "a"}],
                       dry_run=True)
    with pytest.raises(ai.EditRejected, match="FLUX image generation is not available"):
        ai.apply_edits("doc", doc, [{"op": "insert_image", "after": first, "prompt": "abc"}], dry_run=True,
                       flux_ok=False)
    five = [{"op": "insert_image", "after": "end", "prompt": f"picture {n}"} for n in range(5)]
    with pytest.raises(ai.EditRejected, match="at most 4 FLUX pictures"):
        ai.apply_edits("doc", doc, five, dry_run=True)
    with pytest.raises(ai.EditRejected, match="no background picture"):
        ai.apply_edits("doc", doc, [{"op": "set_background_image", "none": True}])
    out = ai.apply_edits("doc", doc, [{"op": "insert_image", "after": "end", "image": "workspace words"}], dry_run=True)
    assert out["blocks"][-1]["src"] == ai.DRY_PICTURE["src"]  # a dry run only validates
    assert ai.picture_aspect("doc", {"op": "set_background_image"}) == "a4"
    assert ai.picture_aspect("slides", {"op": "insert_image", "position": "left"}) == "portrait"


def test_edit_prompt_describes_pictures_and_flux_availability():
    doc = model.new_content("doc", "Report")
    with_flux = ai.edit_messages("doc", doc, "add a picture", flux_ok=True, pictures=["#3 sea.png"])[0]["content"]
    assert "insert_image" in with_flux and "set_background_image" in with_flux and '"prompt"' in with_flux
    assert "#3 sea.png" in with_flux
    without = ai.edit_messages("slides", model.new_content("slides", "D"), "add a picture", flux_ok=False)[0]["content"]
    assert "FLUX image generation is not available" in without and "<what to paint" not in without


# --------------------------------------------------------------------------- the edit job end to end
def test_ai_edit_paints_a_flux_picture_and_a_background(office, fake_llm, flux_on):
    f = new_file(office, "slides", f"Pic deck {uid()}", theme="midnight")
    fake_llm.json_reply = {"done": True, "summary": "Added pictures", "ops": [
        {"op": "insert_image", "slide": 1, "prompt": "a misty forest", "position": "right"},
        {"op": "set_background_image", "prompt": "sunset sky", "dim": 0.3}]}
    j = ai_edit(office, f["id"], "use a misty forest picture and a sunset background")
    assert j["status"] == "succeeded", j
    assert j["result"]["pictures"] == 2 and j["result"]["version"] == 2
    deck = get_file(office, f["id"])["content"]
    pic = next(e for e in deck["slides"][0]["elements"] if e["type"] == "image")
    assert pic["src"].startswith("/api/office/media/") and pic["x"] == 704.0
    assert deck["slides"][0]["bg"]["image"].startswith("/api/office/media/") and deck["slides"][0]["bg"]["dim"] == 0.3
    assert [c["purpose"] for c in flux_on[-2:]] == ["image", "background"]
    assert [c["aspect"] for c in flux_on[-2:]] == ["portrait", "16:9"]
    got = office.get(pic["src"], headers=api_headers(office))
    assert got.status_code == 200 and got.content == png_bytes((48, 64))
    assert "FLUX image generation is not available" not in str(fake_llm.calls[-1])


def test_ai_edit_uses_a_workspace_picture_by_name(office, fake_llm):
    pic = upload(office, f"harbour-{uid()}.png", size=(90, 30))
    f = new_file(office, "doc", f"Harbour {uid()}")
    fake_llm.json_reply = {"done": True, "summary": "Picture", "ops": [
        {"op": "insert_image", "after": "end", "image": pic["name"].rsplit(".", 1)[0], "width": 300}]}
    j = ai_edit(office, f["id"], "add the harbour picture at the end")
    assert j["status"] == "succeeded", j
    block = get_file(office, f["id"])["content"]["blocks"][-1]
    assert block["src"] == pic["url"] and (block["w"], block["h"]) == (300, 100)
    assert pic["name"] in str(fake_llm.calls[-1])  # the model was shown the workspace pictures


def test_ai_edit_with_a_flux_prompt_while_flux_is_off_changes_nothing(office, fake_llm):
    f = new_file(office, "doc", f"No flux {uid()}")
    fake_llm.json_reply = {"done": True, "summary": "x",
                           "ops": [{"op": "insert_image", "after": "end", "prompt": "a cat"}]}
    j = ai_edit(office, f["id"], "add a picture of a cat")
    assert j["status"] == "failed" and "FLUX" in j["error"] and "nothing was changed" in j["error"]
    assert get_file(office, f["id"])["version"] == 1


def test_ai_edit_refused_after_painting_puts_the_pictures_in_the_recycle_bin(office, fake_llm, flux_on, monkeypatch):
    from app.services.office import store

    f = new_file(office, "doc", f"Rollback {uid()}")
    fake_llm.json_reply = {"done": True, "summary": "x",
                           "ops": [{"op": "set_background_image", "prompt": "soft waves"}]}
    created: list[int] = []
    real_save = flux.save

    async def tracking_save(db, png, prompt, **kwargs):
        wf = await real_save(db, png, prompt, **kwargs)
        created.append(wf.id)
        return wf

    async def conflict(*_a, **_k):
        raise store.Conflict("changed elsewhere", version=9)

    monkeypatch.setattr(flux, "save", tracking_save)
    monkeypatch.setattr(store, "save", conflict)
    j = ai_edit(office, f["id"], "soft wave background")
    assert j["status"] == "failed" and "nothing was changed" in j["error"]
    assert len(created) == 1 and run(_deleted(created)) == [True]


def test_ai_doc_theme_and_unknown_workspace_picture(office, fake_llm):
    f = new_file(office, "doc", f"Themes {uid()}")
    fake_llm.json_reply = {"done": True, "summary": "Sunset", "ops": [{"op": "set_theme", "theme": "sunset"}]}
    assert ai_edit(office, f["id"], "use the sunset theme")["status"] == "succeeded"
    assert get_file(office, f["id"])["content"]["theme"] == "sunset"
    tag = uid()
    upload(office, f"picture-such-{uid()}.png")  # shares words with the reference below, but not all of them
    fake_llm.json_reply = {"done": True, "summary": "x", "ops": [{"op": "insert_image", "after": "end",
                                                                  "image": f"zz{tag} no such picture"}]}
    j = ai_edit(office, f["id"], "add the zz picture")
    assert j["status"] == "failed" and "No workspace picture matches" in j["error"]
    assert get_file(office, f["id"])["version"] == 2  # nothing was changed


def test_ai_edit_finds_a_workspace_picture_by_all_its_words(office, fake_llm):
    tag = uid()
    pic = upload(office, f"harbour-{tag}-sunset.png", size=(80, 40))
    upload(office, f"harbour-{tag}-noon.png", size=(80, 40))  # newer, shares "harbour" and the tag only
    f = new_file(office, "doc", f"Words {uid()}")
    fake_llm.json_reply = {"done": True, "summary": "Picture", "ops": [
        {"op": "insert_image", "after": "end", "image": f"the sunset {tag} harbour photo"}]}
    j = ai_edit(office, f["id"], "add the sunset harbour picture")
    assert j["status"] == "succeeded", j
    assert get_file(office, f["id"])["content"]["blocks"][-1]["src"] == pic["url"]


# --------------------------------------------------------------------------- spreadsheets: other sheets
def _book() -> dict:
    return {"type": "esheet", "v": 1, "title": "Shop", "active": 0, "sheets": [
        {"id": "s1", "name": "Sales", "rows": 30, "cols": 8,
         "cells": {"A1": {"v": "Q1"}, "A2": {"v": 3}, "A3": {"v": 4}}},
        {"id": "s2", "name": "Summary", "rows": 30, "cols": 8, "cells": {"A1": {"f": "=SUM(Sales!A2:A9)"}}}]}


def test_sheet_ops_keep_references_to_other_sheets_right():
    out = ai.apply_edits("sheet", _book(), [{"op": "insert_rows", "sheet": "Sales", "at": 3, "count": 2}])
    assert out["sheets"][1]["cells"]["A1"] == {"f": "=SUM(Sales!A2:A11)"}
    out = ai.apply_edits("sheet", out, [{"op": "rename_sheet", "sheet": "Sales", "name": "Sales 2026"}])
    assert out["sheets"][1]["cells"]["A1"] == {"f": "=SUM('Sales 2026'!A2:A11)"}
    out = ai.apply_edits("sheet", out, [{"op": "set_cells", "sheet": "Summary",
                                         "cells": {"A2": "=VLOOKUP(4,'Sales 2026'!A2:A11,1,FALSE)"}}])
    from app.services.office import formula

    assert formula.evaluate_book(out)[1]["A2"] == 4
    with pytest.raises(ai.EditRejected, match="does not exist"):
        ai.apply_edits("sheet", _book(), [{"op": "set_cells", "cells": {"B1": "=Nope!A1"}}])
    out = ai.apply_edits("sheet", _book(), [{"op": "delete_rows", "sheet": "Sales", "at": 2, "count": 8}])
    assert out["sheets"][1]["cells"]["A1"] == {"f": "=SUM(#REF!)"}


def test_sheet_spec_may_refer_to_its_other_sheets():
    spec = {"done": True, "title": "Shop", "sheets": [
        {"name": "Prices", "columns": ["Item", "Price"], "rows": [["pen", 2], ["ink", 5]]},
        {"name": "Order", "columns": ["Item", "Qty", "Total"],
         "rows": [["ink", 3, "=B2*VLOOKUP(A2,Prices!A2:B3,2,FALSE)"]]}]}
    assert ai.check_sheet_spec(spec) == []
    bad = {**spec, "sheets": [spec["sheets"][0], {**spec["sheets"][1], "rows": [["ink", 3, "=B2*Nope!B2"]]}]}
    assert any("does not exist" in p for p in ai.check_sheet_spec(bad))
    assert ai.check_formula("=SUM(Prices!B2:B3)", ["Prices", "Order"]) is None
    assert "VLOOKUP" in ai._functions_list()
