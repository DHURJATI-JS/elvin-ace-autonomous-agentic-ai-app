"""Understanding requests about the user's data tables (app/services/data_tables.py).

* :func:`load` - called by the planner at the start of every turn: the tables THIS chat may use (names, columns, row
  counts and, for small tables, the words in their text columns). Kept in a context variable for the turn.
* :data:`TABLE_RULE` - the planner's "tables" intent: "store my monthly budget: ...", "save this as a table", any
  mention of a table by its name, and questions about money when there is a table that knows ("what did I spend on
  food in March?", "how much is my rent?").
* :func:`plan` - the clear requests as ready steps, the same every time and without a model call. Everything else is
  planned by the model, which gets :func:`prompt_lines`: the names and columns, never the data - so an answer can only
  come from ``tables.query``.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import regex as re

from app.services import data_tables as dt
from app.services import table_values as tv
from app.services.data_tables import stems
from app.services.table_values import CURRENCY, DATE, NUMBER, TEXT

logger = logging.getLogger(__name__)

#: Tables listed in the prompt, and the biggest table whose words are looked at to understand a question.
PROMPT_TABLES = 12
WORDS_MAX_ROWS = 300
#: A command or a question is short; longer messages can only bring data along ("store my budget: ...").
COMMAND_CHARS = 300

Step = tuple[str, dict[str, Any], str]  # (tool, arguments, why)


@dataclass(frozen=True)
class Known:
    """A table this chat may use."""

    id: int
    name: str
    columns: tuple[dict[str, Any], ...]
    rows: int
    writable: bool = True
    #: every value of its text columns as a set of word stems: {("food",), ("rent",), ("phone", "bill")}
    labels: frozenset[tuple[str, ...]] = field(default=frozenset())

    def of(self, *kinds: str) -> list[str]:
        return [c["name"] for c in self.columns if c["type"] in kinds]


_KNOWN: ContextVar[tuple[Known, ...]] = ContextVar("elvin_data_tables", default=())
_LABELS: dict[int, tuple[datetime, frozenset[tuple[str, ...]]]] = {}


async def load(chat_id: int | None) -> None:
    """The tables of this chat's scope, for this turn. Never breaks the turn."""
    _KNOWN.set(())
    try:
        from app.db.session import get_sessionmaker

        scope = await dt.scope_of_chat(chat_id)
        async with get_sessionmaker()() as db:
            tables = await dt.list_tables(db, scope)
            counts = await dt.row_counts(db, tables)
            known = [Known(t.id, t.name, tuple(t.columns), counts.get(t.id, 0), t.api_key_id == scope.api_key_id,
                           await _labels(db, t, counts.get(t.id, 0))) for t in tables]
            await db.commit()
        _KNOWN.set(tuple(known))
    except Exception:  # a chat works without its tables
        logger.warning("the saved tables could not be listed for this turn", exc_info=True)


async def _labels(db: Any, table: Any, rows: int) -> frozenset[tuple[str, ...]]:
    texts = [i for i, c in enumerate(table.columns) if c["type"] == TEXT]
    if not texts or not 0 < rows <= WORDS_MAX_ROWS:
        return frozenset()
    cached = _LABELS.get(table.id)
    if cached is None or cached[0] != table.updated_at:
        found = {tuple(stems(cells[i])) for _, cells, _ in await dt.load_rows(db, table) for i in texts
                 if cells[i] is not None}
        if len(_LABELS) > 500:
            _LABELS.clear()
        cached = _LABELS[table.id] = (table.updated_at, frozenset(found))
    return cached[1]


def known() -> tuple[Known, ...]:
    return _KNOWN.get()


# =========================================================================== is this about a table?
_NOUN = r"(?:budgets?|expenses?|spendings?|transactions?|bills|subscriptions?|savings|incomes?|inventory)"
_LOOK_ONLY = re.compile(r"\b(?:compar\w+|differences?|versus|vs\.?|pros\s+and\s+cons|summari[sz]\w*|html|markdown|"
                        r"latex|multiplication|periodic|times)\b", re.I)
