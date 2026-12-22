"""Office HTTP API: auth + CSRF, pages, create/list/get/save with optimistic concurrency and the done failsafe,
rename/duplicate/delete, version history, live sync events, exports (docx/xlsx/pptx/csv/md/json), imports, conversion,
media upload/serving, hostile names (path traversal) and the built-in fallback writer."""

from __future__ import annotations

import asyncio
import copy
import io
import json
import uuid
import zipfile
from pathlib import Path

import pytest

from tests.conftest import api_headers

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "app" / "templates" / "office"


@pytest.fixture
def office(auth_client):
    """Logged-in client; a workspace left inconsistent by another test must not lock this one out."""
    from app.core.access import INTEGRITY

    INTEGRITY["blocked"] = False
    yield auth_client
    INTEGRITY["blocked"] = False


def uid() -> str:
    return uuid.uuid4().hex[:8]


def run(coro):
    return asyncio.run(coro)


def new_file(client, kind: str, title: str, **extra) -> dict:
    r = client.post("/api/office/files", json={"kind": kind, "title": title, **extra}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def get_file(client, file_id: int) -> dict:
    r = client.get(f"/api/office/files/{file_id}", headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def save(client, file_id: int, content: dict, base: int | None, **extra):
    body = {"content": content, "base_version": base, "client": "test-device", **extra}
    return client.put(f"/api/office/files/{file_id}", json=body, headers=api_headers(client))


def png_bytes(color=(124, 92, 255), size=(32, 18)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def workspace_path(rel: str) -> Path:
    from app.services import workspace as ws

    return ws.resolve(rel)


# --------------------------------------------------------------------------- auth / CSRF / pages
def test_anonymous_requests_are_refused(client):
    assert client.get("/api/office/files", headers={"Accept": "application/json"}).status_code == 401
    page = client.get("/office", headers={"accept": "text/html"}, follow_redirects=False)
    assert page.status_code in (302, 303) and "/auth/login" in page.headers["location"]
    r = client.post("/api/office/files", json={"kind": "doc", "title": "x"}, headers={"Accept": "application/json"})
    assert r.status_code in (401, 403)
    assert client.get("/api/office/media/1", headers={"Accept": "application/json"}).status_code == 401


def test_csrf_token_is_required(office):
    no_token = {"Origin": "http://testserver", "Accept": "application/json"}
    assert office.post("/api/office/files", json={"kind": "doc", "title": "x"}, headers=no_token).status_code == 403
    f = new_file(office, "doc", f"Csrf {uid()}")
    r = office.put(f"/api/office/files/{f['id']}", json={"content": {}, "base_version": 1}, headers=no_token)
    assert r.status_code == 403
    assert office.delete(f"/api/office/files/{f['id']}", headers=no_token).status_code == 403
    assert get_file(office, f["id"])["version"] == 1


@pytest.mark.parametrize(("kind", "template", "suffix"), [
    ("doc", "doc.html", ""), ("sheet", "sheet.html", ""), ("slides", "slides.html", ""),
    ("slides", "present.html", "/present"), ("doc", "present.html", "/present")])
def test_editor_pages_render(office, kind, template, suffix):
    if not (TEMPLATES / template).is_file():
        pytest.skip(f"office/{template} is built by the front-end worker")
    f = new_file(office, kind, f"Page {uid()}")
    r = office.get(f"/office/{kind}/{f['id']}{suffix}", headers={"accept": "text/html"})
    assert r.status_code == 200, r.text[:300]
    assert 'id="office-meta"' in r.text and f'data-file-id="{f["id"]}"' in r.text


def test_hub_wrong_kind_redirect_and_unknown_file(office):
    if (TEMPLATES / "hub.html").is_file():
        assert office.get("/office", headers={"accept": "text/html"}).status_code == 200
    f = new_file(office, "sheet", f"Kind {uid()}")
    r = office.get(f"/office/doc/{f['id']}", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/office/sheet/{f['id']}"
    assert office.get("/office/doc/999999", headers={"accept": "text/html"}).status_code == 404
    assert office.get("/api/office/files/999999", headers=api_headers(office)).status_code == 404


# --------------------------------------------------------------------------- create / save / versions
def test_create_get_save_conflict_force_done_and_versions(office):
    title = f"Report {uid()}"
    f = new_file(office, "doc", title, theme="classic")
    assert f["kind"] == "doc" and f["version"] == 1 and f["path"].startswith("documents/")
    assert f["path"].endswith(".edoc") and f["url"] == f"/office/doc/{f['id']}"
    assert workspace_path(f["path"]).is_file()
    data = get_file(office, f["id"])
    content = data["content"]
    assert content["type"] == "edoc" and content["title"] == title and content["theme"] == "classic"
    original = copy.deepcopy(content)
    content["blocks"].append({"id": "bnew01", "type": "paragraph", "runs": [{"t": "Hello", "b": True}]})
    r = save(office, f["id"], content, 1)
    assert r.status_code == 200 and r.json()["version"] == 2 and r.json()["unchanged"] is False
    # identical content: no new version
    r = save(office, f["id"], content, 2)
    assert r.status_code == 200 and r.json()["version"] == 2 and r.json()["unchanged"] is True
    # stale base version -> 409 with the current version
    stale = copy.deepcopy(content)
    stale["blocks"][-1]["runs"][0]["t"] = "Other device"
    r = save(office, f["id"], stale, 1)
    assert r.status_code == 409 and r.json()["version"] == 2 and r.json()["conflict"] is True
    assert "another device" in r.json()["detail"]
    # force: keep mine
    r = save(office, f["id"], stale, 1, force=True)
    assert r.status_code == 200 and r.json()["version"] == 3
    # done=false: refused, nothing saved
    refused = copy.deepcopy(stale)
    refused["blocks"][-1]["runs"][0]["t"] = "incomplete"
    r = save(office, f["id"], refused, 3, done=False)
    assert r.status_code == 422 and "done=true" in r.json()["detail"]
    # invalid content: refused with the reason
    broken = copy.deepcopy(stale)
    broken["blocks"] = "not a list"
    r = save(office, f["id"], broken, 3)
    assert r.status_code == 422 and "blocks" in r.json()["detail"]
    r = save(office, f["id"], {"type": "esheet", "title": "x", "sheets": []}, 3)
    assert r.status_code == 422
    assert get_file(office, f["id"])["version"] == 3
    on_disk = json.loads(workspace_path(get_file(office, f["id"])["path"]).read_text(encoding="utf-8"))
    assert on_disk["blocks"][-1]["runs"][0]["t"] == "Other device"
    h = api_headers(office)
    versions = office.get(f"/api/office/files/{f['id']}/versions", headers=h).json()
    assert [v["version"] for v in versions["items"]] == [3, 2, 1]
    assert all(v["has_content"] for v in versions["items"])
    v1 = office.get(f"/api/office/files/{f['id']}/versions/1", headers=h).json()
    assert v1["content"] == original
    assert office.get(f"/api/office/files/{f['id']}/versions/99", headers=h).status_code == 404


def test_new_files_of_every_kind_and_pagination(office):
    tag = uid()
    for kind, folder, ext in (("doc", "documents", "edoc"), ("sheet", "spreadsheets", "esheet"),
                              ("slides", "presentations", "eslides")):
        f = new_file(office, kind, f"Pg {tag} {kind}")
        assert f["path"] == f"{folder}/Pg {tag} {kind}.{ext}"
        content = get_file(office, f["id"])["content"]
        assert content["type"] == ext
    h = api_headers(office)
    page1 = office.get(f"/api/office/files?q=pg {tag}&limit=2", headers=h).json()
    assert len(page1["items"]) == 2 and page1["next_offset"] == 2
    page2 = office.get(f"/api/office/files?q=pg {tag}&limit=2&offset=2", headers=h).json()
    assert len(page2["items"]) == 1 and page2["next_offset"] is None
    only = office.get(f"/api/office/files?q=pg {tag}&kind=slides", headers=h).json()
    assert [i["kind"] for i in only["items"]] == ["slides"]
    assert only["items"][0]["preview"]["slides"] == 1 and only["items"][0]["present_url"].endswith("/present")
    bad = office.post("/api/office/files", json={"kind": "video", "title": "x"}, headers=h)
    assert bad.status_code == 422
    mismatch = office.post("/api/office/files", json={"kind": "doc", "title": "x", "content": {"type": "esheet"}},
                           headers=h)
    assert mismatch.status_code == 422


def test_create_with_content_rename_duplicate_delete(office):
    h = api_headers(office)
    from app.services.office import model

    deck = model.new_content("slides", "Original deck")
    deck["slides"].append(model.new_slide("title-content", title="Agenda", body=["One", "Two"]))
    title = f"Deck {uid()}"
    f = new_file(office, "slides", title, content=deck)
    data = get_file(office, f["id"])
    assert len(data["content"]["slides"]) == 2 and data["content"]["title"] == title
    old_path = f["path"]
    renamed = office.patch(f"/api/office/files/{f['id']}", json={"title": f"Renamed {title}"}, headers=h)
    assert renamed.status_code == 200, renamed.text
    info = renamed.json()
    assert info["title"] == f"Renamed {title}" and info["version"] == 2
    assert info["path"] != old_path and info["path"].endswith(f"Renamed {title}.eslides")
    assert workspace_path(info["path"]).is_file() and not workspace_path(old_path).exists()
    dup = office.post(f"/api/office/files/{f['id']}/duplicate", headers=h)
    assert dup.status_code == 200 and dup.json()["title"] == f"Renamed {title} (copy)" and dup.json()["id"] != f["id"]
    assert len(get_file(office, dup.json()["id"])["content"]["slides"]) == 2
    gone = office.delete(f"/api/office/files/{f['id']}", headers=h)
    assert gone.status_code == 200 and gone.json()["ok"] is True
    assert office.get(f"/api/office/files/{f['id']}", headers=h).status_code == 404
    assert not workspace_path(info["path"]).exists()
    listed = office.get(f"/api/office/files?q={title.lower()}", headers=h).json()["items"]
    assert [i["id"] for i in listed] == [dup.json()["id"]]


def test_every_change_is_broadcast(office, monkeypatch):
    from app.services import realtime

    events: list[tuple] = []

    async def record(user_id, event, data):
        events.append((user_id, event, data))

    monkeypatch.setattr(realtime, "emit_user", record)
    f = new_file(office, "doc", f"Sync {uid()}")
    content = get_file(office, f["id"])["content"]
    content["title"] = content["title"] + " v2"
    assert save(office, f["id"], content, 1).status_code == 200
    assert office.delete(f"/api/office/files/{f['id']}", headers=api_headers(office)).status_code == 200
    office_events = [(e[2]["action"], e[2]["id"], e[2]["data"]) for e in events
                     if e[1] == "sync" and e[2]["entity"] == "office"]
    assert [a for a, _i, _d in office_events] == ["create", "update", "delete"]
    assert all(i == f["id"] for _a, i, _d in office_events)
    update = office_events[1][2]
    assert update["version"] == 2 and update["client"] == "test-device" and update["kind"] == "doc"
    assert any(e[1] == "sync" and e[2]["entity"] == "file" for e in events)


# --------------------------------------------------------------------------- exports
def _doc_with_content(office) -> dict:
    from app.services.office import model

    doc = model.new_content("doc", "Exported report")
    doc["blocks"] += [
        {"id": "p1", "type": "paragraph", "runs": [{"t": "Revenue grew "}, {"t": "12%", "b": True}]},
        {"id": "l1", "type": "list", "ordered": False, "items": [{"runs": [{"t": "North"}], "level": 0},
                                                                   {"runs": [{"t": "South"}], "level": 0}]},
        {"id": "t1", "type": "table", "header": True,
         "rows": [[{"runs": [{"t": "Region"}]}, {"runs": [{"t": "Sales"}]}],
                  [{"runs": [{"t": "North"}]}, {"runs": [{"t": "120"}]}]]},
    ]
    return new_file(office, "doc", f"Export {uid()}", content=doc)


def test_exports_of_every_kind(office):
    import docx
    import openpyxl
    from pptx import Presentation

    h = api_headers(office)
    d = _doc_with_content(office)
    r = office.get(f"/api/office/files/{d['id']}/export?format=docx", headers=h)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "attachment" in r.headers["content-disposition"] and ".docx" in r.headers["content-disposition"]
    text = "\n".join(p.text for p in docx.Document(io.BytesIO(r.content)).paragraphs)
    assert "Revenue grew 12%" in text and "North" in text
    md = office.get(f"/api/office/files/{d['id']}/export?format=md", headers=h)
    assert md.status_code == 200 and "**12%**" in md.text and "| Region | Sales |" in md.text
    txt = office.get(f"/api/office/files/{d['id']}/export?format=txt", headers=h)
    assert "Revenue grew 12%" in txt.text
    native = office.get(f"/api/office/files/{d['id']}/export?format=json", headers=h)
    assert native.json()["type"] == "edoc"
    wrong = office.get(f"/api/office/files/{d['id']}/export?format=pptx", headers=h)
    assert wrong.status_code == 400 and "docx" in wrong.json()["detail"]

    from app.services.office import model

    book = model.new_content("sheet", "Numbers")
    book["sheets"][0]["cells"] = {"A1": {"v": "Item"}, "B1": {"v": "Cost"}, "A2": {"v": "a"}, "B2": {"v": 2},
                                  "A3": {"v": "b"}, "B3": {"v": 3}, "B4": {"f": "=SUM(B2:B3)", "fmt": "currency"}}
    s = new_file(office, "sheet", f"Sheet export {uid()}", content=book)
    x = office.get(f"/api/office/files/{s['id']}/export?format=xlsx", headers=h)
    wb = openpyxl.load_workbook(io.BytesIO(x.content))
    assert wb.active["B4"].value == "=SUM(B2:B3)"
    csv_text = office.get(f"/api/office/files/{s['id']}/export?format=csv", headers=h).content.decode("utf-8-sig")
    assert "$5.00" in csv_text and "Item,Cost" in csv_text.splitlines()[0]

    deck = model.new_content("slides", "Deck")
    deck["slides"][0]["notes"] = "Say hello"
    p = new_file(office, "slides", f"Deck export {uid()}", content=deck)
    pp = office.get(f"/api/office/files/{p['id']}/export?format=pptx", headers=h)
    prs = Presentation(io.BytesIO(pp.content))
    assert len(prs.slides) == 1 and prs.slides[0].notes_slide.notes_text_frame.text == "Say hello"
    outline = office.get(f"/api/office/files/{p['id']}/export?format=md", headers=h)
    assert outline.status_code == 200 and outline.text.startswith("# ")
    # POST: keep the export in the workspace
    kept = office.post(f"/api/office/files/{d['id']}/export", json={"format": "docx"}, headers=h)
    assert kept.status_code == 200, kept.text
    body = kept.json()
    assert body["path"].startswith("documents/") and body["path"].endswith(".docx")
    assert workspace_path(body["path"]).is_file()
    assert zipfile.is_zipfile(workspace_path(body["path"]))


# --------------------------------------------------------------------------- imports / convert
def _docx_bytes() -> bytes:
    import docx

    d = docx.Document()
    d.add_heading("Imported memo", 1)
    d.add_paragraph("Body text from Word.")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _xlsx_bytes() -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Product", "Units"])
    ws.append(["Pen", 4])
    ws.append(["Ink", 6])
    ws["B4"] = "=SUM(B2:B3)"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _pptx_bytes() -> bytes:
    from pptx import Presentation

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    slide.shapes.title.text = "Imported deck"
    slide.notes_slide.notes_text_frame.text = "Speaker notes here"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _upload(client, url: str, name: str, data: bytes, **form):
    return client.post(url, files={"file": (name, data, "application/octet-stream")},
                       data={k: str(v) for k, v in form.items()}, headers=api_headers(client))


def test_imports_create_native_files(office):
    tag = uid()
    cases = [(f"memo-{tag}.docx", _docx_bytes(), "doc", "Body text from Word."),
             (f"stock-{tag}.xlsx", _xlsx_bytes(), "sheet", "=SUM(B2:B3)"),
             (f"prices-{tag}.csv", b"Item;Price\nTea;1,5\nCake;3\n", "sheet", "Cake"),
             (f"deck-{tag}.pptx", _pptx_bytes(), "slides", "Speaker notes here"),
             (f"notes-{tag}.md", b"# Notes\n\nSome **bold** text\n\n- one\n- two\n", "doc", "bold")]
    for name, data, kind, needle in cases:
        r = _upload(office, "/api/office/import", name, data)
        assert r.status_code == 200, (name, r.text)
        info = r.json()
        assert info["kind"] == kind and info["origin"] == "import"
        content = get_file(office, info["id"])["content"]
        assert needle in json.dumps(content, ensure_ascii=False), name
    assert _upload(office, "/api/office/import", "virus.exe", b"MZ....").status_code == 415
    assert _upload(office, "/api/office/import", "x.docx", b"not a zip").status_code == 422
    assert _upload(office, "/api/office/import", "macro.xlsm", b"PK...").status_code == 415
    assert _upload(office, "/api/office/import", f"t-{tag}.csv", b"a,b\n1,2\n", kind="slides").status_code == 415


def test_convert_returns_content_without_creating_a_file(office):
    h = api_headers(office)
    before = office.get("/api/office/files?limit=60", headers=h).json()
    r = _upload(office, "/api/office/convert", "table.csv", b"Name,Score\nAnn,3\nBob,5\n", kind="sheet")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kind"] == "sheet" and body["content"]["type"] == "esheet"
    cells = body["content"]["sheets"][0]["cells"]
    assert cells["A2"]["v"] == "Ann" and cells["B3"]["v"] == 5
    after = office.get("/api/office/files?limit=60", headers=h).json()
    assert [i["id"] for i in after["items"]] == [i["id"] for i in before["items"]]


# --------------------------------------------------------------------------- media
def test_media_upload_list_serve_and_refuse(office):
    h = api_headers(office)
    data = png_bytes()
    r = _upload(office, "/api/office/media", f"logo-{uid()}.png", data)
    assert r.status_code == 200, r.text
    media = r.json()
    assert media["url"] == f"/api/office/media/{media['id']}" and media["width"] == 32 and media["folder"] == "images"
    listed = office.get("/api/office/media?limit=100", headers=h).json()["items"]
    assert media["id"] in [m["id"] for m in listed]
    got = office.get(media["url"], headers=h)
    assert got.status_code == 200 and got.content == data and got.headers["content-type"] == "image/png"
    etag = got.headers["etag"]
    assert office.get(media["url"], headers={**h, "If-None-Match": etag}).status_code == 304
    assert _upload(office, "/api/office/media", "fake.png", b"this is not an image").status_code == 415
    assert _upload(office, "/api/office/media", "empty.png", b"").status_code == 400
    doc = new_file(office, "doc", f"Not media {uid()}")
    assert office.get(f"/api/office/media/{doc['id']}", headers=h).status_code == 404
    # an image block referencing the uploaded picture is valid content and exports with the picture
    content = get_file(office, doc["id"])["content"]
    content["blocks"].append({"id": "img1", "type": "image", "src": media["url"], "w": 320, "h": 180, "rot": 0,
                              "crop": {}, "align": "center", "caption": "Logo", "alt": "logo"})
    assert save(office, doc["id"], content, 1).status_code == 200
    import docx

    exported = office.get(f"/api/office/files/{doc['id']}/export?format=docx", headers=h)
    assert len(docx.Document(io.BytesIO(exported.content)).inline_shapes) == 1
    content["blocks"][-1]["src"] = "https://evil.example/x.png"
    assert save(office, doc["id"], content, 2).status_code == 422  # only workspace media / data: URLs


# --------------------------------------------------------------------------- hostile names
@pytest.mark.parametrize("title", ["../../evil", "con", "a/b\\c", "..", "<script>alert(1)</script>", "  ", "nul.txt",
                                   "x" * 300, "C:\\Windows\\system32"])
def test_hostile_titles_stay_inside_the_workspace(office, title):
    from app.services import workspace as ws

    r = office.post("/api/office/files", json={"kind": "doc", "title": title[:200]}, headers=api_headers(office))
    assert r.status_code == 200, r.text
    info = r.json()
    assert info["path"].startswith("documents/") and ".." not in info["path"].split("/")
    target = ws.resolve(info["path"])
    assert target.is_file() and ws.root() in target.parents
    assert target.parent == ws.root() / "documents"


def test_hostile_import_name_is_sanitised(office):
    from app.services import workspace as ws

    r = _upload(office, "/api/office/import", "..\\..\\evil.md", b"# Evil\n\ntext\n")
    assert r.status_code == 200, r.text
    target = ws.resolve(r.json()["path"])
    assert ws.root() in target.parents and target.parent.name == "documents"


def test_features_report_flux_availability(office):
    body = office.get("/api/office/features", headers=api_headers(office)).json()
    assert body["image"]["available"] is False and "FLUX" in body["image"]["reason"]
    assert "pptx" in body["export_formats"]["slides"] and "xlsx" in body["export_formats"]["sheet"]


# --------------------------------------------------------------------------- built-in fallback writer
def test_fallback_writer_roundtrip(office, monkeypatch):
    from app.services import workspace as ws
    from app.services.office import store

    monkeypatch.setattr(store, "_FORCE_FALLBACK", True)
    f = new_file(office, "sheet", f"Fallback {uid()}")
    assert f["version"] == 1 and workspace_path(f["path"]).is_file()
    content = get_file(office, f["id"])["content"]
    content["sheets"][0]["cells"]["A1"] = {"v": 42}
    r = save(office, f["id"], content, 1)
    assert r.status_code == 200 and r.json()["version"] == 2
    content["sheets"][0]["cells"]["A1"] = {"v": 43}
    stale = save(office, f["id"], content, 1)
    assert stale.status_code == 409 and stale.json()["version"] == 2
    h = api_headers(office)
    versions = office.get(f"/api/office/files/{f['id']}/versions", headers=h).json()["items"]
    assert [v["version"] for v in versions] == [2, 1]
    v1 = office.get(f"/api/office/files/{f['id']}/versions/1", headers=h).json()["content"]
    assert v1["sheets"][0]["cells"] == {}
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.files import FileVersion

    async def blobs() -> list[str]:
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(FileVersion.blob_path).where(FileVersion.file_id == f["id"])))
                        .scalars().all())

    for rel in run(blobs()):
        raw = store.blob_abs(rel).read_bytes()
        assert raw.startswith(b"ELV1") and b"esheet" not in raw  # encrypted at rest
    renamed = office.patch(f"/api/office/files/{f['id']}", json={"title": f"Moved {uid()}"}, headers=h)
    assert renamed.status_code == 200 and workspace_path(renamed.json()["path"]).is_file()
    assert ws.root() in workspace_path(renamed.json()["path"]).parents
