"""The user's data tables: stored from a chat (by rules or the model's plan), usable in every chat, exact totals by
month, rows found by meaning, typed cells (one wrong value saves nothing), uploaded sheets, deleting only after a yes,
API keys kept apart, limits and the Memory page. Every value here is invented."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_security_gates.py

from __future__ import annotations

import io
from datetime import date
from typing import Any

import jsonschema
import pytest

from tests.conftest import api_headers, drain_jobs, run_db
from tests.test_charts_excel import add_workspace_file
from tests.test_planner_flow import assistants, new_chat, plan, send, step
from tests.test_security_gates import approvals, decide, llm  # noqa: F401

TODAY = date(2026, 12, 20)
BUDGET = "Store my monthly budget: rent 500, food 300, transport 80"
EXPENSES = [["2026-01-15", "Groceries", "food", 40.10], ["2026-03-02", "Pizza night", "food", 22.50],
            ["2026-03-28", "Vegetables", "food", 17.40], ["2026-03-30", "Bus pass", "transport", 30],
            ["2026-04-02", "Cinema", "fun", 12]]
COLUMNS = [{"name": "Date", "type": "date"}, {"name": "Item", "type": "text"}, {"name": "Category", "type": "text"},
           {"name": "Amount", "type": "currency", "currency": "EUR"}]


@pytest.fixture(autouse=True)
def clean(auth_client):
    """No tables (and no API chats) left from another test, and no open question that would pop up on later pages."""
    async def wipe(db):
        from sqlalchemy import delete

        from app.models.api_models import ApiChat, ApiKeyPolicy
        from app.models.approvals import Approval
        from app.models.system import ApiKey
        from app.models.table_models import DataTable

        for model in (DataTable, ApiChat, ApiKeyPolicy, ApiKey):
            await db.execute(delete(model))
        await db.execute(delete(Approval).where(Approval.status == "pending"))
        await db.commit()

    run_db(auth_client, wipe)
    yield
    run_db(auth_client, wipe)


def call(client, tool: str, /, chat_id: int | None = None, extra: dict[str, Any] | None = None,
         **args: Any) -> dict[str, Any]:
    """Run a tool the way a skill would (no planner)."""
    from app.skills import tools

    async def go(_db):
        return await tools.call(tool, tools.ToolContext(chat_id=chat_id, user_id=1, extra=extra or {}), args)

    return run_db(client, go)


def tables(client) -> list[dict[str, Any]]:
    return client.get("/api/tables", headers=api_headers(client)).json()["items"]


def rows(client, table_id: int, **params: Any) -> dict[str, Any]:
    r = client.get(f"/api/tables/{table_id}/rows", params=params, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def say(client, text: str, chat_id: int | None = None) -> dict[str, Any]:
    """Send a message (in a new chat by default) and return the finished reply."""
    chat_id = chat_id or new_chat(client)
    send(client, chat_id, text)
    drain_jobs()
    return {**assistants(client, chat_id)[-1], "chat": chat_id}


def expenses(client) -> dict[str, Any]:
    out = call(client, "tables.create", name="Expenses", columns=COLUMNS, rows=EXPENSES)
    assert out["ok"], out
    return out


# =========================================================================== values
@pytest.mark.parametrize(("raw", "number"), [
    ("1,234.50", 1234.5), ("1.234,50", 1234.5), ("1,234", 1234), ("4,50", 4.5), ("(50)", -50), ("5k", 5000),
    ("15%", 15), ("12.5.3", None), ("food", None), (True, None)])
def test_numbers_as_people_write_them(raw, number):
    from app.services.table_values import parse_number

    assert parse_number(raw) == number


@pytest.mark.parametrize(("raw", "day"), [
    ("2026-03-05", "2026-03-05"), ("5/3/2026", "2026-03-05"), ("03/25/2026", "2026-03-25"), ("3 March", "2026-03-03"),
    ("March 3rd, 2026", "2026-03-03"), ("yesterday", "2026-12-19"), ("Mon, 2 March 2026", "2026-03-02"),
    ("2026-03-05 14:30", "2026-03-05T14:30"), ("2026-13-01", None), ("food", None)])
def test_dates_as_people_write_them(raw, day):
    from app.services.table_values import parse_date

    assert parse_date(raw, TODAY) == day


@pytest.mark.parametrize(("raw", "span"), [
    ("in March", ("2026-03-01", "2026-03-31")), ("last month", ("2026-11-01", "2026-11-30")),
    ("2026", ("2026-01-01", "2026-12-31")), ("Q1 2026", ("2026-01-01", "2026-03-31")),
    ("2026-03-01 to 2026-03-15", ("2026-03-01", "2026-03-15")), ("last december", ("2025-12-01", "2025-12-31")),
    ("some day", None)])
def test_periods(raw, span):
    from app.services.table_values import parse_period

    found = parse_period(raw, TODAY)
    assert (found and (found[0].isoformat(), found[1].isoformat())) == span


def test_column_types_are_found_without_losing_a_value():
    from app.services.table_values import infer_column

    def kind(name: str, *values: Any) -> tuple[str, str | None]:
        column, note = infer_column(name, values, today=TODAY, currency="EUR")
        return column["type"], column.get("currency") or note

    assert kind("Paid with", "€5", "€6.50") == ("currency", "EUR")
    assert kind("Price", "5", "6.50") == ("currency", "EUR")
    assert kind("Quantity", "1", "2", "n/a")[0] == "number"
    assert kind("When", "5/3/2026", "25/3/2026")[0] == "date"
    assert kind("Done", "yes", "no")[0] == "yes/no"
    assert kind("Code", "007", "012")[0] == "text"  # the zeros stay
    assert kind("Cost", *"123456789", "TBD") == (
        "text", "“Cost” has “TBD” between its numbers, so it is kept as text")


# =========================================================================== understanding requests
TWO = [{"name": "Category", "type": "text"}, {"name": "Amount", "type": "currency", "currency": "EUR"}]


@pytest.fixture
def known():
    """The tables a turn knows about, without a database: (name, columns, the words in its text columns)."""
    from app.services import table_requests as tr
    from app.services.data_tables import stems

    def put(*given: tuple[str, list[dict[str, Any]], set[str]]) -> None:
        tr._KNOWN.set(tuple(tr.Known(i, name, tuple(columns), 3, True, frozenset(tuple(stems(w)) for w in words))
                            for i, (name, columns, words) in enumerate(given, 1)))

    yield put
    put()


@pytest.mark.parametrize(("text", "tool", "args"), [
    ("add coffee 4.50 to my budget", "tables.add_rows",
     {"table": "Monthly budget", "rows": [{"Category": "coffee", "Amount": "4.50"}]}),
    ("Add to my budget: gym 30, phone bill 20", "tables.add_rows", {"table": "Monthly budget", "rows": [
        {"Category": "gym", "Amount": "30"}, {"Category": "phone bill", "Amount": "20"}]}),
    ("show my budget as a pie chart", "tables.query", {"table": "Monthly budget", "chart": "pie"}),
    ("What did I spend on food in March?", "tables.query",
     {"table": "Monthly budget", "calc": "sum", "mentions": "food", "period": "in March"}),
    ("how much is my rent?", "tables.query", {"table": "Monthly budget", "mentions": "rent"}),
    ("what's the total of my budget by category?", "tables.query",
     {"table": "Monthly budget", "calc": "sum", "group_by": "category"}),
    ("change rent to 550 in my budget", "tables.update_rows",
     {"table": "Monthly budget", "mentions": "rent", "values": {"Amount": "550"}}),
    ("delete the food row from my budget", "tables.delete_rows", {"table": "Monthly budget", "mentions": "food"}),
    ("delete my budget table", "tables.drop", {"table": "Monthly budget"}),
    ("which tables do I have?", "tables.list", {}),
    ("Remember this: my savings plan: car 200, holiday 150", "tables.create", {
        "name": "Savings plan", "columns": [{"name": "Item", "type": "text"}, {"name": "Amount", "type": "currency"}],
        "rows": [{"Item": "car", "Amount": "200"}, {"Item": "holiday", "Amount": "150"}]}),
    ("make a table of my holidays with columns city, nights and price", "tables.create",
     {"name": "Holidays", "columns": [{"name": "City"}, {"name": "Nights"}, {"name": "Price"}], "rows": []}),
])
def test_clear_requests_become_steps_without_a_model(known, text, tool, args):
    from app.services import table_requests as tr
    from app.services.planner import detect_intents
    from app.skills.tools import TOOLS

    known(("Monthly budget", TWO, {"rent", "food"}), ("Books", [{"name": "Title", "type": "text"}], {"Dune"}))
    intent = detect_intents(text)
    assert "tables" in intent.intents and intent.actionable, (text, intent)
    found = tr.plan(text)
    assert found is not None and [(t, a) for t, a, _ in found[0]] == [(tool, args)]
    jsonschema.validate(args, TOOLS[tool].params)


@pytest.mark.parametrize("text", [
    "track my weight: 80.5 kg today", "keep track of my workouts", "store my reading minutes: Monday 30, Tuesday 45",
    "Save this as a table:\nname, age\nAna, 31\nBo, 28", "make a table of my expenses"])
def test_data_to_keep_is_about_tables(known, text):
    from app.services.planner import detect_intents

    known()
    intent = detect_intents(text)
    assert "tables" in intent.intents and intent.actionable, (text, intent)


@pytest.mark.parametrize("text", [
    "track my package please", "make a pie chart: rent 500, food 300", "create a recipe: flour 500, sugar 200",
    "make a payment to Sam", "create an invoice: design 500, hosting 20", "save a note: milk 2, eggs 12",
    "make a table comparing two phones", "how do I make a table in Word?",
    "set the table for dinner",
    "I'm on a tight budget, any tips?", "I read a good book", "recommend me some books", "what is my name?",
    "remember my wifi password: abc123", "write an email: rent 500, food 300", "what is the capital of France?"])
def test_other_messages_are_not_about_tables(known, text):
    from app.services.planner import detect_intents

    known(("Books", [{"name": "Title", "type": "text"}], {"Dune"}))
    assert "tables" not in detect_intents(text).intents, text


def test_long_messages_are_put_aside_at_once(known):
    """The rules look at every message before anything else runs: prose of the maximum length takes no time."""
    import time

    from app.services.table_requests import TABLE_RULE

    known(*((f"Plan {i}", TWO, {"rent"}) for i in range(40)))
    prose = "and then we went to the shop in March between May and June to buy things for the house " * 90
    started = time.perf_counter()
    for start in ("show me ", "what did I spend ", "add ", "store this: ", "delete ", "change ", "make a table of my "):
        TABLE_RULE.search((start + prose)[:8000])
    assert time.perf_counter() - started < 3


# =========================================================================== chats
@pytest.fixture
def prompts(llm, monkeypatch) -> list[str]:
    """The system prompts the planning model got."""
    from app.services import llm_router

    seen: list[str] = []
    scripted = llm_router.LLMRouter.json

    async def json_call(self, messages, **kwargs):
        if "planner of Elvin Ace" in str(messages[0].get("content")):
            seen.append(str(messages[0]["content"]))
        return await scripted(self, messages, **kwargs)

    monkeypatch.setattr(llm_router.LLMRouter, "json", json_call)
    return seen


def test_a_budget_is_stored_from_a_chat_and_used_in_other_chats(auth_client, llm, fake_llm):
    """The user's example. The requests are clear, so no planning call is needed; the answers see the real numbers."""
    first = say(auth_client, BUDGET)
    assert first["meta"]["tools"] == ["tables.create"] and first["meta"]["plan"]["source"] == "rules"
    [table] = tables(auth_client)
    assert (table["name"], table["rows"], table["source"]) == ("Monthly budget", 3, "ai")
    assert [c["type"] for c in table["columns"]] == ["text", "currency"] and table["chat_id"] == first["chat"]
    assert first["meta"]["artifacts"][0]["url"] == f"/memory#tables-{table['id']}"

    added = say(auth_client, "add coffee 4.50 to my budget")  # a new chat
    assert added["meta"]["tools"] == ["tables.add_rows"]
    assert rows(auth_client, table["id"])["items"][-1]["cells"][0] == "coffee"

    asked = say(auth_client, "what's the total of my budget?")  # and another one
    assert asked["meta"]["tools"] == ["tables.query"]
    assert "plan" not in llm.seen, "a clear request must not wait for the planning model"
    told = next(str(c) for c in reversed(fake_llm.calls) if "Work done for this request" in str(c))
    assert "884.50" in told and "Based on 4 rows" in told


