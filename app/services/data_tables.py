"""The user's own data tables: "store my monthly budget", "save this sheet as a table", "what did I spend on food in
March?" - in every chat, until the user deletes the table on the Memory page (or asks for it and confirms).

* A table has typed columns (text, number, date, currency, yes/no). Every value is checked against its column's type and
  a write is all-or-nothing: one wrong cell and nothing is saved, with the reason in plain words (:class:`TableError`).
* Names, columns and values are encrypted, so :func:`run_query` filters, groups and adds up the decrypted rows of one
  table in Python. Filters are ``{column, op, value}`` compared by type - no text ever becomes SQL or code.
* Each row has a short text with an embedding ("Category: food; Amount: EUR 300.00"): :func:`search_rows` finds rows by
  meaning. Small writes wait for the embedder at most 3 s; big imports and slow moments leave it to the backfill.
* **Scope**: the user's tables (``api_key_id`` NULL) are visible in all of the user's chats. A table made in the chat of
  an API key belongs to that key: no other chat sees it, and that chat sees the user's tables only when the admin gave
  the key the data area "tables" - and then only to read them (:func:`scope_of_chat`, app/services/api_scope.py).
* Limits: ``LIMIT_DATA_TABLES_TOTAL``, ``LIMIT_DATA_TABLE_ROWS``, ``LIMIT_DATA_TABLE_COLUMNS``.

Services flush and leave the commit (and the ``sync("data_table", ...)`` event) to the caller.
"""

from __future__ import annotations

import asyncio
import csv
import difflib
import io
import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, tzinfo
from decimal import Decimal
from pathlib import Path
from typing import Any

import regex as re
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import LIMITS, enforce_count, serialize_inserts
from app.models.chat import Chat
from app.models.system import ApiKey
from app.models.table_models import DataTable, DataTableRow
from app.services import embed_backfill, vectors
from app.services import table_values as tv
from app.services.table_values import CURRENCY, DATE, NUMBER, TEXT, CellError

logger = logging.getLogger(__name__)

#: Writes of up to this many rows get their embeddings at once (bounded wait); bigger ones from the backfill.
EMBED_NOW_ROWS = 32
ROW_TEXT_CHARS = 1000
#: A row found only by meaning must be at least this similar.
SEARCH_MIN_SIMILARITY = 0.3
CALCS = ("sum", "average", "min", "max", "count")
DATE_UNITS = ("day", "week", "month", "year")
OPS = ("=", "!=", ">", ">=", "<", "<=", "contains", "not contains", "starts with", "in", "between", "empty",
       "not empty")
_OP_WORDS = {
    "==": "=", "eq": "=", "equals": "=", "equal": "=", "is": "=", "ne": "!=", "<>": "!=", "is not": "!=", "not": "!=",
    "gt": ">", "over": ">", "above": ">", "more than": ">", "after": ">", "gte": ">=", "at least": ">=", "from": ">=",
    "since": ">=", "lt": "<", "under": "<", "below": "<", "less than": "<", "before": "<", "lte": "<=",
    "at most": "<=", "until": "<=", "like": "contains", "includes": "contains", "has": "contains",
    "startswith": "starts with", "starts_with": "starts with", "one of": "in", "is empty": "empty", "is null": "empty",
    "is not empty": "not empty", "not_empty": "not empty", "not_contains": "not contains",
}
_CALC_WORDS = {"total": "sum", "avg": "average", "mean": "average", "minimum": "min", "lowest": "min",
               "earliest": "min", "maximum": "max", "highest": "max", "biggest": "max", "latest": "max",
               "number": "count", "how many": "count"}


class TableError(ValueError):
    """Why nothing was saved, found or changed - written for the user."""


# =========================================================================== scope
@dataclass(frozen=True)
class Scope:
    """Whose tables a chat may use. ``api_key_id`` None: the user's own chats."""

    api_key_id: int | None = None
    #: the admin lets this API key read the user's own tables as well (it never changes them)
    read_shared: bool = False


USER_SCOPE = Scope()


async def scope_of_chat(chat_id: int | None) -> Scope:
    """Whose tables a chat may use: told by the API-key chats (app/services/api_scope.py), never by an argument."""
    from app.services import api_scope

    key_id, read_shared = await api_scope.tables_allowed(chat_id)
    return USER_SCOPE if key_id is None else Scope(key_id, read_shared)


async def list_tables(db: AsyncSession, scope: Scope | None = USER_SCOPE) -> list[DataTable]:
    """The tables of a scope, last changed first. ``scope`` None = every table (the admin's Memory page)."""
    stmt = select(DataTable).order_by(DataTable.updated_at.desc(), DataTable.id.desc())
    if scope is not None:
        own = DataTable.api_key_id.is_(None) if scope.api_key_id is None else DataTable.api_key_id == scope.api_key_id
        stmt = stmt.where(own | DataTable.api_key_id.is_(None) if scope.read_shared else own)
    return list((await db.execute(stmt)).scalars())


async def row_counts(db: AsyncSession, tables: Iterable[DataTable]) -> dict[int, int]:
    ids = [t.id for t in tables]
    if not ids:
        return {}
    rows = await db.execute(select(DataTableRow.table_id, func.count()).where(DataTableRow.table_id.in_(ids))
                            .group_by(DataTableRow.table_id))
    return {int(i): int(n) for i, n in rows.all()}


