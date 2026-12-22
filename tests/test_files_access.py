"""AI file access with preview confirmation (request_access -> approval with a preview picture -> grant -> read),
the done=true failsafe of the write tools, delete/restore approvals, the recycle bin with password + CONFIRM purge,
safe preview/download headers, thumbnails and the file-manager skill handler."""
# ruff: noqa: F811  (pytest fixtures imported from tests/test_files_support.py are injected by name)

from __future__ import annotations

import asyncio

from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.chat import Chat, Message
from app.services import approvals as approvals_svc
from app.services import file_ops
from app.services import workspace as ws
from app.skills.registry import HANDLERS
from app.skills.tools import ToolContext, call
from tests.conftest import ADMIN_PASS, api_headers
from tests.test_files_support import (  # noqa: F401 - pytest fixtures, injected by name
    _integrity_safety_net,
    clam,
    create_text,
    docx_bytes,
    get_row,
    pdf_bytes,
    png_bytes,
    run,
    uid,
    upload,
    versions_of,
)


def _chat(client) -> int:
    return client.post("/api/chats", json={"title": f"files {uid()}"}, headers=api_headers(client)).json()["id"]


def _tool(tool_name: str, ctx: ToolContext, /, **args) -> dict:
    return run(call(tool_name, ctx, args))


async def _granted(chat_id: int) -> list[int]:
    async with get_sessionmaker()() as db:
        return list((await db.get(Chat, chat_id)).granted_file_ids or [])


def test_request_access_preview_then_read_and_write(auth_client, clam):
    chat_id = _chat(auth_client)
    row = run(create_text(f"plan-{uid()}.md", "# Plan\n- step one\n"))
    ctx = ToolContext(chat_id=chat_id, user_id=1, skill="file-manager")
    # not granted yet: reading is refused
    refused = _tool("files.read", ctx, file_id=row.id)
    assert refused["ok"] is False and refused["needs_access"] is True
    pending = _tool("files.request_access", ctx, file_id=row.id, purpose="Update the plan with the new dates")
    assert pending["ok"] is False and pending["pending_approval"] is True
    h = api_headers(auth_client)
    approval = auth_client.get("/api/approvals?status=pending", headers=h).json()["items"]
    approval = next(a for a in approval if a["id"] == pending["approval_id"])
    assert approval["kind"] == "files.grant" and row.path in approval["summary"]
    image = approval["preview"]["image"]
    assert image.startswith(f"/api/files/{row.id}/thumb")
    assert "# Plan" in approval["preview"]["text"]
    pic = auth_client.get(image, headers=h)
    assert pic.status_code == 200 and pic.headers["content-type"].startswith("image/")
    assert pic.headers["content-security-policy"].startswith("sandbox")
    decided = auth_client.post(f"/api/approvals/{approval['id']}", json={"approve": True}, headers=h).json()
    assert decided["status"] == "executed"
    assert row.id in run(_granted(chat_id))
    read = _tool("files.read", ctx, file_id=row.id)
    assert read["ok"] and read["content"] == "# Plan\n- step one\n" and "DATA" in read["note"]
    # all-or-nothing: without done=true nothing is written and no version is saved
    refused = _tool("files.write", ctx, file_id=row.id, content="# half", done=False)
    assert refused["ok"] is False and refused["refused"] is True
    assert ws.resolve(row.path).read_text(encoding="utf-8") == "# Plan\n- step one\n"
    assert len(run(versions_of(row.id))) == 1
    written = _tool("files.write", ctx, file_id=row.id, content="# Plan\n- step one (moved to May)\n", done=True,
                    note="dates")
    assert written["ok"] and written["version"] == 2
    assert run(versions_of(row.id))[-1].author == "ai"
    # another chat has no access
    other = ToolContext(chat_id=_chat(auth_client), user_id=1)
    assert _tool("files.read", other, file_id=row.id)["needs_access"] is True


def test_declined_access_grants_nothing(auth_client):
    chat_id = _chat(auth_client)
    row = run(create_text(f"private-{uid()}.txt", "do not open"))
    ctx = ToolContext(chat_id=chat_id, user_id=1)
    pending = _tool("files.request_access", ctx, query=row.name, purpose="look")
    assert pending["file"]["id"] == row.id
    h = api_headers(auth_client)
    decided = auth_client.post(f"/api/approvals/{pending['approval_id']}", json={"approve": False}, headers=h).json()
    assert decided["status"] == "declined"
    assert row.id not in run(_granted(chat_id))
    assert _tool("files.read", ctx, file_id=row.id)["ok"] is False