#: "store this in a table", "make a table of my expenses", "track my spending", "create a table with columns ..."
_STORE = re.compile(
    r"\b(?:store|save|keep|import|load|record|log|track)\b[^.?!\n]{0,80}\b(?:data\s+)?table\b"
    r"|\b(?:make|create|build|start|set\s+up|new|want|need)\b[^.?!\n]{0,40}\btable\b[^.?!\n]{0,60}\b(?:my|our|track\w*|"
    r"stor\w+|log|keep|columns?|called|named|database)\b"
    rf"|\b(?:store|save|keep|track|log|record|start|set\s+up|make|create)\b[^.?!\n:]{{0,40}}\b(?:my|our|a|the)\s+"
    rf"(?:\w+\s+){{0,2}}{_NOUN}\b"
    # "track my weight", "log my workouts" - not a parcel, a device or a recording
    r"|\b(?:track|log|keep\s+(?:track|a\s+(?:record|log))\s+of)\s+(?:my|our)\s+(?!(?:packages?|parcels?|orders?|"
    r"flights?|deliver(?:y|ies)|shipments?|phones?|devices?|location|laptops?|pc|prices?|e-?mails?)\b)\w", re.I)
_MY_TABLES = re.compile(r"\b(?:my|our|saved|stored|which|what|list(?:\s+(?:all|the))?|show(?:\s+me)?"
                        r"(?:\s+(?:all|the))?)\s+(?:(?:saved|stored|data|own)\s+)?tables\b", re.I)
_HOW_TO = re.compile(r"^\s*(?:how\s+(?:do|can|would|should|to|does)\b(?!\s+(?:much|many))|can\s+(?:elvin|this\s+app)\b|"
                     r"what\s+(?:is|are)\s+(?:a|an)\b|is\s+it\s+possible\b)", re.I)
_MONEY_TALK = re.compile(r"\b(?:spend|spent|spending|paid|pay|cost\s+(?:me|us)|expenses?|budget)\b", re.I)
_ME = re.compile(r"\b(?:i|my|me|we|our|us)\b", re.I)
_POINTS = {"my", "our", "to", "in", "into", "from", "of", "on", "this", "the"}


def mentioned(text: str, tables: Sequence[Known] | None = None) -> list[Known]:
    """Tables the text names: the whole name ("monthly budget"), or its last word after "my", "to my", "in the"..."""
    words = stems(text)
    full, short = [], []
    for table in known() if tables is None else tables:
        name = stems(table.name, noise=False)
        at = [i for i in range(len(words) - len(name) + 1) if words[i:i + len(name)] == name]
        points = _POINTS if len(name) > 1 else _POINTS - {"the", "this", "of", "on"}
        if any(len(name) > 1 or len(words) <= 3 or set(words[max(0, i - 2):i]) & points
               or words[i + 1:i + 2] == ["table"] for i in at):
            full.append(table)
        elif any(w == name[-1] and (set(words[max(0, i - 3):i]) & {"my", "our"} or words[i + 1:i + 2] == ["table"])
                 for i, w in enumerate(words)):
            short.append(table)
    return full or short


class TableRule:
    """The "tables" intent of ``planner.INTENT_RULES`` (``search`` like a regex)."""

    pattern = _STORE.pattern

    def search(self, text: str) -> Any:
        raw = text or ""
        if not raw.strip() or _HOW_TO.search(raw):
            return None
        keep = re.search(r"\b(?:store|save|track)\b", raw, re.I)
        if _STORE.search(raw) and (keep or not _LOOK_ONLY.search(raw)):
            return True
        if _MY_TABLES.search(raw) or mentioned(raw) or plan(raw) is not None:
            return True
        money = any(t.of(CURRENCY) for t in known())
        return True if money and _MONEY_TALK.search(raw) and _ME.search(raw) else None


TABLE_RULE = TableRule()

# =========================================================================== clear requests -> steps
_LEAD = (r"^\s*(?:(?:hey|hi|ok(?:ay)?)\s+(?:elvin|ace)[\s,!.]+|elvin[\s,:]+)?(?:please\s+|pls\s+)?"
         r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?|"
         r"i\s+(?:want|need|would\s+like|'d\s+like)\s+(?:you\s+)?to\s+|let'?s\s+)?")