# =========================================================================== finding tables and columns by name
_NAME_NOISE = {"the", "a", "an", "my", "our", "your", "table", "list", "data", "of", "for"}


def stem(word: str) -> str:
    """Singular and plural are the same word: "expenses" = "expense", "groceries" = "grocery"."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("sses", "xes", "zes", "ches", "shes")):
        return word[:-2]
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")) else word


def stems(value: Any, *, noise: bool = True) -> list[str]:
    found = [stem(w) for w in re.findall(r"[\p{L}\p{N}]+", str(value or "").casefold())]
    return found if noise else ([w for w in found if w not in _NAME_NOISE] or found)


def match_name(wanted: Any, names: Sequence[str]) -> list[int]:
    """Positions of the names ``wanted`` can mean: the same words, then all of its words, then a close spelling."""
    want = stems(wanted, noise=False)
    if not want:
        return []
    known = [stems(n, noise=False) for n in names]
    same = [i for i, n in enumerate(known) if n == want]
    part = same or [i for i, n in enumerate(known) if set(want) <= set(n) or set(n) <= set(want)]
    if part:
        return part
    ratio = [difflib.SequenceMatcher(None, " ".join(want), " ".join(n)).ratio() for n in known]
    best = max(ratio, default=0.0)
    return [i for i, r in enumerate(ratio) if best >= 0.8 and r >= best - 0.02]


def pick_table(tables: Sequence[DataTable], name: str | None) -> DataTable:
    if not tables:
        raise TableError("There are no saved tables yet.")
    names = ", ".join(f"“{t.name}”" for t in tables[:12])
    if not (name or "").strip():
        if len(tables) == 1:
            return tables[0]
        raise TableError(f"Say which table: {names}.")
    found = match_name(name, [t.name for t in tables])
    if not found:
        raise TableError(f"There is no table called “{tv.one_line(name, 60)}”. The saved tables are: {names}.")
    if len(found) > 1:
        fits = ", ".join(f"“{tables[i].name}”" for i in found[:6])
        raise TableError(f"Several tables fit: {fits}. Say which one.")
    return tables[found[0]]


_KIND_WORDS = {
    CURRENCY: {"amount", "price", "cost", "money", "value", "total", "spent", "spending", "budget"},
    DATE: {"date", "day", "when", "month", "time"},
    TEXT: {"category", "item", "name", "what", "description", "label", "title", "type"},
    NUMBER: {"number", "quantity", "value", "amount"},
}


def pick_column(columns: Sequence[dict[str, Any]], name: Any) -> int:
    """The position of the column ``name`` means ("price" also finds the only money column); a position stays itself."""
    if isinstance(name, int) and not isinstance(name, bool) and 0 <= name < len(columns):
        return name
    found = match_name(name, [c["name"] for c in columns])
    if len(found) == 1:
        return found[0]
    if not found:
        for kind, words in _KIND_WORDS.items():
            same = [i for i, c in enumerate(columns) if c["type"] == kind]
            if set(stems(name)) & words and len(same) == 1:
                return same[0]
    listed = ", ".join(f"{c['name']} ({c['type']})" for c in columns)
    problem = "Several columns fit" if found else "There is no column"
    raise TableError(f"{problem} “{tv.one_line(name, 60)}”. The columns are: {listed}.")


# =========================================================================== reading values
@dataclass(frozen=True)
class Locale:
    """What "today", "03/04" and a plain "500" mean for this user."""

    today: date
    zone: tzinfo
    dayfirst: bool
    currency: str


async def user_locale() -> Locale:
    """From the settings (cached there). Ask for it BEFORE opening a session: the very first call stores the detected
    location in a session of its own."""
    from app.services import currency, location
    from app.services.reminders import user_zone

    zone = await user_zone()
    country = (await location.get_location()).get("country")
    code = (await currency.get_price_currency()).get("code") or "USD"
    return Locale(datetime.now(UTC).astimezone(zone).date(), zone, country != "US", code)


def build_columns(columns: Sequence[Any] | None, rows: Sequence[Any],
                  loc: Locale) -> tuple[list[dict[str, Any]], list[str]]:
    """Clean column definitions + notes. Names may be plain strings; a missing type is found from the values."""
    raw = list(columns or [])
    if not raw and rows and all(isinstance(r, dict) for r in rows):
        raw = list(dict.fromkeys(str(k) for r in rows for k in r))
    if not raw:
        raw = [f"Column {i + 1}" for i in range(max((len(r) for r in rows if isinstance(r, (list, tuple))),
                                                    default=0))]
    if not raw:
        raise TableError("A table needs at least one column.")
    if len(raw) > LIMITS["data_table_columns"]:
        raise TableError(f"That is {len(raw)} columns, over the limit of {LIMITS['data_table_columns']} per table.")
    out: list[dict[str, Any]] = []
    notes: list[str] = []
    for i, col in enumerate(raw):
        spec = dict(col) if isinstance(col, dict) else {"name": col}
        name = tv.one_line(spec.get("name"), tv.NAME_CHARS) or f"Column {i + 1}"
        if any(c["name"].casefold() == name.casefold() for c in out):
            raise TableError(f"Two columns are called “{name}”. Give each column its own name.")
        values = [r.get(spec.get("name")) if isinstance(r, dict) else r[i] if i < len(r) else None
                  for r in rows if isinstance(r, (dict, list, tuple))]
        if spec.get("type"):
            column: dict[str, Any] = {"name": name, "type": tv.column_type(spec["type"])}
        else:
            column, note = tv.infer_column(name, values, today=loc.today, currency=loc.currency, dayfirst=loc.dayfirst)
            notes += [note] if note else []
        if column["type"] == CURRENCY and not column.get("currency"):
            given = tv.one_line(spec.get("currency"), 8).upper()
            codes = next((found for v in values if (found := tv.read_money(v)[1])), ())
            column["currency"] = given if re.fullmatch(r"[A-Z]{3}", given) else \
                loc.currency if not codes or loc.currency in codes else codes[0]
        out.append(column)
    return out, notes


def read_rows(columns: Sequence[dict[str, Any]], rows: Sequence[Any], loc: Locale) -> list[list[Any]]:
    """Every row in column order with checked values; :class:`TableError` names the first wrong cells."""
    out: list[list[Any]] = []
    wrong: list[str] = []
    # 25/04 in one row tells how 03/04 in the next one is meant
    orders = {i: tv.day_first([r[i] for r in rows if isinstance(r, (list, tuple)) and i < len(r)], loc.dayfirst)
              for i, c in enumerate(columns) if c["type"] == DATE}
    for number, row in enumerate(rows, 1):
        cells: list[Any] = [None] * len(columns)
        if isinstance(row, dict):
            pairs = [(pick_column(columns, name), value) for name, value in row.items()]
        else:
            pairs = list(enumerate(row if isinstance(row, (list, tuple)) else [row]))
        if len(pairs) > len(columns):
            raise TableError(f"Row {number} has {len(pairs)} values, but the table has {len(columns)} columns.")
        for i, value in pairs:
            if columns[i]["type"] != TEXT and tv.is_empty(value):
                continue
            try:
                cells[i] = tv.coerce(value, columns[i], today=loc.today, dayfirst=orders.get(i, loc.dayfirst))
            except CellError as exc:
                wrong.append(f"Row {number}: {exc}" if len(rows) > 1 else str(exc))
        if any(c is not None for c in cells):
            out.append(cells)
    if wrong:
        more = f" (and {len(wrong) - 3} more)" if len(wrong) > 3 else ""
        raise TableError("Nothing was saved. " + " ".join(wrong[:3]) + more)
    return out


def row_text(columns: Sequence[dict[str, Any]], cells: Sequence[Any]) -> str:
    return "; ".join(f"{c['name']}: {tv.shown(v, c)}" for c, v in zip(columns, cells, strict=False)
                     if v is not None)[:ROW_TEXT_CHARS]


# =========================================================================== writing
async def _vectors(texts: list[str]) -> list[list[float] | None]:
    if len(texts) <= EMBED_NOW_ROWS:
        return await vectors.embed_documents_bounded(texts) if texts else []
    embed_backfill.kick()  # a big import: embedded in the background, a few seconds from now
    return [None] * len(texts)


async def _insert(db: AsyncSession, table: DataTable, cells: list[list[Any]]) -> list[DataTableRow]:
    """Rows with their texts and vectors. The limit is checked under the table lock, so two writes cannot both pass."""
    texts = [row_text(table.columns, c) for c in cells]
    vecs = await _vectors(texts)  # before the lock: the embedder may take 3 s
    await serialize_inserts(db, DataTableRow)
    have = (await row_counts(db, [table])).get(table.id, 0)
    if have + len(cells) > LIMITS["data_table_rows"]:
        raise TableError(f"The limit is {LIMITS['data_table_rows']:,} rows per table. “{table.name}” has {have:,}, so "
                         f"{len(cells):,} more do not fit. Nothing was saved.")
    rows = [DataTableRow(table_id=table.id, cells=c, text=t, embedding=v)
            for c, t, v in zip(cells, texts, vecs, strict=True)]
    db.add_all(rows)
    table.updated_at = datetime.now(UTC)
    await db.flush()
    return rows


def clean_name(name: Any) -> str:
    text = re.sub(r"^(?:my|our|the)\s+(?=\S)", "", tv.one_line(name, tv.NAME_CHARS).strip(" .:;,“”\"'"), flags=re.I)
    if not text:
        raise TableError("Give the table a name.")
    return text[0].upper() + text[1:]


async def _same_name(db: AsyncSession, name: str, api_key_id: int | None, *,
                     but: int | None = None) -> DataTable | None:
    same = stems(name, noise=False)
    return next((t for t in await list_tables(db, Scope(api_key_id))
                 if t.id != but and stems(t.name, noise=False) == same), None)


async def create(db: AsyncSession, loc: Locale, *, name: str, columns: Sequence[Any] | None = None,
                 rows: Sequence[Any] = (), description: str = "", source: str = "ai", source_name: str | None = None,
                 chat_id: int | None = None, scope: Scope = USER_SCOPE) -> tuple[DataTable, int, list[str]]:
    """(the new table, its number of rows, notes). A name taken in this scope is refused: nothing is replaced."""
    name = clean_name(name)
    if len(rows) > LIMITS["data_table_rows"]:
        raise TableError(f"That is over the limit of {LIMITS['data_table_rows']:,} rows per table. Nothing was saved.")
    def read() -> tuple[list[dict[str, Any]], list[str], list[list[Any]]]:
        found, about = build_columns(columns, rows, loc)
        return found, about, read_rows(found, rows, loc)

    # a big sheet takes a moment: not on the event loop
    specs, notes, cells = read() if len(rows) <= EMBED_NOW_ROWS else await asyncio.to_thread(read)
    await enforce_count(db, DataTable, "data_tables_total", what="tables")
    taken = await _same_name(db, name, scope.api_key_id)
    if taken is not None:
        have = (await row_counts(db, [taken])).get(taken.id, 0)
        raise TableError(f"There already is a table called “{taken.name}” with {have} rows, and replacing it is not "
                         "allowed. Nothing was changed: add to that table, or give the new one another name.")
    table = DataTable(name=name, description=tv.one_line(description, 300), source=source, source_name=source_name,
                      columns=specs, chat_id=chat_id, api_key_id=scope.api_key_id)
    db.add(table)
    await db.flush()
    await _insert(db, table, cells)
    return table, len(cells), notes


async def add_rows(db: AsyncSession, loc: Locale, table: DataTable, rows: Sequence[Any]) -> list[DataTableRow]:
    cells = read_rows(table.columns, rows, loc)
    if not cells:
        raise TableError("There was nothing to add.")
    return await _insert(db, table, cells)


async def change_rows(db: AsyncSession, loc: Locale, table: DataTable, ids: Sequence[int],
                      values: dict[Any, Any]) -> list[DataTableRow]:
    """Set ``values`` (column name or position -> new value) in the rows ``ids``."""
    new: dict[int, Any] = {}
    for key, value in values.items():
        i = pick_column(table.columns, key)
        try:
            new[i] = tv.coerce(value, table.columns[i], today=loc.today, dayfirst=loc.dayfirst)
        except CellError as exc:
            raise TableError(f"Nothing was changed. {exc}") from exc
    if not new:
        raise TableError("Say which column to change, and to what.")
    rows = list((await db.execute(select(DataTableRow).where(
        DataTableRow.table_id == table.id, DataTableRow.id.in_(list(ids))).order_by(DataTableRow.id))).scalars())
    changed = []
    for row in rows:
        cells = [*(row.cells or []), *[None] * len(table.columns)][:len(table.columns)]
        for i, value in new.items():
            cells[i] = value
        changed.append(cells)
    texts = [row_text(table.columns, cells) for cells in changed]
    for row, cells, text, vec in zip(rows, changed, texts, await _vectors(texts), strict=True):
        row.cells, row.text, row.embedding = cells, text, vec
    table.updated_at = datetime.now(UTC)
    await db.flush()
    return rows


async def delete_rows(db: AsyncSession, table: DataTable, ids: Sequence[int]) -> int:
    done = await db.execute(delete(DataTableRow).where(DataTableRow.table_id == table.id,
                                                       DataTableRow.id.in_(list(ids))))
    table.updated_at = datetime.now(UTC)
    await db.flush()
    return int(done.rowcount or 0)


async def drop(db: AsyncSession, table: DataTable) -> int:
    """Delete the table with all of its rows; returns how many rows it had."""
    done = await db.execute(delete(DataTableRow).where(DataTableRow.table_id == table.id))
    await db.delete(table)
    await db.flush()
    return int(done.rowcount or 0)


async def rename(db: AsyncSession, table: DataTable, *, name: str | None = None,
                 description: str | None = None) -> None:
    if name is not None:
        name = clean_name(name)
        if await _same_name(db, name, table.api_key_id, but=table.id) is not None:
            raise TableError(f"There already is a table called “{name}”.")
        table.name = name
    if description is not None:
        table.description = tv.one_line(description, 300)
    await db.flush()


# =========================================================================== querying
Row = tuple[int, list[Any], str]  # (row id, values, the day it was added)


async def load_rows(db: AsyncSession, table: DataTable, zone: tzinfo = UTC) -> list[Row]:
    found = await db.execute(select(DataTableRow.id, DataTableRow.cells, DataTableRow.created_at)
                             .where(DataTableRow.table_id == table.id).order_by(DataTableRow.id))
    width = len(table.columns)
    return [(int(i), [*(cells or []), *[None] * width][:width],
             (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(zone).date().isoformat())
            for i, cells, at in found.all()]


@dataclass
class Result:
    """What a query found. ``totals`` holds the calculated values, ``groups`` is set when it was grouped."""

    table: DataTable
    total: int
    rows: list[Row] = field(default_factory=list)  # the page asked for
    matched: int = 0
    ids: list[int] = field(default_factory=list)  # every matched row
    conditions: list[str] = field(default_factory=list)
    totals: dict[str, Any] = field(default_factory=dict)  # "sum" -> value
    column: int | None = None  # the column that was calculated
    groups: list[dict[str, Any]] = field(default_factory=list)  # {"key": "2026-03", "sum": 12.5, "count": 3}
    group_names: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: totals of every money column over the matched rows, so nobody has to add them up
    money_totals: dict[str, Any] = field(default_factory=dict)


def _filters(raw: Any) -> list[tuple[Any, str, Any]]:
    """``[{column, op, value}]``, or the short form ``{"Category": "food"}``, as (column, op, value)."""
    if isinstance(raw, dict) and "column" not in raw:
        raw = [{"column": k, **(v if isinstance(v, dict) and "value" in v else {"value": v})} for k, v in raw.items()]
    out = []
    for item in [raw] if isinstance(raw, dict) else raw or []:
        word = " ".join(str(item.get("op") or ("in" if isinstance(item.get("value"), list) else "=")).lower().split())
        op = _OP_WORDS.get(word, word)
        if op not in OPS:
            raise TableError(f"“{tv.one_line(word, 30)}” is not a comparison. Use one of: {', '.join(OPS)}.")
        out.append((item.get("column"), op, item.get("value")))
    return out


def _says(cell: Any, wanted: Any) -> bool:
    """Does this text have every word of ``wanted`` (singular or plural)?"""
    want = stems(wanted)
    return bool(want) and set(want) <= set(stems(cell))


def _norm(value: Any, column: dict[str, Any], other: Any = None) -> Any:
    """Comparable: texts ignore case; a day equals every time on that day."""
    if column["type"] == TEXT:
        return " ".join(str(value).casefold().split())
    if column["type"] == DATE and (other is None or len(str(value)) == 10 or len(str(other)) == 10):
        return str(value)[:10]
    return value


_COMPARE: dict[str, Callable[[Any, Any], bool]] = {
    "=": lambda a, b: a == b, "!=": lambda a, b: a != b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b, "<=": lambda a, b: a <= b}


def _fits(op: str, value: Any, wanted: Any, column: dict[str, Any]) -> bool:
    """Is this cell what the filter asks for? ``wanted`` was read as the column's type (a list for in / between)."""
    if op in ("empty", "not empty"):
        return (value is None) == (op == "empty")
    if value is None:
        return op in ("!=", "not contains")
    if op in _COMPARE:
        return _COMPARE[op](_norm(value, column, wanted), _norm(wanted, column, value))
    if op == "in":
        return any(_norm(value, column, w) == _norm(w, column, value) for w in wanted)
    if op == "between":
        return _fits(">=", value, wanted[0], column) and _fits("<=", value, wanted[1], column)
    text = tv.shown(value, column)
    if op == "starts with":
        return text.casefold().startswith(str(wanted).casefold())
    return (_says(text, wanted) or str(wanted).casefold() in text.casefold()) == (op == "contains")


