"""``tables.*`` tools (docs/TOOLS.md "tables" row): the user's own data tables, in every chat.

``tables.create`` · ``tables.add_rows`` · ``tables.query`` · ``tables.update_rows`` · ``tables.delete_rows`` [A] ·
``tables.drop`` [A] · ``tables.list`` · ``tables.import_file`` (an attached CSV / Excel file)

Values are checked against the column types and filters are compared by type (app/services/data_tables.py); a wrong cell
saves nothing and says why. Which tables a chat may use comes from the chat itself (the user's, or those of its API
key), never from an argument. Deleting always asks: the planner before the step, and these tools every other caller -
with the rows that would go. Results start with ``summary``, the sentence with the numbers the answer is built on.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker
from app.models.table_models import DataTable
from app.services import data_tables as dt
from app.services import table_requests as requests
from app.services import table_values as tv
from app.services.approvals import approval_executor, create_approval
from app.services.realtime import sync
from app.skills import tools as registry
from app.skills.tools import ToolContext, tool

logger = logging.getLogger(__name__)

ENTITY = "data_table"
APPROVAL_KIND = "tables.delete"
PAGE = "/memory#tables"
_TABLE = {"type": "string", "maxLength": 120, "description": "the table's name"}
_VALUE: dict[str, Any] = {"type": ["string", "number", "boolean", "null"]}
_ROWS = {"type": "array", "maxItems": 2000, "items": {"type": ["object", "array"]},
         "description": "each row: {column: value}, or the values in column order"}
_WHICH: dict[str, Any] = {
    "filters": {"description": "[{column, op, value}] - all must fit; op: " + ", ".join(dt.OPS), "anyOf": [
        {"type": "array", "maxItems": 10, "items": {"type": "object", "properties": {
            "column": {"type": ["string", "null"], "maxLength": 80}, "op": {"type": "string", "maxLength": 20},
            "value": {"type": ["string", "number", "boolean", "null", "array"]}}, "additionalProperties": False}},
        {"type": "object"}]},
    "mentions": {"type": "string", "maxLength": 120, "description": "rows with these words in a text column"}}
_IDS = {"type": "array", "maxItems": 200, "items": {"type": "integer"}, "description": "row numbers from tables.query"}


def _schema(props: dict[str, Any], required: Sequence[str] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


async def _run(ctx: ToolContext, work: Callable[[AsyncSession, dt.Locale, dt.Scope], Awaitable[dict[str, Any]]],
               *, change: str | None = None) -> dict[str, Any]:
    """Run ``work`` in one transaction in this chat's scope: committed as a whole, or an honest ``{"ok": False}``.
    ``change`` names the sync event of a write ("create" | "update" | "delete")."""
    try:
        loc = await dt.user_locale()
        scope = await dt.scope_of_chat(ctx.chat_id)
        async with get_sessionmaker()() as db:
            out = await work(db, loc, scope)
            await db.commit()
    except HTTPException as exc:  # a limit (app/core/limits.py)
        return {"ok": False, "error": str(exc.detail), "retryable": False}
    except (ValueError, LookupError, PermissionError) as exc:  # TableError, a wrong value, a file that is not granted
        return {"ok": False, "error": str(exc)[:500]}
    if change:
        await sync(ctx.user_id, ENTITY, change, out.get("table_id"), {"name": out.get("table")})
    return out


async def _pick(db: AsyncSession, scope: dt.Scope, name: str | None, *, write: bool = False) -> DataTable:
    table = dt.pick_table(await dt.list_tables(db, scope), name)
    if write and table.api_key_id != scope.api_key_id:
        raise dt.TableError(f"“{table.name}” is shared with this API key for reading only: changing it is not allowed.")
    return table


def _count(rows: int) -> str:
    return f"{rows:,} row{'s' if rows != 1 else ''}"


def _link(table: DataTable) -> dict[str, Any]:
    return {"type": "link", "url": f"{PAGE}-{table.id}", "title": f"Table: {table.name}"}


def _rows(table: DataTable, rows: Sequence[dt.Row]) -> dict[str, str]:
    """``{"12": "rent | USD 500.00"}``: the row's number and its values in column order - short, for the prompt."""
    def line(cells: Sequence[Any]) -> str:
        return " | ".join(tv.one_line(tv.shown(v, c), 80) or "-" for v, c in zip(cells, table.columns, strict=True))

    return {str(i): line(cells) for i, cells, _ in rows}