def test_the_models_plan_creates_a_table_and_sees_names_and_columns_only(auth_client, llm, prompts):
    say(auth_client, BUDGET)
    llm.plan = plan(step("s1", "tables.create", {
        "name": "Workouts", "columns": [{"name": "Day", "type": "date"}, {"name": "Exercise", "type": "text"},
                                        {"name": "Minutes", "type": "number"}],
        "rows": [["2026-12-14", "running", 30], ["2026-12-15", "gym", 60]]}))
    reply = say(auth_client, "Please save my workouts from this week in a table. On Monday I ran for half an hour and "
                             "on Tuesday I was in the gym for an hour.")
    assert reply["meta"]["tools"] == ["tables.create"], reply["meta"]["plan"]
    assert {t["name"] for t in tables(auth_client)} == {"Monthly budget", "Workouts"}
    assert "“Monthly budget”: Category (text), Amount (" in prompts[0] and "only from tables.query" in prompts[0]
    assert "transport" not in prompts[0], "the values never go into the planning prompt"


def test_every_planned_request_knows_the_tables(auth_client, llm, prompts):
    """Also when the message itself is about something else that needs planning."""
    expenses(auth_client)
    llm.plan = plan(mode="answer")
    say(auth_client, "Search my files for the meeting report and summarise it")
    assert "“Expenses”: Date (date), Item (text), Category (text), Amount (EUR) - 5 rows" in prompts[0]
    assert "Pizza" not in prompts[0]