def _wanted(op: str, raw: Any, column: dict[str, Any], loc: Locale) -> tuple[str, Any]:
    """(the comparison, its value as the column's type)."""
    if op in ("empty", "not empty"):
        return op, None
    if op in ("contains", "not contains", "starts with"):
        return op, tv.one_line(raw, 200)
    if op in ("in", "between"):
        parts = raw if isinstance(raw, list) else re.split(r"\s*(?:,|\band\b|\bor\b|\bto\b)\s*", str(raw or ""))
        values = [_wanted("=", p, column, loc)[1] for p in parts if not tv.is_empty(p)]
        if op == "between" and len(values) != 2:
            raise TableError(f"“between” needs two values for “{column['name']}”.")
        return op, values
    if tv.is_empty(raw):
        return ("empty" if op == "=" else "not empty"), None
    if column["type"] == DATE and op == "=" and tv.parse_date(raw, loc.today) is None and (
            span := tv.parse_period(raw, loc.today, dayfirst=loc.dayfirst)):
        return "between", [span[0].isoformat(), span[1].isoformat()]  # Date = "last month"
    try:
        return op, tv.coerce(raw, column, today=loc.today, dayfirst=loc.dayfirst)
    except CellError as exc:
        raise TableError(str(exc)) from exc


def _apply_filters(rows: list[Row], filters: Any, loc: Locale, out: Result) -> list[Row]:
    for name, op, raw in _filters(filters):
        if name in (None, "", "any", "*"):
            rows = _mentions(rows, raw, out)
            continue
        i = pick_column(out.table.columns, name)
        column = out.table.columns[i]
        op, wanted = _wanted(op, raw, column, loc)
        found = [r for r in rows if _fits(op, r[1][i], wanted, column)]
        if not found and op == "=" and column["type"] == TEXT:  # "food" also means "Food & drinks"
            found = [r for r in rows if r[1][i] is not None and _says(r[1][i], wanted)]
            op = "contains" if found else op
            if not found:
                _suggest(rows, i, wanted, out)
        rows = found
        values = wanted if isinstance(wanted, list) else [] if wanted is None else [wanted]
        text = (" to " if op == "between" else ", ").join(tv.one_line(tv.shown(v, column), 60) for v in values)
        out.conditions.append(f"{column['name']} {op} {text}".strip())
    return rows


