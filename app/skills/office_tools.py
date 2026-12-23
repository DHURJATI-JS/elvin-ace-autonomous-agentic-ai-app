"""Office tools (contract: docs/TOOLS.md, owner "office").

    office.create_document(title, brief, theme?, images?)    -> documents/<title>.edoc (+ FLUX pictures)
    office.create_sheet(title, brief?, rows?)                -> spreadsheets/<title>.esheet (formulas, charts)
    office.create_slides(title, brief, slides?, theme?, flux_backgrounds?) -> presentations/<title>.eslides
    office.edit(file_id, instruction)                        -> AI edit batch, all-or-nothing, new version
    office.export(file_id, format)                           -> docx / xlsx / pptx / csv / md ... copy

Inside a job (a chat turn, a skill) the work runs inline and the result names the created file; outside a job it is
queued ("office.create" / "office.edit") and the tool says so. Every AI answer must carry ``"done": true`` and pass
strict checks - otherwise nothing is saved and the tool reports why (it never claims success it did not achieve).
Editing or exporting an existing file from a chat needs the user's confirmation of that file first
(files.request_access) unless the chat created it.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException

from app.db.session import get_sessionmaker
from app.services.llm_router import LLMUnavailable, StreamBroken
from app.services.office import convert, jobs, model, store
from app.services.queue import enqueue
from app.skills.tools import ToolContext, tool

logger = logging.getLogger(__name__)

__all__ = ["office_create_document", "office_create_sheet", "office_create_slides", "office_edit", "office_export"]

EXPORT_FORMATS = sorted({f for k in model.KINDS for f in convert.export_formats(k)} | {"json"})
_CELL = {"type": ["string", "number", "boolean", "null"], "maxLength": 1000}


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def _failure(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, LLMUnavailable):
        return {"ok": False, "error": f"No AI model is reachable right now - nothing was saved. ({str(exc)[:200]})"}
    if isinstance(exc, StreamBroken):
        return {"ok": False, "error": "The AI stopped mid-answer - nothing was saved. Please try again."}
    if isinstance(exc, store.OfficeError):
        return {"ok": False, "error": exc.message, **({"unavailable": True} if exc.status_code == 503 else {})}
    if isinstance(exc, HTTPException):
        return {"ok": False, "error": str(exc.detail)}
    return {"ok": False, "error": str(exc)[:500] or type(exc).__name__}


def _file_artifacts(result: dict[str, Any]) -> list[dict[str, Any]]:
    out = [{"type": "doc", "url": result["url"], "title": result.get("title") or result.get("name") or "Office file"}]
    if result.get("present_url"):
        out.append({"type": "link", "url": result["present_url"], "title": "Present (slideshow)"})
    return out


async def _create(ctx: ToolContext, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    label = model.KINDS[kind]["label"].lower()
    if ctx.job_id:
        try:
            result = await jobs.create_from_brief(jobs.Reporter(ctx), kind=kind, user_id=ctx.user_id,
                                                  chat_id=ctx.chat_id, effort=ctx.effort or "medium", **payload)
        except Exception as exc:  # noqa: BLE001 - refusals / model outages are reported, never raised
            logger.info("office.create (%s) refused: %s", kind, exc)
            return _failure(exc)
        return {**result, "artifacts": _file_artifacts(result),
                "message": f"Created the {label} “{result['title']}” (version 1)."
                           + (" " + " ".join(result["warnings"]) if result.get("warnings") else "")}
    try:
        job_id = await enqueue("office.create", {"kind": kind, "chat_id": ctx.chat_id, **payload},
                               title=f"Create {label}: {(payload.get('title') or payload.get('brief') or '')[:60]}",
                               user_id=ctx.user_id, chat_id=ctx.chat_id)
    except HTTPException as exc:  # queue full
        return {"ok": False, "error": str(exc.detail)}
    return {"ok": True, "queued": True, "job_id": job_id,
            "message": f"The {label} is being created in the background - it appears in Office when it is done."}


@tool("office.create_document", "Write a formatted, editable document (report, letter, CV, plan, notes...) into "
      "documents/ as an Office document with headings, lists, tables and quotes. images=true adds up to 3 FLUX "
      "illustrations when FLUX is available. The AI answer must be complete (done=true) or nothing is saved.",
      category="office", params=_schema({
          "title": {"type": "string", "minLength": 1, "maxLength": 200},
          "brief": {"type": "string", "minLength": 3, "maxLength": 4000},
          "theme": {"type": "string", "maxLength": 60,
                    "description": f"one of {', '.join(model.DOC_THEMES)} or a style word (formal, bold, elegant...)"},
          "images": {"type": "boolean"},
      }, ["title", "brief"]))
async def office_create_document(ctx: ToolContext, title: str, brief: str, theme: str | None = None,
                                 images: bool = False) -> dict[str, Any]:
    title = " ".join(title.split()).strip(" .,:;")[:200] or "Document"
    title = title[:1].upper() + title[1:]  # "caring for ferns" taken from the request reads as a title
    return await _create(ctx, "doc", {"title": title, "brief": brief[:4000], "theme": theme, "images": bool(images)})


@tool("office.create_sheet", "Build a spreadsheet in spreadsheets/ with formulas (SUM, AVERAGE, IF, ROUND, VLOOKUP, "
      "INDEX/MATCH, references to other sheets like Prices!B2...), "
      "number formats, a frozen header, colour scales and charts that show patterns across the items. Give a brief "
      "(the AI designs it) and/or rows (first row = column names; no AI needed).",
      category="office", params=_schema({
          "title": {"type": "string", "minLength": 1, "maxLength": 200},
          "brief": {"type": "string", "maxLength": 4000},
          "rows": {"type": "array", "maxItems": 1000, "items": {"type": "array", "maxItems": 52, "items": _CELL}},
      }, ["title"]))
async def office_create_sheet(ctx: ToolContext, title: str, brief: str | None = None,
                              rows: list[list[Any]] | None = None) -> dict[str, Any]:
    if not (brief or "").strip() and not rows:
        return {"ok": False, "error": "Give a brief (what the sheet is about) or the rows of data."}
    return await _create(ctx, "sheet", {"title": title[:200], "brief": (brief or "")[:4000], "rows": rows or None})


@tool("office.create_slides", "Design a slide deck in presentations/ (16:9, themes, layouts, speaker notes, "
      "transitions; open it in slideshow mode). slides = optional outline (titles, or objects with layout/title/"
      "bullets/notes). flux_backgrounds=true renders FLUX backgrounds/pictures when FLUX is available.",
      category="office", params=_schema({
          "title": {"type": "string", "minLength": 1, "maxLength": 200},
          "brief": {"type": "string", "minLength": 3, "maxLength": 4000},
          "slides": {"type": "array", "maxItems": 30, "items": {"type": ["object", "string"]}},
          "theme": {"type": "string", "maxLength": 60,
                    "description": f"one of {', '.join(model.SLIDE_THEMES)} or a style word (dark, bold, ocean...)"},
          "flux_backgrounds": {"type": "boolean"},
      }, ["title", "brief"]))
async def office_create_slides(ctx: ToolContext, title: str, brief: str, slides: list[Any] | None = None,
                               theme: str | None = None, flux_backgrounds: bool = False) -> dict[str, Any]:
    return await _create(ctx, "slides", {"title": title[:200], "brief": brief[:4000], "slides": slides or None,
                                         "theme": theme, "flux_backgrounds": bool(flux_backgrounds)})


async def _office_file(ctx: ToolContext, file_id: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(file info, error) - from a chat the file must be granted to that chat first."""
    async with get_sessionmaker()() as db:
        try:
            wf = await store.get_file(db, int(file_id))
        except store.OfficeError:
            return None, {"ok": False, "error": "That office file does not exist (or is in the recycle bin)."}
        if ctx.chat_id is not None:
            from app.services.file_ops import is_granted

            if not await is_granted(db, ctx.chat_id, wf.id):
                return None, {"ok": False, "needs_access": True, "file_id": wf.id,
                              "error": "Not allowed yet: use files.request_access first - the user has to confirm "
                                       "this file in a preview dialog."}
        return store.file_info(wf), None