def test_show_my_budget_as_a_chart(auth_client, llm):
    say(auth_client, BUDGET)
    chart = say(auth_client, "show my budget as a chart")["meta"]["artifacts"][0]
    assert chart["type"] == "chart"

    async def spec_of(db):
        from app.models.insights import Visualization

        return (await db.get(Visualization, int(chart["url"].rsplit("/", 1)[-1]))).chart["charts"][0]

    spec = run_db(auth_client, spec_of)
    assert spec["labels"] == ["rent", "food", "transport"] and spec["datasets"][0]["data"] == [500, 300, 80]
    assert spec["format"] == "currency"


def test_storing_the_same_name_again_changes_nothing(auth_client):
    expenses(auth_client)
    out = call(auth_client, "tables.create", name="my expenses", rows=[{"A": 1}])
    assert not out["ok"] and "already is a table called “Expenses” with 5 rows" in out["error"]
    assert len(tables(auth_client)) == 1


# =========================================================================== questions
def test_totals_by_month_and_category(auth_client):
    expenses(auth_client)
    march = call(auth_client, "tables.query", table="Expenses", mentions="food", period="March 2026", calc="sum")
    assert "sum of Amount: EUR 39.90" in march["summary"] and march["matched"] == 2
    months = call(auth_client, "tables.query", table="expenses", group_by="month", calc="sum")
    assert months["groups"] == {"2026-01": "sum EUR 40.10", "2026-03": "sum EUR 69.90", "2026-04": "sum EUR 12.00"}
    by = call(auth_client, "tables.query", table="Expenses", group_by="Category", calc=["sum", "count", "average"])
    assert list(by["groups"]) == ["food", "transport", "fun"]  # the biggest first
    assert by["groups"]["food"] == "sum EUR 80.00, count 3, average EUR 26.67"