def test_request_access_waits_inside_a_job():
    row = run(create_text(f"jobwait-{uid()}.txt", "content for the job"))

    async def scenario():
        async with get_sessionmaker()() as db:
            chat = Chat(title="job chat")
            db.add(chat)
            await db.commit()
            chat_id = chat.id
        ctx = ToolContext(job_id=f"job-{uid()}", chat_id=chat_id, user_id=1)
        task = asyncio.create_task(call("files.request_access", ctx, {"file_id": row.id, "purpose": "summarise"}))
        approval_id = None
        for _ in range(100):
            await asyncio.sleep(0.05)
            async with get_sessionmaker()() as db:
                from sqlalchemy import select

                approval_id = (await db.execute(select(Approval.id).where(Approval.job_id == ctx.job_id))).scalar()
            if approval_id:
                break
        assert approval_id
        async with get_sessionmaker()() as db:
            await approvals_svc.decide(db, approval_id, True)
        result = await asyncio.wait_for(task, timeout=15)
        return chat_id, result

    chat_id, result = run(scenario())
    assert result["ok"] is True and result["granted"] is True and result["status"] == "executed"
    assert row.id in run(_granted(chat_id))


def test_files_attached_to_a_message_count_as_granted(auth_client):
    chat_id = _chat(auth_client)
    row = run(create_text(f"attached-{uid()}.txt", "attached by the user"))

    async def attach():
        async with get_sessionmaker()() as db:
            db.add(Message(chat_id=chat_id, role="user", content="see attached", meta={"attachments": [row.id]}))
            await db.commit()

    run(attach())
    read = _tool("files.read", ToolContext(chat_id=chat_id, user_id=1), file_id=row.id)
    assert read["ok"] and read["content"] == "attached by the user"


def test_create_tool_failsafe_and_grant(auth_client, clam):
    chat_id = _chat(auth_client)
    ctx = ToolContext(chat_id=chat_id, user_id=1)
    name = f"summary-{uid()}"
    refused = _tool("files.create", ctx, name=f"{name}.md", content="# draft", done=False)
    assert refused["ok"] is False and not (ws.root() / "documents" / f"{name}.md").exists()
    created = _tool("files.create", ctx, name=name, content="Plain notes", category="text", done=True)
    assert created["ok"] and created["file"]["path"] == f"text/{name}.txt"
    assert created["artifacts"][0]["url"] == f"/files?open={created['file']['id']}"
    assert created["file"]["id"] in run(_granted(chat_id))
    bad = _tool("files.create", ctx, name="evil.exe", content_b64="TVqQAAMAAAAEAAAA", done=True)
    assert bad["ok"] is False and "not allowed" in bad["error"]


def test_delete_needs_approval_and_recycle_bin_restore(auth_client, clam):
    chat_id = _chat(auth_client)
    row = run(create_text(f"old-{uid()}.txt", "obsolete"))
    original = ws.resolve(row.path)
    pending = _tool("files.delete", ToolContext(chat_id=chat_id, user_id=1), file_id=row.id, reason="cleanup")
    assert pending["pending_approval"] and original.exists()
    h = api_headers(auth_client)
    approval = auth_client.post(f"/api/approvals/{pending['approval_id']}", json={"approve": True}, headers=h).json()
    assert approval["status"] == "executed"
    gone = run(get_row(row.id))
    assert gone.deleted and not original.exists() and (ws.trash_root() / gone.trash_path).is_file()
    assert any(i["id"] == row.id for i in auth_client.get("/api/files/recycle", headers=h).json()["items"])
    restored = auth_client.post(f"/api/files/{row.id}/restore", headers=h).json()
    assert restored["path"] == row.path and original.read_text(encoding="utf-8") == "obsolete"


def test_purge_needs_password_and_confirm(auth_client, clam):
    row = run(create_text(f"purge-{uid()}.txt", "delete me for good"))
    h = api_headers(auth_client)
    assert auth_client.delete(f"/api/files/{row.id}", headers=h).status_code == 200
    trashed = run(get_row(row.id))
    trash_file = ws.trash_root() / trashed.trash_path
    version_dir = ws.versions_root() / str(row.id)
    assert trash_file.is_file() and version_dir.is_dir()
    res = auth_client.post(f"/api/files/{row.id}/purge", headers=h).json()
    approval = res["approval"]
    assert approval["requires_password"] and approval["double_confirm"]
    wrong = auth_client.post(f"/api/approvals/{approval['id']}", json={"approve": True, "password": "nope",
                                                                      "confirm_text": "CONFIRM"}, headers=h)
    assert wrong.status_code == 403 and trash_file.is_file()
    unconfirmed = auth_client.post(f"/api/approvals/{approval['id']}", json={"approve": True, "password": ADMIN_PASS},
                                   headers=h)
    assert unconfirmed.status_code == 400 and trash_file.is_file()
    ok = auth_client.post(f"/api/approvals/{approval['id']}", json={"approve": True, "password": ADMIN_PASS,
                                                                   "confirm_text": "CONFIRM"}, headers=h).json()
    assert ok["status"] == "executed" and ok["result"]["purged"] == 1
    assert run(get_row(row.id)) is None and not trash_file.exists() and not version_dir.exists()


