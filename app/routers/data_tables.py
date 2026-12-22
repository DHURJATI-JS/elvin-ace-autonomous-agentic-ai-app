"""The "Tables" section of the Memory page (/memory#tables): every stored data table - made by the AI in a chat or
uploaded by the user, the tables of API keys included - with a sortable, paged view, inline editing, CSV export and
deleting.

Pages of rows are sorted and filtered on the server (the values are encrypted, so in Python:
app/services/data_tables.py).
Deleting is only called after the page's confirmation dialog. Every change reaches all devices (``sync("data_table")``).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.guards import page, page_args
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.table_models import DataTable, DataTableRow
from app.services import data_tables as dt
from app.services import table_values as tv
from app.services.notifications import audit
from app.services.realtime import sync

router = APIRouter(tags=["tables"])
ENTITY = "data_table"
Cell = str | float | bool | None


async def _table(db: AsyncSession, table_id: int) -> DataTable:
    table = await db.get(DataTable, table_id)
    if table is None:
        raise HTTPException(404, "This table does not exist any more.")
    return table


def _refused(exc: Exception) -> HTTPException:
    return HTTPException(400, str(exc)[:500])


def _row(table: DataTable, row_id: int, cells: list[Any]) -> dict[str, Any]:
    """``raw`` is what an edit field starts with, ``cells`` what the table shows."""
    return {"id": row_id, "cells": [tv.shown(v, c) for v, c in zip(cells, table.columns, strict=True)],
            "raw": [tv.shown(v, c) if c["type"] != tv.CURRENCY or v is None else tv.plain_number(v)
                    for v, c in zip(cells, table.columns, strict=True)]}


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


# =========================================================================== reading
@router.get("/api/tables")
async def api_tables(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 20) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=20)
    tables = await dt.list_tables(db, None)
    return page(await dt.table_dicts(db, tables[off:off + lim]), off, lim, len(tables) > off + lim, total=len(tables))


@router.get("/api/tables/{table_id}")
async def api_table(table_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return (await dt.table_dicts(db, [await _table(db, table_id)]))[0]


@router.get("/api/tables/{table_id}/rows")
async def api_rows(table_id: int, user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 25,
                   sort: int | None = None, descending: bool = False, q: str = "") -> dict[str, Any]:
    """``sort``: the position of a column (left out = the order the rows were added)."""
    off, lim = page_args(offset, limit, default=25)
    table = await _table(db, table_id)
    if sort is not None and not 0 <= sort < len(table.columns):
        raise HTTPException(400, "There is no such column.")
    rows = dt.sort_rows(table, await dt.load_rows(db, table), sort, descending)
    wanted = " ".join(q.casefold().split())[:200]
    if wanted:
        rows = [r for r in rows if any(wanted in tv.shown(v, c).casefold()
                                       for v, c in zip(r[1], table.columns, strict=True))]
    shown = [_row(table, i, cells) for i, cells, _ in rows[off:off + lim]]
    return page(shown, off, lim, len(rows) > off + lim, total=len(rows))


@router.get("/api/tables/{table_id}/export.csv")
async def api_export(table_id: int, user: CurrentUser, db: DbSession) -> Response:
    table = await _table(db, table_id)
    name = quote(table.name.replace("/", "-").replace("\\", "-") + ".csv")
    return Response("\ufeff" + await dt.export_csv(db, table), media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f"attachment; filename=\"table-{table.id}.csv\"; filename*=UTF-8''{name}",
        "Cache-Control": "no-store"})


# =========================================================================== changing
class ImportIn(BaseModel):
    file_id: int = Field(ge=1)
    name: str | None = Field(default=None, max_length=120)
    sheet: str | None = Field(default=None, max_length=120)


class TablePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=300)


class RowIn(BaseModel):
    cells: list[Cell] = Field(min_length=1, max_length=200)


class CellPatch(BaseModel):
    column: int = Field(ge=0)
    value: Cell = None


@router.post("/api/tables/import")
async def api_import(body: ImportIn, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Store a spreadsheet the user uploaded (``POST /api/data/upload``: checked and virus-scanned) as a table."""
    loc = await dt.user_locale()
    try:
        table, _, notes = await dt.import_file(db, loc, body.file_id, name=body.name, sheet=body.sheet)
    except (ValueError, LookupError, PermissionError) as exc:
        raise _refused(exc) from exc
    await db.commit()
    await sync(user.id, ENTITY, "create", table.id, {"name": table.name})
    return {**(await dt.table_dicts(db, [table]))[0], "notes": notes}


@router.patch("/api/tables/{table_id}")
async def api_rename(table_id: int, body: TablePatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    table = await _table(db, table_id)
    try:
        await dt.rename(db, table, name=body.name, description=body.description)
    except dt.TableError as exc:
        raise _refused(exc) from exc
    await db.commit()
    await sync(user.id, ENTITY, "update", table.id, {"name": table.name})
    return (await dt.table_dicts(db, [table]))[0]


@router.post("/api/tables/{table_id}/rows")
async def api_add_row(table_id: int, body: RowIn, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    loc = await dt.user_locale()
    table = await _table(db, table_id)
    try:
        row = (await dt.add_rows(db, loc, table, [list(body.cells)]))[0]
    except dt.TableError as exc:
        raise _refused(exc) from exc
    await db.commit()
    await sync(user.id, ENTITY, "update", table.id, {"name": table.name})
    return _row(table, row.id, row.cells)


@router.patch("/api/tables/{table_id}/rows/{row_id}")
async def api_edit_cell(table_id: int, row_id: int, body: CellPatch, user: CurrentUser,
                        db: DbSession) -> dict[str, Any]:
    loc = await dt.user_locale()
    table = await _table(db, table_id)
    if body.column >= len(table.columns):
        raise HTTPException(400, "There is no such column.")
    try:
        rows = await dt.change_rows(db, loc, table, [row_id], {body.column: body.value})
    except dt.TableError as exc:
        raise _refused(exc) from exc
    if not rows:
        raise HTTPException(404, "This row does not exist any more.")
    await db.commit()
    await sync(user.id, ENTITY, "update", table.id, {"name": table.name})
    return _row(table, rows[0].id, rows[0].cells)


# =========================================================================== deleting (after the page's dialog)
@router.delete("/api/tables/{table_id}/rows/{row_id}")
async def api_delete_row(table_id: int, row_id: int, request: Request, user: CurrentUser,
                         db: DbSession) -> dict[str, Any]:
    table = await _table(db, table_id)
    row = await db.get(DataTableRow, row_id)
    if row is None or row.table_id != table.id:
        raise HTTPException(404, "This row does not exist any more.")
    await dt.delete_rows(db, table, [row_id])
    await db.commit()
    await audit("table.row_delete", f"table #{table_id}", {"row": row_id}, ip=_ip(request))
    await sync(user.id, ENTITY, "update", table_id, {"name": table.name})
    return {"ok": True, "id": row_id}


@router.delete("/api/tables/{table_id}")
async def api_delete_table(table_id: int, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    table = await _table(db, table_id)
    rows = await dt.drop(db, table)
    await db.commit()
    await audit("table.delete", f"table #{table_id}", {"rows": rows}, ip=_ip(request))
    await sync(user.id, ENTITY, "delete", table_id)
    return {"ok": True, "id": table_id, "rows": rows}