@pytest.mark.parametrize(("query", "items"), [
    ({"filters": [{"column": "Amount", "op": ">", "value": "€20"}]}, ["Groceries", "Pizza night", "Bus pass"]),
    ({"filters": {"category": "Food"}, "sort": "amount"}, ["Vegetables", "Pizza night", "Groceries"]),
    ({"filters": [{"column": "item", "op": "contains", "value": "pass"}]}, ["Bus pass"]),
    ({"filters": [{"column": "Category", "op": "in", "value": ["fun", "transport"]}]}, ["Bus pass", "Cinema"]),
    ({"filters": [{"column": "Date", "op": "between", "value": ["2026-03-01", "2026-03-28"]}]},
     ["Pizza night", "Vegetables"]),
    ({"date_from": "2026-03-30"}, ["Bus pass", "Cinema"]),
    ({"sort": "Date", "descending": True, "limit": 2}, ["Cinema", "Bus pass"]),
])
def test_filters_dates_and_sorting(auth_client, query, items):
    expenses(auth_client)
    out = call(auth_client, "tables.query", table="Expenses", **query)
    assert [row.split(" | ")[1] for row in out["rows"].values()] == items


def test_nothing_found_says_which_values_there_are(auth_client):
    expenses(auth_client)
    out = call(auth_client, "tables.query", table="Expenses", filters={"Category": "holidays"}, calc="sum")
    assert out["matched"] == 0 and "It has: food, transport, fun" in out["notes"][0]
    out = call(auth_client, "tables.query", table="Expenses", mentions="pizza evening", calc="sum")
    assert out["matched"] == 0 and "sum of Amount: nothing" in out["summary"]
    assert "Pizza night" in next(iter(out["not_counted_but_closest_by_meaning"].values()))


