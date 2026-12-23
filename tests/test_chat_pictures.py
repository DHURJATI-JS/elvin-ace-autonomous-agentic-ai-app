"""Chat pictures: decoded, raster-only, size-capped, virus-scanned (fail closed), re-encoded without metadata and
stored as workspace files; the message keeps only file ids (encrypted meta); the model gets the pictures rebuilt
in memory; old messages with data URLs still work; the planner and the tools see the pictures as attachments."""
# ruff: noqa: F811  (pytest fixtures imported from tests/test_files_support.py are injected by name)

from __future__ import annotations

import asyncio
import base64
import io
import uuid

import pytest
from PIL import Image

from app.core.limits import LIMITS
from app.services import chat_pictures
from app.services import workspace as ws
from tests.conftest import api_headers, drain_jobs
from tests.test_files_support import MALWARE_MARK, _integrity_safety_net, clam, run  # noqa: F401 - fixtures

EICAR = rb"X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


def data_url(data: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def picture(size=(64, 40), color=(30, 120, 220), fmt="PNG", **save) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, fmt, **save)
    return buf.getvalue()


def noisy_png(side: int) -> bytes:
    import os

    img = Image.frombytes("RGB", (side, side), os.urandom(side * side * 3))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def eicar_clam(clam):
    """The fake scanner also flags the EICAR test string (like clamd's Eicar-Test-Signature)."""
    verdict = clam._verdict

    def flag(data: bytes):
        from app.services.clamav import ScanResult

        if EICAR in data:
            clam.scans += 1
            return ScanResult(clean=False, signature="Eicar-Test-Signature", raw="stream: Eicar-Test-Signature FOUND")
        return verdict(data)

    clam._verdict = flag
    return clam


def new_chat(client, **body) -> int:
    return client.post("/api/chats", json={"title": "pictures", **body}, headers=api_headers(client)).json()["id"]


def send(client, chat_id: int, text: str, images: list[str], **extra):
    return client.post(f"/api/chats/{chat_id}/messages", json={"content": text, "images": images, **extra},
                       headers=api_headers(client))


def messages(client, chat_id: int) -> list[dict]:
    return client.get(f"/api/chats/{chat_id}/messages", headers=api_headers(client)).json()["items"]


def file_row(file_id: int):
    from app.db.session import get_sessionmaker
    from app.models.files import WorkspaceFile

    async def get():
        async with get_sessionmaker()() as db:
            return await db.get(WorkspaceFile, file_id)

    return run(get())


def picture_files_named(fragment: str) -> list:
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.files import WorkspaceFile

    async def get():
        async with get_sessionmaker()() as db:
            stmt = select(WorkspaceFile).where(WorkspaceFile.path.contains("chat-pictures"))
            rows = (await db.execute(stmt)).scalars()
            return [r for r in rows if fragment in str((r.meta or {}).get("chat_id"))]

    return run(get())


# ------------------------------------------------------------------------------------------- refused
def test_eicar_as_a_picture_is_refused_quarantined_and_never_stored(auth_client, eicar_clam, fake_llm):
    drain_jobs()  # jobs other tests left behind
    fake_llm.calls.clear()
    cid = new_chat(auth_client)
    for payload in (EICAR, picture() + b"\n" + EICAR):  # plain EICAR, and EICAR hidden after a real PNG
        r = send(auth_client, cid, f"look at this {uuid.uuid4().hex[:6]}", [data_url(payload)])
        assert r.status_code == 422, r.text
        assert "Malware detected (Eicar-Test-Signature)" in r.json()["detail"]
    assert messages(auth_client, cid) == []  # nothing was sent, stored or handed to the model
    assert picture_files_named(str(cid)) == []
    drain_jobs()  # only others may be queued: the start of a test app registers files earlier tests left behind
    assert fake_llm.calls == [] and messages(auth_client, cid) == []
    h = api_headers(auth_client)
    records = auth_client.get("/api/files/quarantine?limit=50", headers=h).json()["items"]
    assert any(r["source"] == "chat" and r["signature"] == "Eicar-Test-Signature" for r in records)
    notes = auth_client.get("/api/notifications?limit=10", headers=h).json()["items"]
    assert any(n["title"] == "Malware blocked" for n in notes)


