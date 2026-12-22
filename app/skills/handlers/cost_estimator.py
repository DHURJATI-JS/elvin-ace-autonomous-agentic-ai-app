"""Built-in skill handler ``cost-estimator`` (idea from the user's ai-cost-estimator-from-drawings project):

* machine / technical drawings (image or PDF) -> components -> clarifying questions when unsure -> web price
  research -> low / likely / high cost range with sources;
* receipt photos / PDFs -> a clean spreadsheet (all-or-nothing).

Args: ``file_id`` (drawing) or ``file_ids`` (receipts), ``mode`` (drawing | receipts), ``answers`` ({question:
answer}), ``force``, ``currency``, ``quantity``, ``notes``, ``estimate_id``. Without ids the files granted to the chat
are used (newest drawing, or every granted receipt image/PDF).
"""

from __future__ import annotations

from typing import Any

from app.db.session import get_sessionmaker
from app.services.insights import files_io
from app.skills import routing
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext

__all__ = ["run_cost_estimator"]

TEXT_KEYS = ("request", "instruction", "prompt", "query", "text", "goal", "task", "message", "user_text")


def _text(args: dict[str, Any], ctx: ToolContext | None) -> str:
    for key in TEXT_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    extra = (ctx.extra if ctx else {}) or {}
    value = extra.get("user_text") if isinstance(extra, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _ids(value: Any) -> list[int]:
    if isinstance(value, (list, tuple)):
        return [int(v) for v in value if str(v).isdigit()]
    if value is not None and str(value).isdigit():
        return [int(value)]
    return []


def infer_mode(text: str) -> str:
    """Receipts into a sheet, or a drawing to price; the words are in skills/builtin/cost-estimator.md ("phrases")."""
    return "receipts" if routing.rules("cost-estimator").phrases["receipts"].search(text) else "drawing"


@skill_handler("cost-estimator")
async def run_cost_estimator(ctx: ToolContext, args: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.skills.insights_tools import estimate_from_drawing, receipts_to_sheet

    args = dict(args or {})
    text = _text(args, ctx)
    mode = str(args.get("mode") or infer_mode(text))
    file_ids = _ids(args.get("file_ids"))
    file_id = _ids(args.get("file_id"))
    if mode == "receipts" or len(file_ids) > 1:
        ids = file_ids or file_id
        if not ids:
            async with get_sessionmaker()() as db:
                ids = [f.id for f in await files_io.granted_files(db, ctx.chat_id, "receipt")][:30]
        if not ids:
            return {"ok": False, "needs": "files", "error": "Attach the receipt photos or PDFs (or grant access to "
                                                            "them) and I will build the spreadsheet."}
        return await receipts_to_sheet(ctx, ids[:30])
    target = (file_id or file_ids or [None])[0]
    if target is None:
        async with get_sessionmaker()() as db:
            granted = await files_io.granted_files(db, ctx.chat_id, "drawing")
        target = granted[0].id if granted else None
    if target is None:
        return {"ok": False, "needs": "file", "error": "Attach the drawing (image or PDF) or grant access to it first."}
    answers = args.get("answers") if isinstance(args.get("answers"), dict) else None
    return await estimate_from_drawing(
        ctx, target, answers={str(k)[:300]: str(v)[:500] for k, v in (answers or {}).items()},
        force=bool(args.get("force")), currency=str(args.get("currency") or "USD")[:3].upper(),
        quantity=int(args.get("quantity") or 1), notes=str(args.get("notes") or "")[:600],
        estimate_id=int(args["estimate_id"]) if str(args.get("estimate_id") or "").isdigit() else None)