@tool("office.edit", "Edit an existing document, spreadsheet or slide deck with an instruction (e.g. 'add a summary "
      "section', 'add a Total row', 'add a slide with 3 takeaways', 'use the sunset theme with a misty forest "
      "background', 'put the logo picture on slide 2'). Pictures and background pictures are painted with FLUX (when "
      "available) or taken from the workspace. The AI returns a list of edits applied all-or-nothing (done=true "
      "required) as a new version; one invalid edit means nothing changes.",
      category="office", params=_schema({
          "file_id": {"type": "integer", "minimum": 1},
          "instruction": {"type": "string", "minLength": 2, "maxLength": 2000},
      }, ["file_id", "instruction"]))
async def office_edit(ctx: ToolContext, file_id: int, instruction: str) -> dict[str, Any]:
    info, error = await _office_file(ctx, file_id)
    if error:
        return error
    assert info is not None
    if ctx.job_id:
        try:
            result = await jobs.edit_with_instruction(jobs.Reporter(ctx), file_id=info["id"], instruction=instruction,
                                                      user_id=ctx.user_id, effort=ctx.effort or "medium")
        except Exception as exc:  # noqa: BLE001 - reported to the planner as ok=false
            logger.info("office.edit refused: %s", exc)
            return _failure(exc)
        return {**result, "artifacts": [{"type": "doc", "url": result["url"], "title": info["title"]}],
                "message": f"Edited “{info['title']}”: {result['summary']} (now version {result['version']})."}
    try:
        job_id = await enqueue("office.edit", {"file_id": info["id"], "instruction": instruction[:2000],
                                               "base_version": None},
                               title=f"AI edit: {info['name'][:50]}", user_id=ctx.user_id, chat_id=ctx.chat_id)
    except HTTPException as exc:
        return {"ok": False, "error": str(exc.detail)}
    return {"ok": True, "queued": True, "job_id": job_id, "file_id": info["id"],
            "message": f"The edit of “{info['title']}” is running in the background."}