_INLINE = re.compile(
    _LEAD + r"(?P<verb>store|save|keep|track|log|record|remember|note\s+down|make|create|start|set\s+up|add|put)\s+"
    r"(?P<name>[^:=\n]{2,90}?)\s*(?::|=|\n|\swith\s(?!columns?\b)|\s[-–—]\s)\s*(?P<data>\S.*)$", re.I | re.S)
_MAKES = {"make", "create", "start", "set up"}
_OTHER_THING = re.compile(
    r"\b(?:charts?|graphs?|plots?|diagrams?|images?|pictures?|slides?|documents?|reports?|letters?|e-?mails?|notes?|"
    r"reminders?|to-?dos?|recipes?|stor(?:y|ies)|files?|spreadsheets?|excel)\b", re.I)
_NAME_LEAD = re.compile(
    r"^(?:(?:track\s+of|this|these|the|that|my|our|me|us|a|an|new|following|data|simple|down|to|in|into|as|for|of|up)\s+|"
    r"(?:table|list|sheet|database)\s+(?:(?:of|for|with|to\s+track|for\s+tracking|called|named)\s+)?)+", re.I)
_NAME_TAIL = re.compile(r"\s+(?:table|list|data|(?:in|as|into)\s+a\s+table|please|for\s+me)$", re.I)
_CALLED = re.compile(r"\b(?:called|named|as)\s+[“\"']?(?!a\s+table\b|table\b)(?P<name>[^“”\"'\n.?!:,]{2,60})",
                     re.I)
_EMPTY_TABLE = re.compile(
    _LEAD + r"(?:make|create|build|start|set\s+up|track|keep)\s+(?P<name>[^.?!\n:]{2,90}?)"
    r"(?:\s+with\s+(?:the\s+)?columns?\s*[:,-]?\s*(?P<columns>[^.?!\n]{2,300}))?\s*[.!]*\s*$", re.I)
_ADD = re.compile(_LEAD + r"(?:add|put|log|record|enter|insert|include|note(?:\s+down)?|track|save|store)\s+"
                  r"(?P<rest>.+)$", re.I | re.S)
_TO = re.compile(r"\s+(?:to|in|into|on|onto|under)\s+", re.I)
_CHART = re.compile(r"(?:\s+(?:as|in|on|with))?\s+(?:a\s+|an\s+)?(?:(?P<kind>bar|line|pie|doughnut|area)\s+)?"
                    r"(?:chart|graph|plot|diagram)\b(?:\s+(?:of|for|from)\b)?", re.I)
_SHOW = re.compile(
    _LEAD + r"(?:show|open|display|view|see|read|print|give|get|pull\s+up|list|chart|plot|graph|draw|make|create|"
    r"visuali[sz]e|what(?:'s|\s+is|\s+are)(?:\s+(?:in|on))?)\s+(?:me\s+)?(?P<name>.+?)\s*[.?!]*\s*$", re.I)
_SPENT = re.compile(
    r"^\s*(?:(?:and|so|ok(?:ay)?)[\s,]+)?(?:what|how\s+much)(?:\s+money)?\s+(?:did|do|have|had|has)\s+(?:i|we)\s+"
    r"(?:\w+ly\s+)?(?:spend|spent|pay|paid)\b\s*(?P<rest>.*?)\s*[?.!]*\s*$", re.I)
_WORTH = re.compile(
    r"^\s*(?:how\s+much\s+(?:is|are|does|do\s+i\s+pay\s+for)|what(?:'s|\s+is|\s+are))\s+(?:my|our|the)\s+"
    r"(?P<what>[^?.!\n]{2,60}?)(?:\s+cost(?:\s+me)?)?\s*[?.!]*\s*$", re.I)
_TOTAL = re.compile(r"\b(?:total|sum|add(?:s|ed)?\s+up|altogether|in\s+all)\b", re.I)
_BY = re.compile(r"\b(?:by|per|each|every|for\s+each)\s+(?P<what>[\w ]{2,40}?)"
                 r"(?=\s+(?:in|for|from|of|as|this|last)\b|\s*[?.!,]|\s*$)", re.I)