def test_rows_are_embedded_and_found_by_meaning(auth_client):
    expenses(auth_client)

    async def stored(db):
        from sqlalchemy import select

        from app.models.table_models import DataTableRow
        from app.services import embed_backfill

        found = (await db.execute(select(DataTableRow.text, DataTableRow.embedding))).all()
        row = (await db.execute(select(DataTableRow).order_by(DataTableRow.id).limit(1))).scalar_one()
        return found, embed_backfill.text_of(row), DataTableRow in embed_backfill.embedded_models()

    found, text, filled_later = run_db(auth_client, stored)
    assert len(found) == 5 and all(vec is not None for _, vec in found)
    assert filled_later, "rows saved while the embedder is busy get their vector from the backfill"
    assert text == "Date: 2026-01-15; Item: Groceries; Category: food; Amount: EUR 40.10"
    out = call(auth_client, "tables.query", search="pizza night")  # no table named: all of them
    assert next(iter(out["rows"]["Expenses"].values())).startswith("Date: 2026-03-02; Item: Pizza night")


# =========================================================================== wrong values
@pytest.mark.parametrize(("tool", "args", "why"), [
    ("tables.add_rows", {"rows": [["2026-05-01", "Lunch", "food", 9], ["soon", "Tea", "food", 3]]},
     "“soon” is not a date"),
    ("tables.add_rows", {"rows": [{"Item": "Tea", "Amount": "a lot"}]}, "“a lot” is not an amount of money"),
    ("tables.add_rows", {"rows": [{"Item": "Tea", "Amount": "£3"}]}, "is in GBP, but the column “Amount” is in EUR"),
    ("tables.add_rows", {"rows": [{"Item": "Tea", "Shop": "Corner"}]}, "There is no column “Shop”"),
    ("tables.update_rows", {"filters": {"Item": "Cinema"}, "values": {"Amount": "free"}}, "“free” is not an amount"),
    ("tables.update_rows", {"filters": {"Category": "food"}, "values": {"Amount": 1}}, "3 rows fit, so nothing was"),
    ("tables.query", {"calc": "sum", "column": "Item"}, "only numbers and amounts"),
    ("tables.query", {"filters": [{"column": "Amount", "op": "drop table", "value": 1}]}, "is not a comparison"),
    ("tables.query", {"period": "some day"}, "is not a period"),
])
def test_wrong_values_are_refused_and_nothing_changes(auth_client, tool, args, why):
    table_id = expenses(auth_client)["table_id"]
    before = rows(auth_client, table_id)["items"]
    out = call(auth_client, tool, table="Expenses", **args)
    assert out["ok"] is False and why in out["error"], out
    assert rows(auth_client, table_id)["items"] == before


