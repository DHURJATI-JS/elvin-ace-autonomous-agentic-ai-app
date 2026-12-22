"""Tools that delete what belongs to the user, only ever after they approved the exact list (Prompt 95).

``files.delete`` · ``media.delete`` (music, pictures, videos) · ``memory.forget`` · ``notes.delete`` · ``todo.delete`` ·
``reminder.delete`` · ``contacts.delete``

Each finds the things the user means (app/services/removals.py) and opens one dialog with a tick per thing. What is not
clear ("delete my song" with many songs) is listed without ticks, so that the user picks. The tool itself deletes
nothing: the executor of the approval does, and only what stayed ticked. The result says in plain words what went and
whether it can be restored, and that sentence is the answer in the chat.
"""

from __future__ import annotations

from typing import Any

import regex as re
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.files import WorkspaceFile
from app.models.media import MediaItem
from app.services import removals
from app.services.approvals import approval_executor, approval_teller
from app.skills.asking import ask_user
from app.skills.tools import FLOWS, WRITE, Flow, ToolContext, tool

_WHICH = {"type": ["integer", "string", "array"], "maxLength": 400, "maxItems": 500,
          "items": {"type": ["integer", "string"], "maxLength": 300},
          "description": "its number or numbers, words of its name, 'the last one', 'all', 'from yesterday'"}


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


async def _picture(db: AsyncSession, found: removals.Found) -> str | None:
    """The preview of the one file or picture that is meant."""
    if len(found.things) != 1 or found.kind.model not in (WorkspaceFile, MediaItem):
        return None
    row = await db.get(found.kind.model, found.things[0].id)
    if isinstance(row, MediaItem):
        row = await db.get(WorkspaceFile, row.file_id) if row.kind == "image" and row.file_id else None
    return f"/api/files/{row.id}/thumb?size=640&v={(row.sha256 or '')[:12]}" if row is not None else None


async def _delete(ctx: ToolContext, tool_name: str, kind_name: str, which: Any, *, skill: str,
                  note: str = "") -> dict[str, Any]:
    kind = removals.KINDS[kind_name]
    request = str((ctx.extra or {}).get("user_text") or "") if isinstance(ctx.extra, dict) else ""
    several = bool(re.search(r"\b(?:all|every(?:thing)?|both)\b", request, re.I)
                   or re.search(rf"\b(?:{re.escape(kind.many)}|{re.escape(kind.one)}s)\b", request, re.I))
    async with get_sessionmaker()() as db:
        found = await removals.find(db, kind, which, plural=several)
        picture = await _picture(db, found)
    if not found.things:
        return {"ok": False, "retryable": False, "found": 0, "error": found.problem + " Nothing was deleted."}
    ticked = found.ticked
    n = len(ticked)
    if not ticked:
        title = f"Which {kind.one} should be deleted?"
        lead = f"Several {kind.many} could be meant. **Tick what should go**; the others stay."
    elif n == 1 and len(found.things) == 1:
        # notes, memories, to-dos, reminders and contacts are encrypted in the database, the title of a request is not:
        # what they say stands in the list of the dialog only
        title = f"Delete the {kind.one} “{ticked[0].name[:80]}”?" if kind.restorable else f"Delete this {kind.one}?"
        lead = "Elvin deletes exactly this, and only after you approve."
    else:
        title = f"Delete {removals.counted(kind, n)}?"
        lead = "Elvin deletes **only what is ticked**. Take the tick away from whatever should stay."
    if kind.restorable:
        fate = f"It goes to the recycle bin, where you can restore it for {LIMITS['recycle_days']} days."
    else:
        fate = "This can't be undone: it is not kept in a recycle bin."
    more = (f"\n\n{found.more} more fit as well; one request deletes at most {LIMITS['delete_items_per_request']}. "
            "Ask again for the rest." if found.more else "")
    items = [{"id": t.id, "label": t.name, "detail": " · ".join(x for x in (t.detail, t.why) if x), "on": t.on}
             for t in found.things]
    preview: dict[str, Any] = {"pick": {"items": items, "what": kind.many}}
    if picture:
        preview["image"] = picture
    free = LIMITS["delete_without_password"]
    return await ask_user(
        ctx, tool_name, title, f"{lead}\n\n{fate}{note}{more}",
        {"thing": kind_name, "ids": [t.id for t in ticked]}, preview, skill=skill,
        risk="medium" if kind.restorable or n <= free else "high",
        requires_password=not kind.restorable and n > free,
        extra={"found": len(found.things), "names": [t.name for t in found.things[:20]]})


