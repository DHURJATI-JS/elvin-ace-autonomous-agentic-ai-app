"""Chat export (NEURONYX parity: "download a chat as Markdown / text / JSON").

Used by ``GET /api/chats/{id}/export?format=md|txt|json`` (app/routers/chat_export.py), the terminal's ``export``
command and the Ctrl+K action "Export this chat" (static/js/chat-export.js).

Messages are encrypted at rest; they are read through the ORM (decrypted here, in memory) and handed only to the
signed-in owner - nothing is written to disk or logged. Pictures are referenced by name and workspace path, never
inlined (old messages that still carry inline ``data:`` pictures are only counted); attachments, attached folders
and the AI's artifacts are listed with their links, and so are the numbered sources of a web answer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import regex as re
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.chat import Chat, Message, Project
from app.models.files import WorkspaceFile
from app.services import web_sources

FORMATS: dict[str, tuple[str, str]] = {
    "md": ("text/markdown; charset=utf-8", "md"),
    "txt": ("text/plain; charset=utf-8", "txt"),
    "json": ("application/json; charset=utf-8", "json"),
}
_ALIASES = {"markdown": "md", "text": "txt", "plain": "txt"}
ROLES = ("user", "assistant")
SPEAKER = {"user": "You", "assistant": "Elvin Ace"}
JSON_FORMAT = "elvin-chat-export-1"


@dataclass
class ExportFile:
    body: bytes
    media_type: str
    filename: str


def normalize_format(value: str | None) -> str | None:
    fmt = (value or "md").strip().lower().lstrip(".")
    fmt = _ALIASES.get(fmt, fmt)
    return fmt if fmt in FORMATS else None


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


def _stamp(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _ids(value: Any) -> list[int]:
    if not isinstance(value, list):
        return []
    return [int(v) for v in value if isinstance(v, int) or (isinstance(v, str) and v.isdigit())]


def filename_for(chat: Chat, ext: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (chat.title or "").lower()).strip("-")[:50].strip("-")
    return f"chat-{chat.id}{'-' + slug if slug else ''}.{ext}"


async def _files(db: AsyncSession, ids: set[int]) -> dict[int, WorkspaceFile]:
    if not ids:
        return {}
    rows = (await db.execute(select(WorkspaceFile).where(WorkspaceFile.id.in_(sorted(ids))))).scalars().all()
    return {r.id: r for r in rows}


def _file_ref(file_id: int, files: dict[int, WorkspaceFile]) -> dict[str, Any]:
    row = files.get(file_id)
    if row is None:
        return {"id": file_id, "name": f"file #{file_id}", "path": None, "url": None, "deleted": True}
    return {"id": row.id, "name": row.name, "path": None if row.deleted else row.path,
            "url": None if row.deleted else f"/files/{row.id}/download", "deleted": bool(row.deleted)}


def _artifacts(meta: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for item in meta.get("artifacts") or []:
        if isinstance(item, dict) and (item.get("url") or item.get("title")):
            out.append({"type": str(item.get("type") or "link")[:20], "title": str(item.get("title") or "")[:200],
                        "url": str(item.get("url") or "")[:500] or None})
    return out[:20]


def _folders(meta: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for item in meta.get("folders") or []:
        if isinstance(item, dict):
            out.append({"name": str(item.get("name") or item.get("path") or "folder")[:200],
                        "path": str(item.get("path") or "")[:600] or None,
                        "files": int(item.get("files") or 0) if str(item.get("files") or "0").isdigit() else 0})
    return out[:10]


def _record(m: Message, files: dict[int, WorkspaceFile]) -> dict[str, Any]:
    meta = m.meta if isinstance(m.meta, dict) else {}
    pictures = _ids(meta.get("image_file_ids"))
    attachments = [i for i in _ids(meta.get("attachments")) if i not in pictures]
    inline = meta.get("images") if isinstance(meta.get("images"), list) else []
    record: dict[str, Any] = {
        "id": m.id, "role": m.role, "content": m.content or "", "status": m.status, "created_at": _iso(m.created_at),
        "pictures": [_file_ref(i, files) for i in pictures], "inline_pictures": len(inline),
        "attachments": [_file_ref(i, files) for i in attachments], "folders": _folders(meta),
        "artifacts": _artifacts(meta), "sources": web_sources.public(meta.get("sources")),
    }
    if m.role == "assistant":
        record["model"] = {k: meta.get(k) for k in ("provider", "model", "route", "effort") if meta.get(k)}
    return record


async def collect(db: AsyncSession, chat_id: int) -> dict[str, Any]:
    """Everything an export needs (decrypted), or LookupError when the chat does not exist."""
    chat = await db.get(Chat, chat_id)
    if chat is None:
        raise LookupError("chat not found")
    rows = (await db.execute(select(Message).where(Message.chat_id == chat_id).order_by(Message.id))).scalars().all()
    messages = [m for m in rows if m.role in ROLES and not (m.role == "assistant" and not (m.content or "").strip()
                                                             and m.status in ("pending", "streaming"))]
    wanted: set[int] = set()
    for m in messages:
        meta = m.meta if isinstance(m.meta, dict) else {}
        wanted.update(_ids(meta.get("attachments")))
        wanted.update(_ids(meta.get("image_file_ids")))
    files = await _files(db, wanted)
    project = await db.get(Project, chat.project_id) if chat.project_id else None
    character = None
    if chat.character_id:
        from app.models.media import Character

        character = await db.get(Character, chat.character_id)
    return {
        "chat": {"id": chat.id, "title": chat.title or "Chat", "created_at": _iso(chat.created_at),
                 "last_message_at": _iso(chat.last_message_at), "project": project.name if project else None,
                 "character": character.name if character else None, "message_count": len(messages),
                 "pinned": bool(chat.pinned), "archived": bool(chat.archived)},
        "messages": [_record(m, files) for m in messages],
        "chat_row": chat,
    }


def _extras_lines(rec: dict[str, Any], *, markdown: bool) -> list[str]:
    lines: list[str] = []

    def ref(item: dict[str, Any]) -> str:
        where = item.get("path") or ("in the recycle bin or deleted" if item.get("deleted") else "")
        if markdown:
            return f"`{item['name']}`" + (f" ({where})" if where else "")
        return item["name"] + (f" ({where})" if where else "")

    for item in rec["pictures"]:
        lines.append(f"picture: {ref(item)}")
    if rec["inline_pictures"]:
        lines.append(f"{rec['inline_pictures']} picture(s) sent inline (not included in the export)")
    for item in rec["attachments"]:
        lines.append(f"attachment: {ref(item)}")
    for folder in rec["folders"]:
        name = f"`{folder['name']}`" if markdown else folder["name"]
        lines.append(f"folder: {name}" + (f" ({folder['files']} files)" if folder["files"] else ""))
    for art in rec["artifacts"]:
        label = art["title"] or art["type"]
        if markdown and art["url"]:
            lines.append(f"{art['type']}: [{label}]({art['url']})")
        else:
            lines.append(f"{art['type']}: {label}" + (f" ({art['url']})" if art["url"] else ""))
    for src in rec["sources"]:  # what the numbers [1], [2] in a web answer stand for
        title, url = src["title"].replace("[", "(").replace("]", ")"), src["url"]
        lines.append(f"source [{src['n']}]: " + (f"[{title}](<{url}>)" if markdown else f"{title} ({url})"))
    return lines


def _who(rec: dict[str, Any], data: dict[str, Any]) -> str:
    if rec["role"] == "assistant" and data["chat"].get("character"):
        return f"{data['chat']['character']} (Elvin Ace)"
    return SPEAKER.get(rec["role"], rec["role"])


def render_markdown(data: dict[str, Any], exported: datetime) -> str:
    chat = data["chat"]
    facts = [f"exported from Elvin Ace on {_stamp(exported)}", f"{chat['message_count']} message(s)"]
    if chat["project"]:
        facts.append(f"project: {chat['project']}")
    if chat["character"]:
        facts.append(f"character: {chat['character']}")
    out = [f"# {chat['title']}", "", f"*{' · '.join(facts)}*", ""]
    for rec in data["messages"]:
        when = _stamp(datetime.fromisoformat(rec["created_at"])) if rec["created_at"] else ""
        model = rec.get("model") or {}
        tail = " · ".join(x for x in (when, model.get("model") or "", "" if rec["status"] == "done" else rec["status"])
                          if x)
        out += ["---", "", f"### {_who(rec, data)}" + (f" · {tail}" if tail else ""), ""]
        out.append(rec["content"].strip() or "_(empty)_")
        extras = _extras_lines(rec, markdown=True)
        if extras:
            out += [""] + [f"- {line}" for line in extras]
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def render_text(data: dict[str, Any], exported: datetime) -> str:
    chat = data["chat"]
    head = f"{chat['title']}"
    facts = [f"Exported from Elvin Ace on {_stamp(exported)}", f"{chat['message_count']} message(s)"]
    if chat["project"]:
        facts.append(f"project: {chat['project']}")
    out = [head, " · ".join(facts), "=" * min(78, max(len(head), 20)), ""]
    for rec in data["messages"]:
        when = _stamp(datetime.fromisoformat(rec["created_at"])) if rec["created_at"] else ""
        status = "" if rec["status"] == "done" else f" ({rec['status']})"
        out.append(f"[{when}] {_who(rec, data)}{status}:")
        out.append(rec["content"].strip() or "(empty)")
        out += [f"  - {line}" for line in _extras_lines(rec, markdown=False)]
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def render_json(data: dict[str, Any], exported: datetime) -> str:
    body = {"format": JSON_FORMAT, "exported_at": _iso(exported), "app": "Elvin Ace", "chat": data["chat"],
            "messages": data["messages"]}
    return json.dumps(body, ensure_ascii=False, indent=2) + "\n"


async def export_chat(db: AsyncSession, chat_id: int, fmt: str) -> ExportFile:
    fmt = normalize_format(fmt) or "md"
    data = await collect(db, chat_id)
    exported = datetime.now(UTC)
    text = {"md": render_markdown, "txt": render_text, "json": render_json}[fmt](data, exported)
    media_type, ext = FORMATS[fmt]
    return ExportFile(text.encode("utf-8"), media_type, filename_for(data["chat_row"], ext))