def test_changing_one_row(auth_client):
    table_id = expenses(auth_client)["table_id"]
    out = call(auth_client, "tables.update_rows", table="Expenses", mentions="cinema", values={"Amount": "€14.50"})
    assert out["ok"] and out["changed"] == 1
    assert rows(auth_client, table_id, q="cinema")["items"][0]["cells"] == ["2026-04-02", "Cinema", "fun", "EUR 14.50"]


# =========================================================================== uploads
def test_an_uploaded_sheet_is_saved_as_a_table_from_the_chat(auth_client, llm):
    file_id = add_workspace_file("team_members.csv", (
        "Name;Joined;Code;Active;Fee\nAna Lopes;25/03/2026;007;yes;€1.200,50\n"
        "Bo Berg;04/05/2026;012;no;€80\n").encode())
    chat_id = new_chat(auth_client)
    r = auth_client.post(f"/api/chats/{chat_id}/messages",
                         json={"content": "save this as a table", "effort": "medium", "attachments": [file_id]},
                         headers=api_headers(auth_client, "tables-upload"))
    assert r.status_code == 200, r.text
    drain_jobs()
    reply = assistants(auth_client, chat_id)[-1]
    assert reply["meta"]["tools"] == ["tables.import_file"], reply["meta"]["plan"]
    [table] = tables(auth_client)
    assert (table["name"], table["source"], table["source_name"]) == ("Team members", "upload", "team_members.csv")
    assert [(c["name"], c["type"]) for c in table["columns"]] == [
        ("Name", "text"), ("Joined", "date"), ("Code", "text"), ("Active", "yes/no"), ("Fee", "currency")]
    assert rows(auth_client, table["id"])["items"][0]["cells"] == [
        "Ana Lopes", "2026-03-25", "007", "yes", "EUR 1,200.50"]


def test_an_excel_file_is_stored_through_the_page(auth_client):
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = "Trips"
    for line in (["City", "Nights", "Start"], ["Lisbon", 3, date(2026, 5, 1)], ["Oslo", 2, date(2026, 6, 9)]):
        book.active.append(line)
    book.create_sheet("Notes").append(["x"])
    buf = io.BytesIO()
    book.save(buf)
    up = auth_client.post("/api/data/upload", files={"file": ("trips.xlsx", buf.getvalue())},
                          data={"purpose": "sheet"}, headers=api_headers(auth_client))
    assert up.status_code == 200, up.text
    out = auth_client.post("/api/tables/import", json={"file_id": up.json()["id"]},
                           headers=api_headers(auth_client)).json()
    assert (out["name"], out["rows"]) == ("Trips", 2) and "also has: Notes" in out["notes"][0]
    assert [c["type"] for c in out["columns"]] == ["text", "number", "date"]


def test_a_file_the_chat_was_not_given_is_refused(auth_client):
    file_id = add_workspace_file("other_list.csv", b"a,b\n1,2\n")
    out = call(auth_client, "tables.import_file", chat_id=new_chat(auth_client), file_id=file_id)
    assert not out["ok"] and "has not been granted" in out["error"] and not tables(auth_client)


# =========================================================================== deleting
@pytest.mark.parametrize("yes", [True, False])
def test_a_table_is_deleted_from_a_chat_only_after_a_yes(auth_client, llm, yes):
    say(auth_client, BUDGET)
    reply = say(auth_client, "delete my budget table")
    assert len(tables(auth_client)) == 1 and reply["meta"]["plan"]["steps"][0]["status"] == "pending_approval"
    asked = next(a for a in approvals(auth_client) if a["id"] == reply["meta"]["cards"][0]["approval_id"])
    assert "Monthly budget" in asked["title"] and "3 rows" in asked["summary"]
    decide(auth_client, asked["id"], yes)
    drain_jobs()
    assert len(tables(auth_client)) == (0 if yes else 1)