_DROP = re.compile(_LEAD + r"(?:delete|drop|remove|erase|get\s+rid\s+of)\s+(?P<name>.+?)\s*[.!?]*\s*$", re.I)
_CHANGE = re.compile(
    _LEAD + r"(?:change|set|update|correct|raise|lower|increase|decrease)\s+(?:my\s+|the\s+|our\s+)?"
    r"(?P<what>[^\n]{2,60}?)\s+(?:to|=)\s+(?P<value>[^\s].{0,40}?)(?:\s+(?:in|on)\s+(?P<name>[^,;\n]+?))?\s*[.!]*\s*$",
    re.I)


#: table 3 “Trip costs”: as the things of earlier replies are named (app/services/follow_up.py)
_NUMBERED = re.compile(r"^\s*(?:(?:my|the)\s+)?table\s+#?\d+\s*[“\"'](?P<name>[^“”\"]{1,90})[”\"']\s*$", re.I)


def _clean_name(raw: str) -> str:
    numbered = _NUMBERED.match(raw)
    if numbered:
        raw = numbered.group("name")
    name = _NAME_LEAD.sub("", tv.one_line(raw, 90) + " ").strip()
    previous = None
    while previous != name:
        previous, name = name, _NAME_TAIL.sub("", name).strip(" .,")
    return name


def _one(text: str, tables: Sequence[Known] | None = None, *, exact: bool = False) -> Known | None:
    """The one table ``text`` (a name, not a sentence) means."""
    tables = known() if tables is None else tables
    want = stems(_clean_name(text), noise=False) if text.strip() else []
    if not want:
        return None
    same = [t for t in tables if stems(t.name, noise=False) == want]
    if exact or same:
        return same[0] if len(same) == 1 else None
    part = [t for t in tables if want[-1] == stems(t.name, noise=False)[-1] and set(want) <= set(stems(t.name))]
    return part[0] if len(part) == 1 else None


def _inline_data(text: str) -> tuple[str, str, list[str] | None, list[Any]] | None:
    """(verb, name, column names, rows) of "store my monthly budget: rent 500, food 300" or a pasted table."""
    m = _INLINE.match(text)
    if m is None:
        return None
    data, verb = m.group("data"), " ".join(m.group("verb").lower().split())
    if not _clean_name(m.group("name")) and re.match(r"[^:\n\d]{3,80}:\s*\S", data):
        return _inline_data("store " + data)  # "remember this: my monthly budget: rent 500, ..."
    grid = tv.parse_grid(data)
    if grid is not None:
        return verb, m.group("name"), grid[0], grid[1]
    items = tv.parse_items(data)
    # two or more "label number" pairs are data; one is only with a word for a table in front of it
    named = re.search(rf"\b(?:table|{_NOUN})\b", m.group("name"), re.I)
    if not items or (not named and (len(items) < 2 or verb in _MAKES or _OTHER_THING.search(m.group("name")))):
        return None  # "make a pie chart: rent 500, food 300" is not data to keep
    return verb, m.group("name"), None, items


def _item_columns(items: Sequence[tv.Item], name: str) -> list[dict[str, str]]:
    """The columns of "rent 500, food 300": money when it has a currency sign or the name speaks of money."""
    money = any(tv.read_money(i.amount)[1] for i in items) or \
        re.search(rf"\b(?:{_NOUN}|prices?|costs?|money)\b", name, re.I)
    columns = [{"name": "Category" if re.search(r"budget", name, re.I) else "Item", "type": TEXT},
               {"name": "Amount", "type": CURRENCY if money else NUMBER}]
    return [{"name": "Date", "type": DATE}, *columns] if any(i.when for i in items) else columns


def item_rows(items: Sequence[tv.Item], columns: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool] | None:
    """Items as rows of a table + whether every column was filled without guessing; None when they do not fit it."""
    texts = [c["name"] for c in columns if c["type"] == TEXT]
    amounts = [c["name"] for kind in (CURRENCY, NUMBER) for c in columns if c["type"] == kind]
    dates = [c["name"] for c in columns if c["type"] == DATE]
    if not texts or not amounts or (any(i.when for i in items) and not dates):
        return None
    rows = [{texts[0]: i.label, amounts[0]: i.amount, **({dates[0]: i.when or "today"} if dates else {})}
            for i in items]
    return rows, len(texts) == 1 and len(columns) == 2 + bool(dates)