def _used(scope: dt.Scope) -> str:
    if scope.api_key_id is not None:
        return "Only the chats of this API key can use it."
    return "It can be used in every chat and seen, changed or deleted on the Memory page."


def _header(table: DataTable) -> str:
    return " | ".join(c["name"] for c in table.columns)


# =========================================================================== creating and filling
@tool("tables.create", "Store data the user wants to KEEP as a new table: name, columns [{name, type}], rows [[..]]. "
      "It works in every chat. Types: text, number, date, currency, yes/no (found from the values when left out).",
      category="tables", params=_schema({
          "name": {"type": "string", "minLength": 1, "maxLength": 120},
          "columns": {"type": "array", "maxItems": 200, "items": {"anyOf": [
              {"type": "string", "maxLength": 120},
              {"type": "object", "required": ["name"], "additionalProperties": False, "properties": {
                  "name": {"type": "string", "maxLength": 120}, "type": {"type": "string", "maxLength": 30},
                  "currency": {"type": ["string", "null"], "maxLength": 8}}}]}},
          "rows": _ROWS,
          "text": {"type": "string", "maxLength": 8000, "description": "instead of rows: the list or table as written"},
          "description": {"type": "string", "maxLength": 300}}, ["name"]))
async def tables_create(ctx: ToolContext, name: str, columns: list[Any] | None = None, rows: list[Any] | None = None,
                        text: str | None = None, description: str = "") -> dict[str, Any]:
    async def work(db: AsyncSession, loc: dt.Locale, scope: dt.Scope) -> dict[str, Any]:
        specs, values = list(columns or []), list(rows or [])
        if not values and (text or "").strip():
            found = requests.read_text(text or "", name, specs)
            if found is None:
                raise dt.TableError("That text could not be read as rows. Give the rows one by one.")
            specs, values = found
        table, count, notes = await dt.create(db, loc, name=name, columns=specs, rows=values, description=description,
                                              chat_id=ctx.chat_id, scope=scope)
        listed = await dt.run_query(db, loc, table, limit=20)
        kinds = ", ".join(f"{c['name']} ({c.get('currency') or c['type']})" for c in table.columns)
        out = {"ok": True, "summary": f"Saved the new table “{table.name}” with {_count(count)}. Columns: {kinds}. "
               + _used(scope),
               "table": table.name, "table_id": table.id, "row_count": count, "columns": _header(table),
               "rows": _rows(table, listed.rows), "totals": listed.money_totals, "artifacts": [_link(table)]}
        return {**out, "notes": notes} if notes else out

    return await _run(ctx, work, change="create")


@tool("tables.add_rows", "Add rows to a saved table: rows [{\"Category\": \"coffee\", \"Amount\": 4.5}]. One wrong "
      "value and nothing is added.", category="tables",
      params=_schema({"table": _TABLE, "rows": _ROWS, "text": {"type": "string", "maxLength": 8000}}, ["table"]))
async def tables_add_rows(ctx: ToolContext, table: str, rows: list[Any] | None = None,
                          text: str | None = None) -> dict[str, Any]:
    async def work(db: AsyncSession, loc: dt.Locale, scope: dt.Scope) -> dict[str, Any]:
        target = await _pick(db, scope, table, write=True)
        values = list(rows or [])
        if not values and (text or "").strip():
            found = requests.read_text(text or "", target.name, target.columns)
            values = found[1] if found else []
        added = await dt.add_rows(db, loc, target, values)
        total = (await dt.row_counts(db, [target])).get(target.id, 0)
        listed = "; ".join(r.text for r in added[:5]) + (f" and {len(added) - 5} more" if len(added) > 5 else "")
        return {"ok": True, "summary": f"Added {_count(len(added))} to “{target.name}”: {listed}. It has "
                f"{_count(total)} now.", "table": target.name, "table_id": target.id, "added": len(added),
                "row_count": total, "ids": [r.id for r in added[:50]], "artifacts": [_link(target)]}

    return await _run(ctx, work, change="update")


@tool("tables.import_file", "Save an attached spreadsheet (CSV or Excel) as a table; column types are found from the "
      "values. The file must be attached to this chat.", category="tables",
      params=_schema({"file_id": {"type": "integer", "minimum": 1}, "name": {"type": "string", "maxLength": 120},
                      "sheet": {"type": "string", "maxLength": 120}}, ["file_id"]))