def test_other_callers_are_asked_too_and_only_the_listed_rows_go(auth_client):
    table_id = expenses(auth_client)["table_id"]
    out = call(auth_client, "tables.delete_rows", table="Expenses", filters={"Category": "food"},
               extra={"approved": True, "approval_id": 999999})  # a made-up approval does not count
    assert out["status"] == "awaiting_approval" and rows(auth_client, table_id)["total"] == 5
    call(auth_client, "tables.add_rows", table="Expenses", rows=[["2026-05-01", "Cheese", "food", 8]])
    decide(auth_client, out["approval_id"])
    left = [r["cells"][1] for r in rows(auth_client, table_id)["items"]]
    assert left == ["Bus pass", "Cinema", "Cheese"]  # the row added after the dialog stays
    out = call(auth_client, "tables.drop", table="Expenses")
    assert out["status"] == "awaiting_approval" and len(tables(auth_client)) == 1


def test_deleting_needs_a_condition(auth_client):
    expenses(auth_client)
    out = call(auth_client, "tables.delete_rows", table="Expenses")
    assert not out["ok"] and "Say which rows" in out["error"]


# =========================================================================== API keys
def api_chat(client, areas: list[str], permission: str = "actions") -> int:
    chat_id = new_chat(client)

    async def bind(db):
        from app.models.api_models import ApiChat, ApiKeyPolicy
        from app.services.api_keys import create_key

        key, _ = await create_key(db, "Shop app")
        db.add(ApiKeyPolicy(key_id=key.id, exec_permission=permission, data_areas=areas))
        db.add(ApiChat(chat_id=chat_id, key_id=key.id, key_name=key.name))
        await db.commit()

    run_db(client, bind)
    from app.services import api_scope

    api_scope.forget_chat(chat_id)
    return chat_id


def test_tables_of_an_api_key_stay_with_that_key(auth_client):
    expenses(auth_client)
    chat = api_chat(auth_client, [])
    made = call(auth_client, "tables.create", chat_id=chat, name="Orders", rows=[{"Item": "Lamp", "Price": 20}])
    assert made["ok"] and "Only the chats of this API key" in made["summary"], made
    assert list(call(auth_client, "tables.list", chat_id=chat)["tables"]) == ["Orders"]
    assert list(call(auth_client, "tables.list", chat_id=new_chat(auth_client))["tables"]) == ["Expenses"]
    for name, args in (("tables.query", {}), ("tables.drop", {}), ("tables.add_rows", {"rows": [{"Item": "x"}]})):
        out = call(auth_client, name, chat_id=chat, table="Expenses", **args)
        assert not out["ok"] and "no table called “Expenses”" in out["error"]
    assert "Expenses" not in str(call(auth_client, "tables.query", chat_id=chat, search="pizza night"))
    shown = {t["name"]: t["api_key_name"] for t in tables(auth_client)}  # the admin sees (and can delete) all of them
    assert shown == {"Orders": "Shop app", "Expenses": None}


def test_an_api_key_may_be_allowed_to_read_the_users_tables(auth_client):
    table_id = expenses(auth_client)["table_id"]
    chat = api_chat(auth_client, ["tables"])
    assert call(auth_client, "tables.query", chat_id=chat, table="Expenses", calc="count")["of"] == 5
    out = call(auth_client, "tables.add_rows", chat_id=chat, table="Expenses", rows=[{"Item": "Tea", "Amount": 1}])
    assert not out["ok"] and "reading only" in out["error"] and rows(auth_client, table_id)["total"] == 5


def test_a_read_only_key_cannot_store_tables(auth_client):
    out = call(auth_client, "tables.create", chat_id=api_chat(auth_client, [], "read"), name="Orders", rows=[{"A": 1}])
    assert out.get("not_permitted") and not tables(auth_client)


# =========================================================================== limits
def test_limits(auth_client, monkeypatch):
    from app.core.limits import LIMITS

    expenses(auth_client)
    monkeypatch.setitem(LIMITS, "data_table_rows", 5)
    out = call(auth_client, "tables.add_rows", table="Expenses", rows=[["2026-05-01", "Tea", "food", 2]])
    assert not out["ok"] and "The limit is 5 rows per table" in out["error"]
    monkeypatch.setitem(LIMITS, "data_table_columns", 2)
    out = call(auth_client, "tables.create", name="Wide", rows=[{"a": 1, "b": 2, "c": 3}])
    assert not out["ok"] and "over the limit of 2" in out["error"]
    monkeypatch.setitem(LIMITS, "data_tables_total", 1)
    out = call(auth_client, "tables.create", name="Second", rows=[{"a": 1}])
    assert not out["ok"] and out["error"] == "Limit reached: tables (max 1)."