def test_scanner_down_fails_closed(auth_client, clam):
    clam.mode = "down"
    cid = new_chat(auth_client)
    r = send(auth_client, cid, "picture while clamd is down", [data_url(picture())])
    assert r.status_code == 503 and "virus scanner" in r.json()["detail"]
    assert messages(auth_client, cid) == []


@pytest.mark.parametrize("url,status,words", [
    ("data:image/svg+xml;base64," + base64.b64encode(b"<svg onload='alert(1)'/>").decode(), 415, "SVG"),
    ("data:image/tiff;base64," + base64.b64encode(b"II*\x00rest").decode(), 415, "refused"),
    ("data:image/png;base64," + base64.b64encode(EICAR).decode(), 415, "not a PNG, JPEG"),  # scanner off
    ("data:image/png;base64," + base64.b64encode(b"GIF89a-but-broken").decode(), 415, "decoded"),
    ("data:image/png;base64,%%%not-base64%%%", 400, "base64"),
    ("https://example.com/cat.png", 415, "base64 picture"),
])
def test_only_real_raster_pictures_pass(auth_client, url, status, words):
    cid = new_chat(auth_client)
    r = send(auth_client, cid, f"check {uuid.uuid4().hex[:6]}", [url])
    assert r.status_code == status, r.text
    assert words in r.json()["detail"]
    assert messages(auth_client, cid) == []


def test_size_caps_per_picture_per_message_and_count(auth_client, monkeypatch):
    cid = new_chat(auth_client)
    monkeypatch.setitem(LIMITS, "chat_picture_mb", 1)
    r = send(auth_client, cid, "too big", [data_url(noisy_png(700))])  # ~1.4 MB
    assert r.status_code == 413 and "larger than 1 MB" in r.json()["detail"]
    monkeypatch.setitem(LIMITS, "chat_pictures_total_mb", 1)
    medium = data_url(noisy_png(380))  # ~0.43 MB each
    r = send(auth_client, cid, "three medium ones", [medium, medium, medium])
    assert r.status_code == 413 and "together" in r.json()["detail"]
    r = send(auth_client, cid, "seven", [data_url(picture())] * (LIMITS["chat_pictures_per_message"] + 1))
    assert r.status_code == 422
    # files + pictures share the per-message attachment count
    r = send(auth_client, cid, "too many attachments", [data_url(picture())] * 2,
             attachments=list(range(1, LIMITS["attachments_per_message"])))
    assert r.status_code == 422 and "attach a folder" in r.json()["detail"]
    assert messages(auth_client, cid) == []


def test_decompression_bomb_is_refused():
    big = io.BytesIO()
    Image.new("1", (10_000, 5_000)).save(big, "PNG")  # tiny file, 50 megapixels
    with pytest.raises(chat_pictures.PictureRefused) as caught:
        chat_pictures.clean_picture(big.getvalue())
    assert caught.value.status == 413
    huge = io.BytesIO()
    Image.new("1", (12_000, 12_000)).save(huge, "PNG")  # beyond Pillow's own bomb limit too
    with pytest.raises(chat_pictures.PictureRefused):
        chat_pictures.clean_picture(huge.getvalue())