def read_text(text: str, name: str, columns: Sequence[Any]) -> tuple[list[Any], list[Any]] | None:
    """(columns, rows) of a list or a pasted table in plain text, for the tools; None when it cannot be read."""
    grid = tv.parse_grid(text)
    if grid is not None:
        return list(columns) or [{"name": c} for c in grid[0]], [dict(zip(grid[0], r, strict=True)) for r in grid[1]] \
            if columns else grid[1]
    items = tv.parse_items(text)
    specs = [c if isinstance(c, dict) and c.get("type") else {"name": c["name"] if isinstance(c, dict) else c,
                                                              "type": TEXT if i == 0 else NUMBER}
             for i, c in enumerate(columns)] or (_item_columns(items, name) if items else [])
    fitted = item_rows(items, [{**c, "type": tv.column_type(c["type"])} for c in specs]) if items else None
    return (specs, fitted[0]) if fitted else None


def _with_label(what: str) -> list[Known]:
    """The tables that have a row called ``what`` ("rent")."""
    want = tuple(stems(re.sub(r"^(?:my|our|the|a|an)\s+", "", what.strip(), flags=re.I)))
    return [t for t in known() if want and want in t.labels]


def _split_period(text: str) -> tuple[str, str | None]:
    """ "on food in March" -> ("on food", "in March")."""
    today = datetime.now(UTC).date()  # any day will do: this only asks "is it a period?"
    for at in [0, *(m.end() for m in re.finditer(r"\s+", text))][-10:]:  # a period has only a few words
        if text[at:] and tv.parse_period(text[at:], today) is not None:
            return text[:at].strip(), text[at:].strip()
    return text.strip(), None


def plan(text: str, attachments: Sequence[int] = (), *, sure: bool = True) -> tuple[list[Step], str] | None:
    """(steps, hint for the answer) of a clear request, else None. ``sure`` False: also steps that fill in what the
    user left out - the fallback when no model can plan."""
    raw = (text or "").strip()
    if not raw or _HOW_TO.search(raw):
        return None
    readers = [_plan_file, _plan_inline, _plan_add]
    if len(raw) <= COMMAND_CHARS:
        readers += [_plan_list, _plan_delete, _plan_change, _plan_spent, _plan_show, _plan_empty]
    for read in readers:
        found = read(raw, attachments, sure)
        if found is not None:
            return found
    return None


def _plan_file(text: str, attachments: Sequence[int], sure: bool) -> tuple[list[Step], str] | None:
    if not attachments or not re.search(r"\b(?:store|save|keep|import|load|turn|make|add|convert)\b[^.?!\n]{0,80}"
                                        r"\btables?\b", text, re.I):
        return None
    m = _CALLED.search(text)
    name = _clean_name(m.group("name")) if m and len(attachments) == 1 else ""
    return [("tables.import_file", {"file_id": int(i), **({"name": name} if name else {})},
             "save the attached file as a table") for i in list(attachments)[:3]], ""


def _plan_inline(text: str, attachments: Sequence[int], sure: bool) -> tuple[list[Step], str] | None:
    found = _inline_data(text)
    if found is None:
        return None
    verb, raw_name, columns, rows = found
    adding = re.match(r"\s*(?:to|in|into)\s", raw_name, re.I) is not None or verb in ("add", "log", "record", "put")
    table = _one(raw_name)
    if table is not None:
        if not adding or not table.writable:
            return None  # "store my budget: ..." when there is one already: the model (and the user) decide
        if columns is not None:
            named = [dict(zip(columns, r, strict=True)) for r in rows]
            return [("tables.add_rows", {"table": table.name, "rows": named}, "add the rows you gave")], ""
        fitted = item_rows(rows, table.columns)
        return None if fitted is None or (sure and not fitted[1]) else (
            [("tables.add_rows", {"table": table.name, "rows": fitted[0]}, "add the rows you gave")], "")
    name = _clean_name(raw_name)
    if adding and (_OTHER_THING.search(raw_name) or (sure and not re.search(r"\btable\b", raw_name, re.I))):
        return None
    if not name and columns is not None:
        name = ", ".join(c for c in columns[:3] if c)  # "save this as a table": called after what is in it
    if not name:
        return None
    if columns is None:
        specs: list[Any] = _item_columns(rows, name)
        fitted = item_rows(rows, specs)
        if fitted is None:
            return None
        body: list[Any] = fitted[0]
    else:
        specs, body = [{"name": c} for c in columns], rows
    return [("tables.create", {"name": name[0].upper() + name[1:], "columns": specs, "rows": body},
             "store what you gave as a table")], ""


