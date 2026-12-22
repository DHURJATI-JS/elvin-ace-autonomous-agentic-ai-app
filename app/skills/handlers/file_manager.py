"""Built-in skill "file-manager": simple, safe file management for the AI (Prompt 1: "incorporate simple and easy
functions for the file management skill").

``args = {"action": <action>, ...}``

==========  ==========================================================  ======================================
action      arguments                                                   does
==========  ==========================================================  ======================================
find        query, category?, limit?                                    semantic + name search (metadata only)
list        folder?, offset?, limit?                                    folder listing / folder counts
open        file_id | query, purpose, offset?, max_chars?               confirm dialog (preview picture), then
                                                                        read the text
read        file_id, offset?, max_chars?                                read a granted file
create      name, content | content_b64, done, folder?, project_id?,    new file (all-or-nothing)
            category?, note?
edit        file_id, content, done, note?                               new version (all-or-nothing, done=true)
move        file_id, folder                                             move into another (valid) folder
rename      file_id, name                                               rename
delete      file_id, reason?                                            recycle bin, after the user approves
versions    file_id, limit?                                             version history
restore     file_id, version_no                                         restore a version, after approval
==========  ==========================================================  ======================================

Every action goes through the registered ``files.*`` tools, so their JSON-schema validation, the per-chat access
grants, the done=true failsafe and the approvals always apply. Results never claim success that did not happen.
"""

from __future__ import annotations

from typing import Any

from app.skills.registry import skill_handler
from app.skills.tools import ToolContext, ToolError, call

ACTIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "find": ("files.search", ("query", "category", "limit")),
    "search": ("files.search", ("query", "category", "limit")),
    "list": ("files.list", ("folder", "offset", "limit")),
    "read": ("files.read", ("file_id", "offset", "max_chars")),
    "create": ("files.create", ("name", "content", "content_b64", "category", "folder", "project_id", "note",
                                "done")),
    "edit": ("files.write", ("file_id", "content", "done", "note")),
    "write": ("files.write", ("file_id", "content", "done", "note")),
    "move": ("files.move", ("file_id", "folder")),
    "rename": ("files.rename", ("file_id", "name")),
    "delete": ("files.delete", ("file_id", "reason")),
    "versions": ("files.versions", ("file_id", "limit")),
    "restore": ("files.restore", ("file_id", "version_no")),
}


def _pick(args: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: args[k] for k in keys if k in args and args[k] is not None}


async def _tool(name: str, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        return await call(name, ctx, args)
    except ToolError as exc:
        return {"ok": False, "error": str(exc)}


@skill_handler("file-manager")
async def run(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    args = dict(args or {})
    action = str(args.pop("action", "") or "").strip().lower()
    if action == "open":
        access = await _tool("files.request_access", ctx, _pick(args, ("purpose", "query", "file_id")))
        if not access.get("ok") or not access.get("granted"):
            return {"action": "open", **access}
        file_id = (access.get("file") or {}).get("id") or args.get("file_id")
        read = await _tool("files.read", ctx, {"file_id": file_id, **_pick(args, ("offset", "max_chars"))})
        return {"action": "open", **read}
    if action not in ACTIONS:
        return {"ok": False, "error": f"Unknown action “{action}”. Use one of: open, "
                                      + ", ".join(sorted(ACTIONS)) + "."}
    tool_name, keys = ACTIONS[action]
    if action in ("edit", "write", "create") and args.get("done") is not True:
        return {"ok": False, "action": action, "refused": True,
                "error": "Not saved: done must be true (all-or-nothing) - nothing was written."}
    result = await _tool(tool_name, ctx, _pick(args, keys))
    return {"action": action, **result}