def _suggest(rows: list[Row], index: int, wanted: Any, out: Result) -> None:
    """Nothing fits: say which values there are, instead of a bare "0 rows"."""
    seen = {str(c[index]).casefold(): tv.one_line(c[index], 30) for _, c, _ in rows if c[index] is not None}
    if seen:
        out.notes.append(f"No row has “{tv.one_line(wanted, 40)}” in {out.table.columns[index]['name']}. It has: "
                         + ", ".join(list(seen.values())[:12]) + ("…" if len(seen) > 12 else ""))


def _mentions(rows: list[Row], wanted: Any, out: Result) -> list[Row]:
    """Rows with all the words of ``wanted`` in one of their texts."""
    texts = [i for i, c in enumerate(out.table.columns) if c["type"] == TEXT]
    found = [r for r in rows if any(r[1][i] is not None and _says(r[1][i], wanted) for i in texts)]
    out.conditions.append(f"mentions “{tv.one_line(wanted, 60)}”")
    if not found and texts:  # name the values of the column that groups the rows ("Category", not "Item")
        _suggest(rows, min(texts, key=lambda i: len({str(r[1][i]).casefold() for r in rows})), wanted, out)
    return found


def date_column(table: DataTable) -> int | None:
    return next((i for i, c in enumerate(table.columns) if c["type"] == DATE), None)