#: "... and tell me the total", "..., then show it as a chart": what is wanted once the rows are in
_THEN = re.compile(r"\s*(?:[,;]|\band\b|\bthen\b)\s*(?:(?:and|then|also|please|now)\s+)*(?P<say>(?:tell|give|show|what|"
                   r"how\s+much|calculate|work\s+out|sum|total|chart|plot|add\s+(?:it|them|everything|all)\s+up)\b.*)$",
                   re.I | re.S)


def _plan_add(text: str, attachments: Sequence[int], sure: bool) -> tuple[list[Step], str] | None:
    """ "add coffee 4.50 to my budget (and tell me the total)" """
    then = _THEN.search(text)
    if then is None:
        return _plan_rows(text, attachments, sure)
    say = " " + then.group("say")
    draw = _CHART.search(say)
    if not (draw or _TOTAL.search(say) or re.search(r"\b(?:it|table|list|all|everything|them|rows?)\b", say, re.I)):
        return None  # "... and remind me tomorrow": more than the table, the model plans it
    found = _plan_rows(text[:then.start()], attachments, sure)
    if found is None or found[0][0][0] != "tables.add_rows":
        return None
    look: dict[str, Any] = {"table": found[0][0][1]["table"]}
    if draw:
        look["chart"] = draw.group("kind") or "auto"
    elif _TOTAL.search(say):
        look["calc"] = "sum"
    return [*found[0], ("tables.query", look, "look at your table")], found[1]


def _plan_rows(text: str, attachments: Sequence[int], sure: bool) -> tuple[list[Step], str] | None:
    m = _ADD.match(text.rstrip(" .!"))
    if m is None or attachments:
        return None
    rest = m.group("rest")
    for cut in reversed(list(_TO.finditer(rest))):
        target, when = rest[cut.end():], None
        if len(target) > COMMAND_CHARS:
            break  # the name of the table stands at the end
        if found := tv.DATE_PHRASE.search(target):  # "... to my budget yesterday"
            target, when = (target[:found.start()] + target[found.end():]).strip(" ,"), found.group("when")
        table = _one(target)
        items = tv.parse_items(rest[:cut.start()]) if table is not None and table.writable else None
        if items is None or table is None:
            continue
        if when:
            items = [tv.Item(i.label, i.amount, i.when or when) for i in items]
        fitted = item_rows(items, table.columns)
        if fitted is None or (sure and not fitted[1]):
            return None
        return [("tables.add_rows", {"table": table.name, "rows": fitted[0]}, "add what you gave")], ""
    return None


def _plan_list(text: str, attachments: Sequence[int], sure: bool) -> tuple[list[Step], str] | None:
    if _MY_TABLES.search(text) and len(text.split()) <= 9:
        return [("tables.list", {}, "list your saved tables")], ""
    return None