# =========================================================================== the Memory page
def test_the_memory_page_has_the_tables_section(auth_client):
    page = auth_client.get("/memory", headers={"accept": "text/html"})
    assert page.status_code == 200
    for part in ('id="tables"', 'id="tables-upload"', 'id="table-delete"', "js/pages/memory_tables.js"):
        assert part in page.text


def test_the_page_sorts_pages_edits_exports_and_deletes(auth_client):
    table_id = expenses(auth_client)["table_id"]
    call(auth_client, "tables.add_rows", table="Expenses", rows=[["2026-06-01", "=1+1", "fun", -5]])
    page = rows(auth_client, table_id, sort=3, descending=True, limit=2)
    assert [r["cells"][1] for r in page["items"]] == ["Groceries", "Bus pass"] and page["total"] == 6
    assert page["next_offset"] == 2 and rows(auth_client, table_id, q="vegeta")["total"] == 1

    url = f"/api/tables/{table_id}"
    cell = f"{url}/rows/{page['items'][0]['id']}"
    r = auth_client.patch(cell, json={"column": 3, "value": "45.25"}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["cells"][3] == "EUR 45.25" and r.json()["raw"][3] == "45.25"
    bad = auth_client.patch(cell, json={"column": 0, "value": "soon"}, headers=api_headers(auth_client))
    assert bad.status_code == 400 and "“soon” is not a date" in bad.json()["detail"]

    csv = auth_client.get(f"{url}/export.csv", headers=api_headers(auth_client))
    assert "attachment" in csv.headers["content-disposition"] and csv.content.startswith(b"\xef\xbb\xbf")
    lines = csv.content.decode("utf-8-sig").splitlines()
    assert lines[0] == "Date,Item,Category,Amount (EUR)" and lines[1] == "2026-01-15,Groceries,food,45.25"
    assert lines[-1] == "2026-06-01,'=1+1,fun,-5"  # a text that looks like a formula is never run

    renamed = auth_client.patch(url, json={"name": "Spending"}, headers=api_headers(auth_client)).json()
    assert renamed["name"] == "Spending"
    assert auth_client.delete(cell, headers=api_headers(auth_client)).status_code == 200
    assert auth_client.delete(url, headers=api_headers(auth_client)).json()["rows"] == 5
    assert auth_client.get(f"{url}/rows", headers=api_headers(auth_client)).status_code == 404


def test_a_deleted_chat_keeps_its_tables(auth_client, llm):
    reply = say(auth_client, BUDGET)
    auth_client.delete(f"/api/chats/{reply['chat']}", headers=api_headers(auth_client))
    [table] = tables(auth_client)
    assert table["rows"] == 3 and table["chat_id"] is None


def test_names_and_values_are_encrypted_at_rest(auth_client):
    expenses(auth_client)

    async def raw(db):
        from sqlalchemy import text

        return str((await db.execute(text("select name, columns from data_tables"))).all()) + str(
            (await db.execute(text("select cells, text from data_table_rows"))).all())

    stored = run_db(auth_client, raw)
    assert "enc1:" in stored and not any(w in stored for w in ("Expenses", "Pizza", "Category", "22.5"))


def test_the_claim_checker_knows_the_tables():
    from app.services.planner import check_claims

    assert check_claims("I've saved your budget.", [])
    assert not check_claims("I've saved your budget.", ["tables.create"])
    assert not check_claims("I've added coffee to your budget.", ["tables.add_rows"])
    assert check_claims("I've deleted your budget.", ["tables.query"])
    assert not check_claims("I've deleted your budget.", ["tables.drop"])


def test_tables_need_a_login(auth_client):
    auth_client.cookies.clear()
    r = auth_client.get("/api/tables", headers={"accept": "application/json"}, follow_redirects=False)
    assert r.status_code in (302, 303, 401)