def _day(row: Row, index: int | None) -> str | None:
    """The row's day: its date column, or the day it was added when the table has none."""
    value = row[2] if index is None else row[1][index]
    return str(value)[:10] if value else None


def _calculate(rows: list[Row], calcs: Sequence[str], index: int | None) -> dict[str, Any]:
    values = [r[1][index] for r in rows if r[1][index] is not None] if index is not None else []
    out: dict[str, Any] = {}
    for calc in calcs:
        if calc == "count":
            out[calc] = len(rows)
        elif not values:
            out[calc] = None
        elif calc in ("min", "max"):
            out[calc] = min(values) if calc == "min" else max(values)
        else:  # Decimal: 0.1 + 0.2 is 0.3 in a budget
            total = sum((Decimal(str(v)) for v in values), Decimal(0))
            number = float(total if calc == "sum" else total / len(values))
            out[calc] = int(number) if number == int(number) else round(number, 10 if calc == "sum" else 4)
    return out


def _calcs(raw: Any) -> list[str]:
    out = []
    for word in [raw] if isinstance(raw, str) else list(raw or []):
        key = " ".join(str(word).lower().split())
        calc = _CALC_WORDS.get(key, key)
        if calc not in CALCS:
            raise TableError(f"“{tv.one_line(word, 30)}” cannot be calculated. Use one of: {', '.join(CALCS)}.")
        out.append(calc)
    return list(dict.fromkeys(out))