def _plan_delete(text: str, attachments: Sequence[int], sure: bool) -> tuple[list[Step], str] | None:
    m = _DROP.match(text)
    if m is None:
        return None
    name = m.group("name")
    cut = re.search(r"^(?P<what>.+?)\s+(?:from|in|out\s+of)\s+(?P<name>.+)$", name, re.I)
    if cut and (table := _one(cut.group("name"))) is not None and table.writable:
        what = re.sub(r"^(?:the|my|all|every)\s+|\s+(?:rows?|entry|entries|lines?|items?)$", "", cut.group("what"),
                      flags=re.I)
        if tuple(stems(what)) in table.labels:
            return [("tables.delete_rows", {"table": table.name, "mentions": what},
                     f"you asked to delete the rows about “{what}”")], ""
        return None
    table = _one(name, exact=not re.search(r"\btable\b", name, re.I))
    if table is None or not table.writable:
        return None
    rows = f"its {table.rows} rows" if table.rows != 1 else "its row"
    return [("tables.drop", {"table": table.name}, f"you asked to delete this table with {rows}")], ""


def _plan_change(text: str, attachments: Sequence[int], sure: bool) -> tuple[list[Step], str] | None:
    """ "change rent to 550 in my budget" """
    m = _CHANGE.match(text)
    if m is None:
        return None
    tables = [t for t in _with_label(m.group("what")) if t.writable and len(t.of(CURRENCY, NUMBER)) == 1]
    table = _one(m.group("name"), tables) if m.group("name") else tables[0] if len(tables) == 1 else None
    if table is None or tv.read_money(m.group("value"))[0] is None:
        return None
    return [("tables.update_rows", {"table": table.name, "mentions": m.group("what"),
                                    "values": {table.of(CURRENCY, NUMBER)[0]: m.group("value")}},
             "change the amount you named")], ""


def _plan_spent(text: str, attachments: Sequence[int], sure: bool) -> tuple[list[Step], str] | None:
    """ "what did I spend on food in March?", "how much is my rent?" """
    if m := _WORTH.match(text):
        what, period = _split_period(m.group("what"))
        tables = _with_label(what)
        if len(tables) != 1:
            return None
        return [("tables.query", {"table": tables[0].name, "mentions": what, **({"period": period} if period else {})},
                 "look it up in your table")], ""
    m = _SPENT.match(text)
    money = [t for t in known() if len(t.of(CURRENCY)) == 1]
    if m is None or not money:
        return None
    what, period = _split_period(m.group("rest"))
    what = re.sub(r"^(?:(?:on|for|at)\s+)?(?:(?:my|the|our)\s+)?", "", what, flags=re.I)
    if len(what.split()) > 4:
        return None
    fits = [t for t in _with_label(what) if t in money] if what else money
    if period and len(fits) > 1:
        fits = [t for t in fits if t.of(DATE)]
    table = fits[0] if len(fits) == 1 else money[0] if len(money) == 1 else None
    if table is None:
        return None
    args: dict[str, Any] = {"table": table.name, "calc": "sum"}
    if what:
        args["mentions"] = what
    if period:
        args["period"] = period
    return [("tables.query", args, "add it up from your table")], ""


def _plan_show(text: str, attachments: Sequence[int], sure: bool) -> tuple[list[Step], str] | None:
    """ "show my budget (as a pie chart)", "what's the total of my expenses by month?" """
    m = _SHOW.match(text)
    if m is None and (_TOTAL.search(text) or _CHART.match(" " + text)):  # "total of my budget", "pie chart of ..."
        m = re.match(r"\s*(?P<name>.+?)\s*[?.!]*$", text)
    if m is None:
        return None
    name, args = " " + m.group("name"), {}
    draw = _CHART.search(name)
    if draw or re.match(_LEAD + r"(?:chart|plot|graph|visuali[sz]e)\b", text, re.I):
        args["chart"] = (draw.group("kind") if draw else None) or "auto"
        name = name[:draw.start()] + " " + name[draw.end():] if draw else name
    by = _BY.search(name)
    if by:
        args["group_by"] = by.group("what").strip()
        name = name[:by.start()] + name[by.end():]
    name, period = _split_period(name.strip())
    if period:
        args["period"] = period
    if _TOTAL.search(name) or _TOTAL.search(text):
        args["calc"] = "sum"
        name = re.sub(r"\b(?:the|what|does|is|how\s+much|total|sum|add(?:s|ed)?\s+up|to|altogether|in\s+all|of|for|"
                      r"in)\b", " ", name, flags=re.I)
    table = _one(re.sub(r"\b(?:me|everything|all)\b", " ", name, flags=re.I).strip(" ,"))
    if table is None:
        return None
    if by and stems(args["group_by"])[-1:] not in ([["day"], ["week"], ["month"], ["year"]]) \
            and not dt.match_name(args["group_by"], [c["name"] for c in table.columns]):
        return None
    if args.get("calc") and not table.of(CURRENCY, NUMBER):
        return None
    return [("tables.query", {"table": table.name, **args}, "look at your table")], ""


