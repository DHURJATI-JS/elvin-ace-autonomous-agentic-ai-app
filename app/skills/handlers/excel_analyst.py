"""Built-in skill handler ``excel-analyst``: analyses a spreadsheet the user granted to the chat and shows the data
as charts, explains what the data is about and gives suggestions about the data or its topic. Pictures of charts
(``source`` = "image", or an image/PDF file) are read with ``data.chart_from_image`` and re-plotted instead.

Args: ``file_id`` (or ``file_ids``; default: the newest spreadsheet - or chart image - granted to this chat),
``source`` ("sheet" | "image"), optional ``sheet`` and ``question`` (asked about the resulting chart and stored
with it).
"""

from __future__ import annotations

from typing import Any

from app.db.session import get_sessionmaker
from app.services.insights import files_io
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext

__all__ = ["run_excel_analyst"]

IMAGE_SOURCES = {"image", "picture", "photo", "screenshot", "chart", "pdf"}


async def _pick_file(ctx: ToolContext, args: dict[str, Any], purpose: str) -> int | None:
    for key in ("file_id", "fileId", "id"):
        value = args.get(key)
        if value is not None and str(value).isdigit():
            return int(value)
    ids = [int(v) for v in args.get("file_ids") or [] if str(v).isdigit()]
    if ids:
        return ids[0]
    async with get_sessionmaker()() as db:
        granted = await files_io.granted_files(db, ctx.chat_id, purpose)
    return granted[0].id if granted else None


async def _file_ext(file_id: int) -> str:
    from app.models.files import WorkspaceFile

    async with get_sessionmaker()() as db:
        wf = await db.get(WorkspaceFile, file_id)
    return files_io.ext_of(wf.name) if wf is not None else ""


@skill_handler("excel-analyst")
async def run_excel_analyst(ctx: ToolContext, args: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.skills.insights_tools import data_analyze_sheet, data_chart_from_image, viz_ask

    args = dict(args or {})
    wants_image = str(args.get("source") or "").strip().lower() in IMAGE_SOURCES
    file_id = await _pick_file(ctx, args, "image" if wants_image else "sheet")
    if file_id is None and not wants_image:  # maybe the user attached a picture of a chart
        file_id = await _pick_file(ctx, {}, "image")
        wants_image = file_id is not None
    if file_id is None:
        return {"ok": False, "needs": "file",
                "error": "Attach a spreadsheet (xlsx, csv or tsv) or a picture of a chart, or grant access to one "
                         "first (files.request_access) - then I can analyse it."}
    ext = await _file_ext(file_id)
    if ext in files_io.PURPOSES["image"] and ext not in files_io.SHEET_EXT:
        wants_image = True
    if wants_image:
        result = await data_chart_from_image(ctx, file_id)
    else:
        sheet = args.get("sheet")
        result = await data_analyze_sheet(ctx, file_id, sheet=str(sheet) if sheet else None)
    question = str(args.get("question") or "").strip()
    if question and result.get("ok") and result.get("viz_id"):
        answer = await viz_ask(ctx, int(result["viz_id"]), question[:2000])
        result["question"] = question
        result["answer"] = answer.get("answer") if answer.get("ok") else None
        if not answer.get("ok"):
            result["answer_error"] = answer.get("error") or answer.get("answer")
    return result