async def tables_import_file(ctx: ToolContext, file_id: int, name: str | None = None,
                             sheet: str | None = None) -> dict[str, Any]:
    async def work(db: AsyncSession, loc: dt.Locale, scope: dt.Scope) -> dict[str, Any]:
        table, count, notes = await dt.import_file(db, loc, file_id, name=name, sheet=sheet, chat_id=ctx.chat_id or 0,
                                                   scope=scope)
        listed = await dt.run_query(db, loc, table, limit=5)
        kinds = ", ".join(f"{c['name']} ({c.get('currency') or c['type']})" for c in table.columns)
        out = {"ok": True, "summary": f"Saved “{table.source_name}” as the table “{table.name}” with {_count(count)}. "
               f"Columns: {kinds}. " + _used(scope),
               "table": table.name, "table_id": table.id, "row_count": count, "columns": _header(table),
               "first_rows": _rows(table, listed.rows), "totals": listed.money_totals, "artifacts": [_link(table)]}
        return {**out, "notes": notes} if notes else out

    return await _run(ctx, work, change="create")


# =========================================================================== reading
@tool("tables.query", "Read a saved table: filters, mentions, period, group_by, calc (sum, average, min, max, count), "
      "sort, chart, or search by meaning. The only source for questions about the user's tables.", category="tables",
      params=_schema({
          "table": _TABLE, **_WHICH,
          "period": {"type": "string", "maxLength": 80,
                     "description": "March 2026, last month, 2026-03-01 to 2026-03-15"},
          "date_from": {"type": "string", "maxLength": 40}, "date_to": {"type": "string", "maxLength": 40},
          "group_by": {"description": "a column, or day / week / month / year", "anyOf": [
              {"type": "string", "maxLength": 80},
              {"type": "array", "maxItems": 2, "items": {"type": "string", "maxLength": 80}}]},
          "calc": {"description": "sum | average | min | max | count", "anyOf": [
              {"type": "string", "maxLength": 20},
              {"type": "array", "maxItems": 5, "items": {"type": "string", "maxLength": 20}}]},
          "column": {"type": "string", "maxLength": 80, "description": "the column to calculate"},
          "sort": {"type": "string", "maxLength": 80}, "descending": {"type": "boolean"},
          "limit": {"type": "integer", "minimum": 1, "maximum": 50},
          "search": {"type": "string", "maxLength": 300, "description": "find rows by meaning instead"},
          "chart": {"type": "string", "enum": ["auto", "bar", "line", "pie", "doughnut", "area"]}}))
async def tables_query(ctx: ToolContext, table: str | None = None, filters: Any = None, mentions: str | None = None,
                       period: str | None = None, date_from: str | None = None, date_to: str | None = None,
                       group_by: Any = None, calc: Any = None, column: str | None = None, sort: str | None = None,
                       descending: bool | None = None, limit: int = 20, search: str | None = None,
                       chart: str | None = None) -> dict[str, Any]:
    drawn: dict[str, Any] = {}

    async def work(db: AsyncSession, loc: dt.Locale, scope: dt.Scope) -> dict[str, Any]:
        tables = await dt.list_tables(db, scope)
        if search and search.strip():
            return await _search(db, [dt.pick_table(tables, table)] if table else tables, search, limit)
        target = dt.pick_table(tables, table)
        groups = group_by
        if chart and not groups:  # a chart of plain rows: one bar per name
            groups = next((c["name"] for c in target.columns if c["type"] == tv.TEXT), "month")
        found = await dt.run_query(db, loc, target, filters=filters, mentions=mentions, period=period,
                                   date_from=date_from, date_to=date_to, group_by=groups, calc=calc, column=column,
                                   sort=sort, descending=descending, limit=limit)
        if chart:
            drawn.update(chart=dt.chart_of(found, chart), title=target.name, insight=dt.summary(found),
                         data={"table": target.name, "groups": found.groups[:60]})
        out = _answer(found)
        if mentions and not found.matched and found.total:  # no row says "food", but one says "groceries"
            near = await dt.search_rows(db, [target], mentions, 5)
            if near:
                out["not_counted_but_closest_by_meaning"] = {str(row.id): row.text for _, row, _ in near}
        return out

    out = await _run(ctx, work)
    return await _draw(ctx, out, drawn) if chart and out.get("ok") else out