def _plan_empty(text: str, attachments: Sequence[int], sure: bool) -> tuple[list[Step], str] | None:
    """ "make a table of my expenses", "create a table called Books with columns title, author, price" """
    m = _EMPTY_TABLE.match(text)
    if m is None or _LOOK_ONLY.search(text) or attachments or (sure and not re.search(r"\btable\b", text, re.I)):
        return None
    name = _clean_name(m.group("name"))
    if not name or _one(name, exact=True) is not None:
        return None
    if m.group("columns"):
        parts = re.split(r"\s*(?:,|;|\band\b|&)\s*", m.group("columns"))
        names = [c.strip(" .\"'“”") for c in parts if c.strip(" .\"'“”")]
        columns: list[dict[str, str]] = [{"name": c[0].upper() + c[1:]} for c in names]
    elif re.search(rf"\b{_NOUN}\b", name, re.I):
        columns = [{"name": "Date", "type": DATE}, {"name": "Item", "type": TEXT}, {"name": "Category", "type": TEXT},
                   {"name": "Amount", "type": CURRENCY}]
    else:
        return None
    return [("tables.create", {"name": name[0].upper() + name[1:], "columns": columns, "rows": []},
             "make the table you asked for")], "The table is empty: ask for the first rows, with one example."


def take_over(run: Any) -> bool:
    """Hook of the planner (``PlanRun.make_plan``): a clear request becomes the run's steps without a model call."""
    from app.services.planner import StepRec
    from app.skills.tools import TOOLS

    if "tables" not in run.intent.names or run.folders or run.image_ids:
        return False
    found = plan(run.user_text, run.attachments)
    if found is None or any(tool not in TOOLS for tool, _, _ in found[0]):
        return False
    run.mode, run.source, run.reply_hint = "tools", "rules", found[1]
    run.steps = [StepRec(f"s{i}", tool, args, why=why, on_fail="skip", origin="rules")
                 for i, (tool, args, why) in enumerate(found[0], 1)]
    run.max_calls = max(run.max_calls, len(run.steps))
    return True


# =========================================================================== what the planning model is told
_HOW = ('How to use tables: tables.create {"name": "Monthly budget", "columns": [{"name": "Category", "type": "text"}, '
        '{"name": "Amount", "type": "currency"}], "rows": [["rent", 500], ["food", 300]]} (types: text, number, date, '
        "currency, yes/no) - only for data the user wants KEPT; a table just to look at is Markdown in the answer. "
        "Copy the user's values, never invent rows. "
        'tables.query {"table": "...", "filters": [{"column": "Amount", "op": ">", "value": 50}], "mentions": "food", '
        '"period": "March 2026", "group_by": "month", "calc": "sum", "chart": "bar"} - only table is '
        'needed; "search" finds rows by meaning.')


def prompt_lines(*, how: bool) -> list[str]:
    """Context for the planning model: the tables of this chat (names and columns only) and how the tools are used."""
    tables = known()
    out = []
    if tables:
        listed = []
        for t in tables[:PROMPT_TABLES]:
            columns = ", ".join(f"{c['name']} ({c.get('currency') or c['type']})" for c in t.columns[:10])
            listed.append(f"- “{t.name}”: {columns}{', …' if len(t.columns) > 10 else ''} - {t.rows} rows"
                          + ("" if t.writable else ", read only"))
        more = f"\n- and {len(tables) - PROMPT_TABLES} more (tables.list)" if len(tables) > PROMPT_TABLES else ""
        out.append("The user's saved data tables (names and columns only - you do NOT know what is in them; answer "
                   "questions about them only from tables.query):\n" + "\n".join(listed) + more)
    return [*out, _HOW] if how else out
