"""Built-in skill handler ``document-creator``: documents, spreadsheets and slide decks from a brief (optionally with
FLUX pictures / backgrounds), AI edits of an existing office file, and exports.

Args (the manifest's inputs plus extras the planner may pass): ``kind`` (document | doc | sheet | spreadsheet |
slides | presentation | auto), ``title``, ``brief`` (or ``request`` / ``prompt``), ``theme``, ``images``,
``flux_backgrounds``, ``rows``, ``slides``; ``file_id`` + ``instruction`` edit an existing file; ``export`` (docx,
xlsx, pptx, csv, md...) also exports the result.
"""

from __future__ import annotations

from typing import Any

from app.skills import routing
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext

__all__ = ["infer_kind", "run_document_creator"]


def infer_kind(kind: Any, text: str = "") -> str:
    """doc / sheet / slides from an explicit kind or, for "auto", from the request text; the words are in
    skills/builtin/document-creator.md (routing "names" and "phrases")."""
    rules = routing.rules("document-creator")
    named = rules.names["kinds"].get(str(kind or "auto").strip().lower())
    return named or next((k for k in ("slides", "sheet") if rules.phrases[k].search(text or "")), "doc")


def _title_from(brief: str, kind: str) -> str:
    words = brief.strip().split()
    if not words:
        return {"doc": "Document", "sheet": "Spreadsheet", "slides": "Presentation"}[kind]
    title = " ".join(words[:8]).strip(" .,:;!?")
    return (title[:1].upper() + title[1:])[:120]


@skill_handler("document-creator")
async def run_document_creator(ctx: ToolContext, args: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.skills import office_tools as ot

    args = dict(args or {})
    brief = str(args.get("brief") or args.get("request") or args.get("prompt") or args.get("description") or "")
    brief = brief.strip()[:4000]
    title = " ".join(str(args.get("title") or "").split())[:200]
    file_id = args.get("file_id")
    instruction = str(args.get("instruction") or "").strip()
    if file_id is not None and str(file_id).isdigit() and instruction:
        result = await ot.office_edit(ctx, file_id=int(file_id), instruction=instruction[:2000])
        return {**result, "summary": result.get("message") or result.get("error") or ""}
    if not title and not brief and not args.get("rows"):
        return {"ok": False, "error": "Tell me what to create: a title and a short brief."}
    kind = infer_kind(args.get("kind"), f"{title} {brief}")
    title = title or _title_from(brief, kind)
    if len(brief) < 3:
        brief = f"{title}. {brief}".strip()
    theme = str(args["theme"])[:60] if args.get("theme") else None
    if kind == "doc":
        result = await ot.office_create_document(ctx, title=title, brief=brief, theme=theme,
                                                 images=bool(args.get("images")))
    elif kind == "sheet":
        rows = args.get("rows") if isinstance(args.get("rows"), list) else None
        result = await ot.office_create_sheet(ctx, title=title, brief=brief, rows=rows)
    else:
        slides = args.get("slides") if isinstance(args.get("slides"), list) else None
        result = await ot.office_create_slides(ctx, title=title, brief=brief, slides=slides, theme=theme,
                                               flux_backgrounds=bool(args.get("flux_backgrounds")))
    export = str(args.get("export") or "").strip().lower()
    if export and result.get("ok") and result.get("file_id"):
        exported = await ot.office_export(ctx, file_id=int(result["file_id"]), format=export)
        result["export"] = exported
        if exported.get("ok"):
            result["artifacts"] = [*result.get("artifacts", []), *exported.get("artifacts", [])]
        else:
            result.setdefault("warnings", []).append(f"Export failed: {exported.get('error')}")
    result["kind"] = result.get("kind") or kind
    result["summary"] = result.get("message") or result.get("error") or ""
    return result