def _answer(found: dt.Result) -> dict[str, Any]:
    table = found.table
    out: dict[str, Any] = {"ok": True, "summary": dt.summary(found), "table": table.name, "matched": found.matched,
                           "of": found.total}
    if found.groups:
        shown = found.groups[:40]
        out["by"] = " · ".join(found.group_names)
        out["groups"] = {g["key"]: ", ".join(f"{calc} {dt.value_text(found, calc, g[calc])}" for calc in found.totals)
                         for g in shown}
        if len(found.groups) > len(shown):
            out["more"] = f"{len(found.groups) - len(shown)} more groups are not listed"
    else:
        out["columns"], out["rows"] = _header(table), _rows(table, found.rows)
        if found.matched > len(found.rows):
            out["more"] = f"Only the first {len(found.rows)} of {found.matched} rows are listed; the totals cover all."
    if found.notes:
        out["notes"] = found.notes[:3]
    out["artifacts"] = [_link(table)]
    return out


async def _search(db: AsyncSession, tables: list[DataTable], text: str, limit: int) -> dict[str, Any]:
    hits = await dt.search_rows(db, tables, text, limit)
    if not hits:
        return {"ok": True, "summary": f"No row fits “{tv.one_line(text, 80)}”.", "matched": 0}
    by_table: dict[str, dict[str, str]] = {}
    for table, row, _score in hits:
        by_table.setdefault(table.name, {})[str(row.id)] = row.text
    return {"ok": True, "summary": f"{len(hits)} row{'s' if len(hits) != 1 else ''} fit “{tv.one_line(text, 80)}” best "
            f"(by meaning, best first) in {', '.join(f'“{n}”' for n in by_table)}.", "matched": len(hits),
            "rows": by_table, "artifacts": [_link(t) for t in {h[0].id: h[0] for h in hits}.values()][:3]}


async def _draw(ctx: ToolContext, out: dict[str, Any], drawn: dict[str, Any]) -> dict[str, Any]:
    """Save the chart with the app's chart tools; the numbers are the ones just calculated."""
    from app.services.insights import viz

    if not drawn.get("chart"):
        return {**out, "notes": [*out.get("notes", []), "There was nothing to draw a chart from."]}
    try:
        saved = await viz.save_viz(title=drawn["title"], source_kind="data", chart=drawn["chart"], data=drawn["data"],
                                   insight=drawn["insight"], chat_id=ctx.chat_id, user_id=ctx.user_id)
    except (ValueError, HTTPException) as exc:
        return {**out, "notes": [*out.get("notes", []), f"The chart could not be made: {getattr(exc, 'detail', exc)}"]}
    chart = {"type": "chart", "url": saved["url"], "title": saved["title"], "viz_id": saved["id"]}
    return {**out, "chart": "shown under the reply", "viz_id": saved["id"], "artifacts": [chart, *out["artifacts"]]}


@tool("tables.list", "The user's saved tables: names, columns, number of rows and when they were last changed.",
      category="tables", params=_schema({}))
async def tables_list(ctx: ToolContext) -> dict[str, Any]:
    async def work(db: AsyncSession, loc: dt.Locale, scope: dt.Scope) -> dict[str, Any]:
        tables = await dt.list_tables(db, scope)
        counts = await dt.row_counts(db, tables)
        listed = {t.name: f"{_count(counts.get(t.id, 0))}; columns: {', '.join(c['name'] for c in t.columns[:12])}; "
                  f"changed {t.updated_at:%Y-%m-%d}" + ("; from a file" if t.source == "upload" else "")
                  for t in tables[:50]}
        return {"ok": True, "summary": f"{len(tables)} saved table{'s' if len(tables) != 1 else ''}" + (
                    f": {', '.join(listed)}."[:350] if listed else " yet: say “store my monthly budget: rent 500, food "
                    "300” or attach a sheet and say “save this as a table”."),
                "count": len(tables), "tables": listed,
                "artifacts": [{"type": "link", "url": PAGE, "title": "Your tables"}] if tables else []}

    return await _run(ctx, work)


# =========================================================================== changing and deleting
async def _which(db: AsyncSession, loc: dt.Locale, table: DataTable, filters: Any, mentions: str | None,
                 ids: list[int] | None) -> dt.Result:
    """The rows a change or a delete is about; without any condition nothing is touched."""
    if not filters and not (mentions or "").strip() and not ids:
        raise dt.TableError("Say which rows: filters, words they mention, or their numbers.")
    found = await dt.run_query(db, loc, table, filters=filters, mentions=mentions, limit=dt.LIMITS["data_table_rows"])
    if ids:
        found.rows = [r for r in found.rows if r[0] in set(ids)]
    if not found.rows:
        raise dt.TableError(" ".join([f"No row of “{table.name}” fits, so nothing was changed.", *found.notes[:1]]))
    return found