# ------------------------------------------------------------------------------------------- accepted
def test_picture_is_cleaned_stored_as_a_file_and_only_its_id_is_kept(auth_client, clam, fake_llm):
    from PIL.PngImagePlugin import PngInfo

    exif = Image.Exif()
    exif[0x013B] = "Secret Photographer"  # Artist
    exif[0x010E] = "GPS 51.5007N 0.1246W home address"  # ImageDescription
    info = PngInfo()
    info.add_text("Comment", "my home is at 12 Secret Street")
    wide = picture(size=(3000, 1000), fmt="PNG", exif=exif.tobytes(), pnginfo=info)
    cid = new_chat(auth_client)
    r = send(auth_client, cid, "what do you see here?", [data_url(wide)])
    assert r.status_code == 200, r.text
    meta = r.json()["user_message"]["meta"]
    assert "images" not in meta  # no data URL is kept in the message
    [fid] = meta["image_file_ids"]
    assert meta["attachments"] == [fid]  # listed like an attached file (planner, tools)
    row = file_row(fid)
    day = __import__("time").strftime("%Y-%m-%d")
    assert row.path.startswith(f"images/chat-pictures/{day}/picture-") and row.path.endswith(".png")
    assert row.scan_status == "clean" and row.origin == "upload" and row.version_count == 1
    assert clam.scans == 2  # what was sent, then the cleaned file through the file pipeline
    stored = ws.resolve(row.path).read_bytes()
    for secret in (b"Secret Photographer", b"Secret Street", b"51.5007N"):
        assert secret not in stored
    img = Image.open(io.BytesIO(stored))
    assert img.size == (2560, 853)  # at most 2560 px on the long side
    assert not img.getexif() and "exif" not in img.info and "Comment" not in img.info
    # granted to the chat: chart detection / receipts / estimates may open it
    chat = auth_client.get(f"/api/chats/{cid}", headers=api_headers(auth_client)).json()
    assert chat["id"] == cid
    from app.services import file_ops

    async def granted():
        from app.db.session import get_sessionmaker

        async with get_sessionmaker()() as db:
            return await file_ops.is_granted(db, cid, fid)

    assert run(granted())
    drain_jobs()


def test_message_meta_is_encrypted_at_rest(auth_client):
    from sqlalchemy import text

    from app.db.session import get_sessionmaker

    cid = new_chat(auth_client)
    r = send(auth_client, cid, "encrypted meta please", [data_url(picture())])
    mid = r.json()["user_message"]["id"]

    async def raw():
        async with get_sessionmaker()() as db:
            return (await db.execute(text("SELECT meta FROM messages WHERE id = :i"), {"i": mid})).scalar_one()

    stored = run(raw())
    assert stored.startswith("enc1:") and "image_file_ids" not in stored
    assert messages(auth_client, cid)[0]["meta"]["image_file_ids"] == r.json()["user_message"]["meta"]["image_file_ids"]
    drain_jobs()


def test_exif_orientation_is_applied_and_jpeg_stays_jpeg(auth_client):
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90° clockwise to display
    jpeg = picture(size=(80, 40), fmt="JPEG", exif=exif.tobytes())
    cid = new_chat(auth_client)
    r = send(auth_client, cid, "rotated photo", [data_url(jpeg, "image/jpeg")])
    assert r.status_code == 200, r.text
    row = file_row(r.json()["user_message"]["meta"]["image_file_ids"][0])
    assert row.path.endswith(".jpg")
    img = Image.open(io.BytesIO(ws.resolve(row.path).read_bytes()))
    assert img.size == (40, 80) and not img.getexif()
    drain_jobs()


def test_gif_webp_bmp_are_reencoded_and_the_same_picture_is_reused(auth_client):
    cid = new_chat(auth_client)
    frames = [Image.new("P", (30, 30), i) for i in (1, 2)]
    gif = io.BytesIO()
    frames[0].save(gif, "GIF", save_all=True, append_images=frames[1:])
    urls = [data_url(gif.getvalue(), "image/gif"), data_url(picture(fmt="WEBP"), "image/webp"),
            data_url(picture(fmt="BMP"), "image/bmp")]
    r = send(auth_client, cid, "three formats", urls)
    assert r.status_code == 200, r.text
    ids = r.json()["user_message"]["meta"]["image_file_ids"]
    paths = [file_row(i).path for i in ids]
    assert [p.rsplit(".", 1)[1] for p in paths] == ["png", "jpg", "png"]
    again = send(auth_client, cid, "the GIF again", urls[:1])
    assert again.json()["user_message"]["meta"]["image_file_ids"] == ids[:1]  # identical picture: same file
    drain_jobs()