def _calc_column(table: DataTable, name: Any, calcs: Sequence[str]) -> int | None:
    if set(calcs) <= {"count"}:
        return None
    if not tv.is_empty(name):
        i = pick_column(table.columns, name)
        kind = table.columns[i]["type"]
        if kind in (CURRENCY, NUMBER) or (kind == DATE and not set(calcs) & {"sum", "average"}):
            return i
        raise TableError(f"“{table.columns[i]['name']}” holds {kind}: only numbers and amounts can be calculated.")
    numeric = [i for kind in (CURRENCY, NUMBER) for i, c in enumerate(table.columns) if c["type"] == kind]
    if not numeric:
        raise TableError(f"“{table.name}” has no column with numbers to calculate with.")
    return numeric[0]


async def run_query(db: AsyncSession, loc: Locale, table: DataTable, *, filters: Any = None,
                    mentions: str | None = None, period: str | None = None, date_from: str | None = None,
                    date_to: str | None = None, group_by: Any = None, calc: Any = None, column: Any = None,
                    sort: Any = None, descending: bool | None = None, limit: int = 20, offset: int = 0) -> Result:
    """Filter, group, calculate and sort the rows of one table. Everything is compared by column type in Python."""
    rows = await load_rows(db, table, loc.zone)
    out = Result(table, len(rows))
    rows = _apply_filters(rows, filters, loc, out)
    if mentions and mentions.strip():
        rows = _mentions(rows, mentions, out)
    rows = _in_period(rows, period, date_from, date_to, loc, out)
    out.matched, out.ids = len(rows), [r[0] for r in rows]
    calcs = _calcs(calc)
    groups = [group_by] if isinstance(group_by, str) else list(group_by or [])
    if groups and not calcs:
        calcs = ["sum", "count"] if any(c["type"] in (CURRENCY, NUMBER) for c in table.columns) else ["count"]
    if calcs:
        out.column = _calc_column(table, column, calcs)
        out.totals = _calculate(rows, calcs, out.column)
    if groups:
        _group(rows, groups, calcs, sort, descending, out)
    else:
        rows = sort_rows(table, rows, sort, descending)
    for i, c in enumerate(table.columns):
        if c["type"] == CURRENCY and (found := _calculate(rows, ["sum"], i)["sum"]) is not None:
            out.money_totals[c["name"]] = tv.shown(found, c)
    out.rows = rows[offset:offset + limit]
    return out


def _in_period(rows: list[Row], period: str | None, date_from: str | None, date_to: str | None, loc: Locale,
               out: Result) -> list[Row]:
    first, last = "", "9"
    if period and period.strip():
        span = tv.parse_period(period, loc.today, dayfirst=loc.dayfirst)
        if span is None:
            raise TableError(f"“{tv.one_line(period, 40)}” is not a period. Try “March 2026”, “last month” or "
                             "“2026-03-01 to 2026-03-15”.")
        first, last = span[0].isoformat(), span[1].isoformat()
        out.conditions.append(f"in {span[2]}")
    for text, name in ((date_from, "from"), (date_to, "until")):
        if text and text.strip():
            day = tv.parse_date(text, loc.today, dayfirst=loc.dayfirst)
            if day is None:
                raise TableError(f"“{tv.one_line(text, 40)}” is not a date. Write it like 2026-03-31.")
            first, last = (max(first, day[:10]), last) if name == "from" else (first, min(last, day[:10]))
            out.conditions.append(f"{name} {day[:10]}")
    if (first, last) == ("", "9"):
        return rows
    index = date_column(out.table)
    if index is None:
        out.notes.append("This table has no date column: the day each row was added was used.")
    return [r for r in rows if (day := _day(r, index)) and first <= day <= last]