@tool("tables.update_rows", "Change rows of a saved table: values {column: new value} for the rows that fit filters or "
      "mentions. Several rows are changed only with all = true.", category="tables", params=_schema({
          "table": _TABLE, "values": {"type": "object", "minProperties": 1, "additionalProperties": _VALUE}, **_WHICH,
          "ids": _IDS, "all": {"type": "boolean", "description": "the user wants every row that fits changed"}},
          ["table", "values"]))
async def tables_update_rows(ctx: ToolContext, table: str, values: dict[str, Any], filters: Any = None,
                             mentions: str | None = None, ids: list[int] | None = None,
                             all: bool = False) -> dict[str, Any]:
    async def work(db: AsyncSession, loc: dt.Locale, scope: dt.Scope) -> dict[str, Any]:
        target = await _pick(db, scope, table, write=True)
        found = await _which(db, loc, target, filters, mentions, ids)
        if len(found.rows) > 1 and not all and len(found.rows) != len(ids or []):
            listed = "; ".join(f"#{i} {text}" for i, text in list(_rows(target, found.rows).items())[:8])
            raise dt.TableError(f"{len(found.rows)} rows fit, so nothing was changed: {listed}. Say which one, or that "
                                "all of them should change.")
        changed = await dt.change_rows(db, loc, target, [r[0] for r in found.rows], values)
        return {"ok": True, "summary": f"Changed {_count(len(changed))} of "
                f"“{target.name}”. Now: " + "; ".join(r.text for r in changed[:5]), "table": target.name,
                "table_id": target.id, "changed": len(changed), "artifacts": [_link(target)]}

    return await _run(ctx, work, change="update")


async def _ask_first(ctx: ToolContext, table: DataTable, rows: dict[str, str] | None, count: int) -> dict[str, Any]:
    """Deleting for a caller that was not approved yet: an approval that lists what goes. Its executor deletes exactly
    that - these row numbers of this table - and nothing is deleted without it."""
    what = f"the table “{table.name}” with its {_count(count)}" if rows is None else \
        f"{_count(count)} of “{table.name}”"
    listed = "" if rows is None else "\n".join(f"- {text}" for text in list(rows.values())[:20]) + (
        f"\n- and {count - 20} more" if count > 20 else "")
    appr = await create_approval(
        APPROVAL_KIND, f"Delete {what}"[:200], f"This deletes {what}. It cannot be undone.\n\n{listed}\n\nNothing is "
        "deleted unless you approve.", payload={"table_id": table.id, "name": table.name,
                                                "ids": None if rows is None else [int(i) for i in rows]},
        preview={"text": listed or _header(table)}, risk="medium", chat_id=ctx.chat_id, skill=ctx.skill,
        user_id=ctx.user_id, ttl_s=6 * 3600)
    return {"ok": True, "done": False, "pending_approval": True, "status": "awaiting_approval", "approval_id": appr.id,
            "message": f"Waiting for your approval to delete {what}. Nothing has been deleted."}


@approval_executor(APPROVAL_KIND)
async def _delete_approved(db: AsyncSession, approval: Any) -> dict[str, Any]:
    payload = approval.payload or {}
    table = await db.get(DataTable, int(payload.get("table_id") or 0))
    if table is None:
        return {"ok": False, "error": "That table does not exist any more - nothing was deleted."}
    ids = payload.get("ids")
    count = await dt.drop(db, table) if ids is None else await dt.delete_rows(db, table, [int(i) for i in ids])
    await db.commit()
    await sync(None, ENTITY, "delete" if ids is None else "update", payload["table_id"], {"name": payload.get("name")})
    return {"ok": True, "deleted": count, "message": f"Deleted {_count(count)} of “{payload.get('name')}”." if ids else
            f"Deleted the table “{payload.get('name')}” with its {_count(count)}."}


@tool("tables.delete_rows", "Delete the rows of a saved table that fit filters or mentions (asks the user first).",
      category="tables", risk="medium", confirm=True,
      params=_schema({"table": _TABLE, **_WHICH, "ids": _IDS}, ["table"]))