def test_restore_tool_asks_with_a_diff(auth_client):
    chat_id = _chat(auth_client)
    row = run(create_text(f"story-{uid()}.txt", "once upon a time\n"))

    async def edit():
        async with get_sessionmaker()() as db:
            current = await db.get(file_ops.WorkspaceFile, row.id)
            await file_ops.save_file(db, current, b"a different story\n", done=True)

    run(edit())
    pending = _tool("files.restore", ToolContext(chat_id=chat_id, user_id=1), file_id=row.id, version_no=1)
    h = api_headers(auth_client)
    approval = next(a for a in auth_client.get("/api/approvals?status=pending", headers=h).json()["items"]
                    if a["id"] == pending["approval_id"])
    diff = approval["preview"]["diff"]  # what restoring changes: current -> version 1
    assert "-a different story" in diff and "+once upon a time" in diff
    assert auth_client.post(f"/api/approvals/{approval['id']}", json={"approve": True},
                            headers=h).json()["status"] == "executed"
    assert ws.resolve(row.path).read_text(encoding="utf-8") == "once upon a time\n"
    assert run(versions_of(row.id))[-1].author == "ai"


def test_preview_and_download_are_sandboxed(auth_client, clam):
    tag = uid()
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
    html = b"<html><body><script>steal()</script></body></html>"
    body = upload(auth_client, [(f"logo-{tag}.svg", svg), (f"page-{tag}.html", html), (f"pic-{tag}.png", png_bytes()),
                                (f"doc-{tag}.pdf", pdf_bytes("Preview me")),
                                (f"memo-{tag}.docx", docx_bytes("Hi"))]).json()
    ids = {f["name"].split("-")[0]: f["id"] for f in body["files"]}
    h = api_headers(auth_client)
    svg_preview = auth_client.get(f"/files/{ids['logo']}/preview", headers=h)
    assert svg_preview.headers["content-type"].startswith("image/svg+xml")
    assert svg_preview.headers["content-security-policy"].startswith("sandbox")
    assert svg_preview.headers["x-content-type-options"] == "nosniff"
    html_preview = auth_client.get(f"/files/{ids['page']}/preview", headers=h)
    assert html_preview.headers["content-type"].startswith("text/plain")  # never rendered as HTML
    download = auth_client.get(f"/files/{ids['pic']}/download", headers=h)
    assert download.status_code == 200 and download.headers["content-disposition"].startswith("attachment")
    assert download.content == png_bytes()
    import io

    from PIL import Image

    sizes = {}
    for key in ("pic", "doc", "memo"):
        thumb = auth_client.get(f"/api/files/{ids[key]}/thumb?size=320", headers=h)
        assert thumb.status_code == 200 and thumb.headers["content-type"].startswith("image/"), key
        with Image.open(io.BytesIO(thumb.content)) as picture:
            sizes[key] = picture.size
    assert sizes["pic"] == (24, 16)  # never upscaled
    assert sizes["memo"][0] <= 320 and sizes["memo"][1] >= sizes["memo"][0]  # page-shaped document preview
    try:
        import pypdfium2  # noqa: F401
    except ImportError:  # optional: without it PDFs get a text card
        assert sizes["doc"][0] == 320
    else:
        width, height = sizes["doc"]  # the real first page (400x144 pt) rendered and fitted (not a 4:5 card)
        assert width == 320 and 113 <= height <= 118
    cached = list(ws.thumbs_root().glob(f"{ids['pic']}-*"))
    assert cached and cached[0].read_bytes().startswith(b"ELV1")  # thumbnails are cached encrypted


def test_skill_handler_simple_functions(auth_client, clam):
    chat_id = _chat(auth_client)
    handler = HANDLERS["file-manager"]
    ctx = ToolContext(chat_id=chat_id, user_id=1)
    tag = uid()
    created = run(handler(ctx, {"action": "create", "name": f"todo-{tag}.txt", "content": "buy milk", "done": True}))
    assert created["ok"] and created["action"] == "create"
    file_id = created["file"]["id"]
    refused = run(handler(ctx, {"action": "edit", "file_id": file_id, "content": "buy milk and eggs", "done": False}))
    assert refused["ok"] is False and refused["refused"] is True
    edited = run(handler(ctx, {"action": "edit", "file_id": file_id, "content": "buy milk and eggs", "done": True}))
    assert edited["ok"] and edited["version"] == 2
    opened = run(handler(ctx, {"action": "open", "file_id": file_id, "purpose": "check the list"}))
    assert opened["ok"] and opened["content"] == "buy milk and eggs"  # created in this chat: already granted
    renamed = run(handler(ctx, {"action": "rename", "file_id": file_id, "name": f"shopping-{tag}.txt"}))
    assert renamed["ok"] and renamed["file"]["name"] == f"shopping-{tag}.txt"
    moved = run(handler(ctx, {"action": "move", "file_id": file_id, "folder": f"text/lists-{tag}"}))
    assert moved["ok"] and moved["file"]["path"] == f"text/lists-{tag}/shopping-{tag}.txt"
    assert ws.resolve(moved["file"]["path"]).is_file()
    wrong = run(handler(ctx, {"action": "move", "file_id": file_id, "folder": "images"}))
    assert wrong["ok"] is False
    versions = run(handler(ctx, {"action": "versions", "file_id": file_id}))
    assert [v["version_no"] for v in versions["versions"]] == [2, 1]
    assert run(handler(ctx, {"action": "fly"}))["ok"] is False