def _group(rows: list[Row], names: list[Any], calcs: list[str], sort: Any, descending: bool | None,
           out: Result) -> None:
    columns, day_index = out.table.columns, date_column(out.table)
    keys: list[Callable[[Row], str]] = []
    for name in names[:2]:
        word = re.sub(r"^(?:by|per|each|every)\s+", "", " ".join(str(name).lower().split()))
        unit = {"daily": "day", "weekly": "week", "monthly": "month", "yearly": "year"}.get(word, word)
        if unit in DATE_UNITS and not any(stems(c["name"]) == [unit] for c in columns):
            out.group_names.append(unit)
            keys.append(lambda r, u=unit: tv.bucket(day, u) if (day := _day(r, day_index)) else "no date")
            if day_index is None:
                out.notes.append("This table has no date column: the day each row was added was used.")
            continue
        i = pick_column(columns, name)
        out.group_names.append(columns[i]["name"])
        keys.append(lambda r, i=i: tv.shown(r[1][i], columns[i]) or "(empty)")
    found: dict[str, tuple[str, list[Row]]] = {}
    for row in rows:
        label = " · ".join(key(row) for key in keys)
        found.setdefault(label.casefold(), (label, []))[1].append(row)
    out.groups = [{"key": label, **_calculate(members, calcs, out.column), "count": len(members)}
                  for label, members in found.values()]
    word = " ".join(str(sort or "").lower().split())
    by = _CALC_WORDS.get(word, word)
    if by not in calcs and (word or out.group_names[0] in DATE_UNITS):  # by name; days and months in order
        out.groups.sort(key=lambda g: g["key"].casefold(), reverse=bool(descending))
    else:
        by = by if by in calcs else calcs[0]
        out.groups.sort(key=lambda g: (g[by] is not None, g[by] or 0), reverse=descending is not False)


def sort_rows(table: DataTable, rows: list[Row], sort: Any, descending: bool | None = None) -> list[Row]:
    """By a column (its name or position), else in the order they were added."""
    word = "" if sort is None else " ".join(str(sort).lower().split())
    if word in ("", "added", "newest", "latest"):
        return rows[::-1] if descending or word in ("newest", "latest") else rows
    i = pick_column(table.columns, sort)
    column = table.columns[i]
    filled = [r for r in rows if r[1][i] is not None]
    filled.sort(key=lambda r: _norm(r[1][i], column) if column["type"] == TEXT else r[1][i], reverse=bool(descending))
    return filled + [r for r in rows if r[1][i] is None]  # empty cells last, both ways


async def search_rows(db: AsyncSession, tables: Sequence[DataTable], text: str,
                      limit: int = 10) -> list[tuple[DataTable, DataTableRow, float]]:
    """Rows that fit ``text`` by meaning (and by words), best first, over one or several tables."""
    by_id = {t.id: t for t in tables}
    if not by_id or not text.strip():
        return []
    hits = await vectors.hybrid_search(db, DataTableRow, text, task="search", text_of=lambda r: r.text, k=limit,
                                       where=[DataTableRow.table_id.in_(list(by_id))],
                                       recent_fallback=DataTableRow.id.desc(), min_score=SEARCH_MIN_SIMILARITY)
    return [(by_id[row.table_id], row, score) for row, score in hits]


# =========================================================================== what a result says
def value_text(result: Result, calc: str, value: Any) -> str:
    if value is None:
        return "nothing"
    if calc == "count" or result.column is None:
        return str(value)
    return tv.shown(value, result.table.columns[result.column])


def summary(result: Result) -> str:
    """One sentence with the numbers, for the answer."""
    where = f" ({', '.join(result.conditions)})" if result.conditions else ""
    rows = f"{result.matched} of {result.total} rows" if result.conditions else \
        f"{result.total} row{'s' if result.total != 1 else ''}"
    if result.totals:
        column = f" of {result.table.columns[result.column]['name']}" if result.column is not None else ""
        told = ", ".join(f"{calc}{column if calc != 'count' else ' of rows'}: {value_text(result, calc, value)}"
                         for calc, value in result.totals.items())
        return f"“{result.table.name}”{where}: {told}. Based on {rows}."
    totals = " ".join(f"Total {name}: {text}." for name, text in result.money_totals.items())
    return f"“{result.table.name}”{where}: {rows}. {totals}".strip()