@tool("office.export", "Export an office file as docx / xlsx / pptx / csv / md / txt / json and keep the copy in the "
      "workspace (documents/, spreadsheets/, presentations/...). Returns a download link.",
      category="office", params=_schema({
          "file_id": {"type": "integer", "minimum": 1},
          "format": {"enum": EXPORT_FORMATS},
      }, ["file_id", "format"]))
async def office_export(ctx: ToolContext, file_id: int, format: str) -> dict[str, Any]:
    info, error = await _office_file(ctx, file_id)
    if error:
        return error
    assert info is not None
    from app.services.workspace import category_for

    try:
        async with get_sessionmaker()() as db:
            wf = await store.get_file(db, info["id"])
            kind = store.kind_of(wf) or "doc"
            content = await store.load(db, wf)
            data, mime, ext = await convert.export_bytes(db, kind, content, format)
            name = f"{store.slug_name(content.get('title') or 'export')}.{ext}"
            folder = category_for(name)
            saved = await store.store_binary(db, folder=folder if folder != "other" else model.KINDS[kind]["folder"],
                                             name=name, data=data, mime=mime.split(";")[0], origin="generated",
                                             author="ai", note=f"Exported from {wf.name} v{wf.version_count}",
                                             dedupe=False, project_id=wf.project_id, user_id=ctx.user_id)
            result = {"file_id": saved.id, "path": saved.path, "name": saved.name, "size": saved.size}
            await jobs.grant_to_chat(db, ctx.chat_id, saved.id)
    except Exception as exc:  # noqa: BLE001 - reported to the planner as ok=false
        return _failure(exc)
    from app.services.realtime import sync

    await sync(ctx.user_id, "file", "create", result["file_id"], {"id": result["file_id"], "path": result["path"],
                                                                  "name": result["name"]})
    download = f"/api/office/files/{info['id']}/export?format={format}"
    return {"ok": True, **result, "format": ext, "source_id": info["id"], "download_url": download,
            "artifacts": [{"type": "file", "url": download, "title": result["name"]}],
            "message": f"Exported “{info['title']}” as {ext.upper()} to {result['path']}."}


# The skill handler lives in app/skills/handlers/; importing it here registers it even when that package is not
# autoloaded.
from app.skills.handlers import document_creator as _document_creator  # noqa: E402,F401