def test_project_chat_pictures_go_to_the_project_folder(auth_client):
    h = api_headers(auth_client)
    project = auth_client.post("/api/projects", json={"name": f"Pics {uuid.uuid4().hex[:6]}"}, headers=h).json()
    cid = new_chat(auth_client, project_id=project["id"])
    r = send(auth_client, cid, "project picture", [data_url(picture(color=(1, 2, 3)))])
    row = file_row(r.json()["user_message"]["meta"]["image_file_ids"][0])
    assert row.path.startswith(f"projects/{project['slug']}/chat-pictures/") and row.project_id == project["id"]
    drain_jobs()


# ------------------------------------------------------------------------------------------- model + tools
def test_the_model_gets_the_stored_picture_by_id(auth_client, fake_llm):
    cid = new_chat(auth_client)
    png = picture(size=(120, 90), color=(200, 30, 30))
    r = send(auth_client, cid, "What colour is this square?", [data_url(png)])
    fid = r.json()["user_message"]["meta"]["image_file_ids"][0]
    fake_llm.reply = "It is red."
    drain_jobs()
    sent = [m for call in fake_llm.calls for m in call if m["role"] == "user" and isinstance(m["content"], list)]
    assert sent, "the vision model got no picture"
    parts = sent[-1]["content"]
    assert parts[0] == {"type": "text", "text": "What colour is this square?"}
    url = parts[1]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == ws.resolve(file_row(fid).path).read_bytes()
    reply = [m for m in messages(auth_client, cid) if m["role"] == "assistant"][-1]
    assert reply["status"] == "done" and reply["meta"]["route"] == "vision"


def test_old_messages_with_data_urls_still_reach_the_model(client):
    from app.db.session import get_sessionmaker
    from app.models.chat import Chat, Message
    from app.services.agent import build_messages

    legacy = [data_url(picture(color=(9, 9, 9))),
              "data:image/svg+xml;base64," + base64.b64encode(b"<svg/>").decode(),
              data_url(EICAR)]  # stored by the old code without checks: only the real raster picture is used

    async def scenario():
        async with get_sessionmaker()() as db:
            chat = Chat(title="legacy pictures")
            db.add(chat)
            await db.flush()
            db.add(Message(chat_id=chat.id, role="user", content="old picture", meta={"images": legacy}))
            await db.commit()
            return await build_messages(db, chat, "old picture")

    msgs = asyncio.run(scenario())
    parts = msgs[-1]["content"]
    assert isinstance(parts, list) and [p["type"] for p in parts] == ["text", "image_url"]
    assert parts[1]["image_url"]["url"] == legacy[0]


def test_planner_and_chart_tool_see_chat_pictures_as_attachments(auth_client, fake_llm, monkeypatch):
    from app.services import planner
    from app.services.insights import ocr
    from app.skills.tools import ToolContext, call
    from tests.test_charts_image import GOOD, OCR_LINES, chart_png

    async def read(image):
        return list(OCR_LINES)

    monkeypatch.setattr(ocr, "read", read)
    cid = new_chat(auth_client)
    r = send(auth_client, cid, "Which quarter is highest in this chart?", [data_url(chart_png())])
    fid = r.json()["user_message"]["meta"]["image_file_ids"][0]
    meta = asyncio.run(planner._user_meta(cid))
    assert fid in meta["attachments"]  # "Attached file ids: [...]" in the planner context
    fake_llm.json_reply = GOOD
    res = asyncio.run(call("data.chart_from_image", ToolContext(chat_id=cid, user_id=1), {"file_id": fid}))
    assert res["ok"] and res["is_chart"] and res["chart_type"] == "bar"
    drain_jobs()


def test_malware_mark_inside_a_valid_picture_is_caught_too(auth_client, clam):
    cid = new_chat(auth_client)
    r = send(auth_client, cid, "innocent picture", [data_url(picture() + MALWARE_MARK)])
    assert r.status_code == 422 and "Elvin.Test.Malware" in r.json()["detail"]
    assert messages(auth_client, cid) == []