def _tool(name: str, kind_name: str, description: str, *, skill: str, note: str = "") -> None:
    kind = removals.KINDS[kind_name]

    @tool(name, description, category="delete", params=_schema({"which": _WHICH}, ["which"]))
    async def run(ctx: ToolContext, which: Any) -> dict[str, Any]:
        return await _delete(ctx, name, kind_name, which, skill=skill, note=note)

    run.__doc__ = f"Delete {kind.many} after the user approved the list."


@tool("media.delete", "Delete music, pictures or videos of the user's media library (asks the user first; they go to "
      "the recycle bin). which = number, words of the title, 'the last one', 'all'; kind = music, image, video or any.",
      category="delete", params=_schema({"which": _WHICH, "kind": {"enum": ["music", "image", "video", "any"]}},
                                        ["which"]))
async def media_delete(ctx: ToolContext, which: Any, kind: str = "any") -> dict[str, Any]:
    return await _delete(ctx, "media.delete", "media" if kind == "any" else kind, which, skill="media-generator")


_tool("memory.forget", "memory", "Forget things Elvin remembers about the user (asks first; it cannot be undone). "
      "which = what they are about ('my old job'), numbers from memory.search, or 'all'.", skill="memory-keeper",
      note=" The chats in which you said it stay as they are.")
_tool("notes.delete", "note", "Delete notes (asks the user first). which = number, words of the title, 'the last one', "
      "'all'.", skill="reminder-scheduler")
_tool("todo.delete", "to-do", "Delete to-dos, open or finished (asks the user first). which = number, words of it, "
      "'all', 'the finished ones'. To tick one off use todo.complete.", skill="reminder-scheduler")
_tool("reminder.delete", "reminder", "Delete reminders from the list (asks the user first). which = number, words of "
      "it, 'all', 'the finished ones'. To only stop one use reminder.stop.", skill="reminder-scheduler")
_tool("contacts.delete", "contact", "Delete contacts (asks the user first). which = number, the name, 'all'.",
      skill="email-assistant")


async def delete_files(ctx: ToolContext, which: Any) -> dict[str, Any]:
    """``files.delete`` (app/skills/files_tools.py) by name, number or "all"."""
    return await _delete(ctx, "files.delete", "file", which, skill="file-manager")


async def _run_approved(db: AsyncSession, approval: Any) -> dict[str, Any]:
    """The user approved: delete the things that stayed ticked (the ids of the approval), nothing else."""
    payload = approval.payload or {}
    kind = removals.KINDS.get(str(payload.get("thing") or ""))
    ids = [int(i) for i in payload.get("ids") or []]
    if kind is None or not ids:
        return {"ok": False, "error": "Nothing was ticked - nothing was deleted."}
    out = await removals.remove(db, kind, ids)
    if not kind.restorable:  # the result is kept in plain text: it never quotes them (see _told)
        out = {"ok": out["ok"], "deleted": out["deleted"], "failed": [],
               "message": f"Deleted {removals.counted(kind, out['deleted'])}."}
    return out if out["ok"] else {**out, "error": out["message"]}


def _told(approval: Any) -> str:
    """The answer in the chat, with the names of what went (from the dialog's list, which is encrypted)."""
    result = approval.result if isinstance(approval.result, dict) else {}
    kind = removals.KINDS.get(str((approval.payload or {}).get("thing") or ""))
    items = ((approval.preview or {}).get("pick") or {}).get("items") or []
    names = [str(i.get("label") or "") for i in items if i.get("on")]
    if kind is None or not result.get("ok"):
        return ""
    if result.get("deleted") != len(names):  # some were gone already, or could not be deleted
        return str(result.get("message") or "")
    return removals.told(kind, names, result.get("failed") or [])


DELETE_TOOLS = ("media.delete", "memory.forget", "notes.delete", "todo.delete", "reminder.delete", "contacts.delete")
for _name in DELETE_TOOLS:
    approval_executor(_name)(_run_approved)
    approval_teller(_name)(_told)
    FLOWS.setdefault(_name, Flow(None, WRITE))