def chart_of(result: Result, kind: str | None = None) -> dict[str, Any] | None:
    """A chart spec (app/services/insights/viz.py) of a grouped result; None when there is nothing to draw."""
    calc = next(iter(result.totals), "count")
    groups = [g for g in result.groups if g.get(calc) is not None][:60]
    if not groups:
        return None
    column = result.table.columns[result.column] if result.column is not None and calc != "count" else None
    if kind not in ("bar", "line", "pie", "doughnut", "area"):
        kind = "line" if result.group_names[0] in DATE_UNITS and len(groups) > 2 else "bar"
    chart = {"type": kind, "title": result.table.name, "labels": [g["key"] for g in groups],
             "datasets": [{"label": column["name"] if column else "Rows", "data": [g[calc] for g in groups]}],
             "x_title": " · ".join(result.group_names).capitalize(), "begin_at_zero": True}
    if column and column["type"] == CURRENCY:
        chart |= {"format": "currency", "currency": column["currency"]}
    return chart


# =========================================================================== files
def read_file(path: Path, sheet: str | None = None) -> tuple[str, list[str], list[list[Any]], list[str]]:
    """(sheet name, column names, rows, the other sheets) of a CSV, TSV or Excel file. CSV cells are read as text, so
    "007" keeps its zeros until the column type is known."""
    import pandas as pd

    from app.services.insights import excel

    ext = path.suffix.lower().lstrip(".")
    if ext in ("csv", "tsv"):
        frame = pd.read_csv(path, sep="\t" if ext == "tsv" else None, engine="python", dtype=str,
                            nrows=LIMITS["data_table_rows"] + 1, keep_default_na=False, encoding="utf-8-sig",
                            encoding_errors="replace", on_bad_lines="skip")
        frames, names = {"": frame.mask(frame == "")}, [""]
    else:
        frames, names = excel.read_frames(path, sheet)
    if sheet and sheet not in frames:
        raise TableError(f"There is no sheet “{tv.one_line(sheet, 60)}”. The sheets are: {', '.join(names[:12])}.")
    for name, raw in frames.items():
        frame = excel.fix_frame(raw)
        if len(frame) and len(frame.columns):
            rows = [[None if pd.isna(v) else v.to_pydatetime() if isinstance(v, pd.Timestamp) else
                     v.item() if hasattr(v, "item") else v for v in row]
                    for row in frame.itertuples(index=False, name=None)]
            return name, [str(c) for c in frame.columns], rows, [n for n in names if n and n != name]
    raise TableError("That file has no rows to store.")


async def import_file(db: AsyncSession, loc: Locale, file_id: int, *, name: str | None = None,
                      sheet: str | None = None, chat_id: int | None = None,
                      scope: Scope = USER_SCOPE) -> tuple[DataTable, int, list[str]]:
    """Store an uploaded CSV / Excel file as a table; its column types come from the values. With a ``chat_id`` the
    file must have been given to that chat."""
    from app.services.insights import files_io

    wf, path = await files_io.get_file(db, file_id, chat_id=chat_id, purpose="sheet")
    try:
        sheet_name, columns, rows, others = await asyncio.to_thread(read_file, path, sheet)
    except TableError:
        raise
    except Exception as exc:
        logger.info("a sheet could not be read as a table", exc_info=True)
        raise TableError(f"“{wf.name}” could not be read as a table.") from exc
    title = name or re.sub(r"[_\-]+", " ", wf.name.rsplit(".", 1)[0])
    table, count, notes = await create(db, loc, name=title, columns=columns, rows=rows, source="upload",
                                       source_name=wf.name, chat_id=chat_id, scope=scope)
    if others:
        notes.append(f"Only the sheet “{sheet_name}” was stored; the file also has: {', '.join(others[:8])}.")
    return table, count, notes


async def export_csv(db: AsyncSession, table: DataTable) -> str:
    """The table as CSV. A text that a spreadsheet would run as a formula gets a leading apostrophe."""
    def safe(text: str) -> str:
        return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text

    def cell(value: Any, column: dict[str, Any]) -> str:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return tv.plain_number(value)
        return safe(tv.shown(value, column)) if column["type"] == TEXT else tv.shown(value, column)

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow([safe(c["name"] + (f" ({c['currency']})" if c["type"] == CURRENCY else "")) for c in table.columns])
    for _, cells, _ in await load_rows(db, table):
        writer.writerow([cell(v, c) for v, c in zip(cells, table.columns, strict=True)])
    return buf.getvalue()


# =========================================================================== the Memory page
def _iso(at: datetime | None) -> str | None:
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).isoformat() if at else None


async def table_dicts(db: AsyncSession, tables: Sequence[DataTable]) -> list[dict[str, Any]]:
    counts = await row_counts(db, tables)
    chats = {t.chat_id for t in tables if t.chat_id}
    keys = {t.api_key_id for t in tables if t.api_key_id}
    titles = dict((await db.execute(select(Chat.id, Chat.title).where(Chat.id.in_(chats)))).all()) if chats else {}
    names = dict((await db.execute(select(ApiKey.id, ApiKey.name).where(ApiKey.id.in_(keys)))).all()) if keys else {}
    return [{"id": t.id, "name": t.name, "description": t.description, "source": t.source,
             "source_name": t.source_name, "columns": t.columns, "rows": counts.get(t.id, 0), "chat_id": t.chat_id,
             "chat_title": titles.get(t.chat_id), "api_key_id": t.api_key_id, "api_key_name": names.get(t.api_key_id),
             "created_at": _iso(t.created_at), "updated_at": _iso(t.updated_at)} for t in tables]