async def tables_delete_rows(ctx: ToolContext, table: str, filters: Any = None, mentions: str | None = None,
                             ids: list[int] | None = None) -> dict[str, Any]:
    args = {"table": table, "filters": filters, "mentions": mentions, "ids": ids}
    approved = await registry.preapproval(ctx, "tables.delete_rows", args) is not None
    asked: list[Any] = []

    async def work(db: AsyncSession, loc: dt.Locale, scope: dt.Scope) -> dict[str, Any]:
        target = await _pick(db, scope, table, write=True)
        found = await _which(db, loc, target, filters, mentions, ids)
        rows = _rows(target, found.rows)
        if not approved:
            asked[:] = [target, rows, len(rows)]
            return {}
        count = await dt.delete_rows(db, target, [r[0] for r in found.rows])
        left = (await dt.row_counts(db, [target])).get(target.id, 0)
        return {"ok": True, "summary": f"Deleted {_count(count)} of “{target.name}”: "
                + "; ".join(list(rows.values())[:8]) + f". It has {_count(left)} now.", "table": target.name,
                "table_id": target.id, "deleted": count, "row_count": left, "artifacts": [_link(target)]}

    out = await _run(ctx, work, change="update" if approved else None)
    return await _ask_first(ctx, *asked) if asked else out


@tool("tables.drop", "Delete a saved table with all of its rows (asks the user first; it cannot be undone).",
      category="tables", risk="medium", confirm=True, params=_schema({"table": _TABLE}, ["table"]))
async def tables_drop(ctx: ToolContext, table: str) -> dict[str, Any]:
    approved = await registry.preapproval(ctx, "tables.drop", {"table": table}) is not None
    asked: list[Any] = []

    async def work(db: AsyncSession, loc: dt.Locale, scope: dt.Scope) -> dict[str, Any]:
        target = await _pick(db, scope, table, write=True)
        if not approved:
            asked[:] = [target, None, (await dt.row_counts(db, [target])).get(target.id, 0)]
            return {}
        name, ident = target.name, target.id
        count = await dt.drop(db, target)
        return {"ok": True, "summary": f"Deleted the table “{name}” with its {_count(count)}.",
                "table": name, "table_id": ident, "deleted": count}

    out = await _run(ctx, work, change="delete" if approved else None)
    return await _ask_first(ctx, *asked) if asked else out


# =========================================================================== the planner's "tables" intent
INTENT_TOOLS = ["tables.query", "tables.create", "tables.add_rows", "tables.update_rows", "tables.delete_rows",
                "tables.drop", "tables.list", "tables.import_file", "viz.create"]
_LABELS = {
    "tables.create": "Saving the table “{name}”…", "tables.add_rows": "Adding to your table “{table}”…",
    "tables.import_file": "Saving the attached sheet as a table…", "tables.query": "Looking in your table “{table}”…",
    "tables.list": "Listing your saved tables…", "tables.update_rows": "Changing rows of “{table}”…",
    "tables.delete_rows": "Deleting rows from the table “{table}”…",
    "tables.drop": "Deleting the table “{table}” and all of its rows…"}
#: "I've saved / added / deleted ..." is true only when one of these ran (planner.CLAIM_TOOLS).
_SAVES, _ADDS = ("tables.create", "tables.import_file", "tables.add_rows"), ("tables.add_rows", "tables.create")
_DELETES = ("tables.delete_rows", "tables.drop")
_CLAIMS: dict[str, tuple[str, ...]] = {
    "created": _SAVES, "saved": _SAVES, "stored": _SAVES, "added": _ADDS, "noted": _ADDS, "entered": _ADDS,
    "deleted": _DELETES, "removed": _DELETES, "erased": _DELETES, "generated": ("tables.query", "tables.create")}


def _register_planner_intent() -> None:
    """Offer the tables to the planner. In Python, because its rules need the names of the user's tables; what a skill's
    requests are is in the skill file (app/skills/routing.py)."""
    from app.services import api_scope

    api_scope.NEEDS.setdefault("tables.", ())  # a key's own tables; the user's are kept apart by scope_of_chat
    try:
        from app.services import planner
    except Exception:  # the tools work without the planner (scripts, tests)
        logger.debug("planner not importable - no tables intent", exc_info=True)
        return
    if not any(name == "tables" for name, _rule in planner.INTENT_RULES):
        planner.INTENT_RULES.append(("tables", requests.TABLE_RULE))
    planner.ALWAYS_ACTION.add("tables")
    planner.INTENT_TOOLS.setdefault("tables", list(INTENT_TOOLS))
    planner.STEP_LABELS.update(_LABELS)
    planner.READ_TOOLS.update({"tables.query", "tables.list"})  # the answer is written from their numbers
    planner.WRITE_TOOLS.update({"tables.create", "tables.add_rows"})  # never offered for "show ..." and "delete ..."
    for verb, names in _CLAIMS.items():
        family = planner.CLAIM_TOOLS.setdefault(verb, [])
        family.extend(n for n in names if n not in family)


_register_planner_intent()
