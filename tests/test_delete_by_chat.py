"""Deleting files, music, pictures, memories, notes, to-dos, reminders and contacts by chat (Prompt 95): the right
things are found, the dialog lists exactly them, only what stays ticked goes, and files come back from the bin."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select

from app.core.limits import LIMITS
from app.models.approvals import Approval
from app.models.files import WorkspaceFile
from app.models.media import MediaItem
from app.models.memory import Memory
from app.models.productivity import Contact, Note, Reminder, Todo
from app.services import removals
from app.services.removals import KINDS, find, read
from tests.conftest import ADMIN_PASS, api_headers, drain_jobs, run_db
from tests.test_approvals_ux import DIALOG, _connected
from tests.test_ui_paging import _no_pending_approvals, chromium, open_page  # noqa: F401  (chromium is a fixture)

NOW = datetime(2026, 12, 20, 15, 0, tzinfo=UTC)


@pytest.fixture
def clean(auth_client):
    """No things of other tests, and nothing that waits for a decision."""
    async def wipe(db):
        from app.services import file_ops

        files = select(MediaItem.file_id).where(MediaItem.file_id.is_not(None))
        for row in (await db.execute(select(WorkspaceFile).where(WorkspaceFile.id.in_(files)))).scalars().all():
            await file_ops.trash_file(db, row)
            await file_ops.purge(db, ids=[row.id])
        for model in (MediaItem, Memory, Note, Todo, Reminder, Contact):
            await db.execute(delete(model))
        await db.commit()

    run_db(auth_client, wipe)
    run_db(auth_client, _no_pending_approvals)
    yield auth_client
    run_db(auth_client, wipe)


def add(client, *rows: Any) -> list[int]:
    async def work(db):
        db.add_all(rows)
        await db.commit()
        return [r.id for r in rows]

    return run_db(client, work)


def song(client, title: str, *, kind: str = "music", days_ago: float = 0) -> tuple[int, int]:
    """A library entry with a real file in the workspace: ``(entry, file)``."""
    async def work(db):
        folder, ext = {"music": ("music", "wav"), "image": ("images", "png"), "video": ("videos", "mp4")}[kind]
        row = await _file(db, title, folder, ext)
        item = MediaItem(kind=kind, title=title, file_id=row.id, source="generated", moods=[], tags=[], meta={},
                         created_at=datetime.now(UTC) - timedelta(days=days_ago))
        db.add(item)
        await db.commit()
        return item.id, row.id

    return run_db(client, work)


async def _file(db, title: str, folder: str, ext: str) -> WorkspaceFile:
    from app.services import workspace as ws

    rel = f"{folder}/{title.lower().replace(' ', '-')}-{datetime.now(UTC).timestamp():.6f}.{ext}"
    path = ws.resolve(rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"data of " + title.encode())
    row = WorkspaceFile(path=rel, name=Path(rel).name, category=folder, mime="application/octet-stream",
                        size=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest(), origin="ai",
                        scan_status="clean")
    db.add(row)
    await db.flush()
    return row


def names(client, kind: str, which: Any, **kw: Any) -> list[str]:
    """What would be ticked."""
    return [t.name for t in run_db(client, lambda db: find(db, KINDS[kind], which, **kw)).ticked]


# ------------------------------------------------------------------------------------------------ what was said
@pytest.mark.parametrize(("which", "kind", "expected"), [
    ("the song Calm Piano", "music", {"names": ["Calm Piano"]}),
    ("song 12 “Calm Piano”", "music", {"ids": [12]}),
    (7, "music", {"ids": [7]}),
    ([3, "5"], "music", {"ids": [3, 5]}),
    ("all my music", "music", {"every": True}),
    ("the last one", "music", {"newest": 1}),
    ("the last three songs", "music", {"newest": 3}),
    ("the oldest song", "music", {"oldest": 1}),
    ("all finished to-dos", "to-do", {"finished": True, "every": True}),
    ("my to-do list", "to-do", {"every": True}),
    ("my note about the boiler", "note", {"names": ["my about the boiler"]}),
    ("the file Budget 2026.xlsx", "file", {"names": ["Budget 2026.xlsx"]}),
    ("my song", "music", {"clear": False}),
    ("me", "memory", {"every": True}),
    ("all my memories", "memory", {"every": True}),
    ("that my last job was in the harbour", "memory", {"names": ["my last job was in the harbour"], "newest": 0}),
])
def test_what_is_meant(which, kind, expected):
    said = read(which, KINDS[kind], NOW)
    for name, value in expected.items():
        assert getattr(said, name) == value, (which, said)


def test_times_are_understood():
    midnight = NOW.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    assert read("all pictures from yesterday", KINDS["image"], NOW).after == midnight - timedelta(days=1)
    assert read("all pictures from yesterday", KINDS["image"], NOW).before == midnight
    assert read("notes older than 3 months", KINDS["note"], NOW).before == NOW - timedelta(days=90)
    assert read("the songs from last week", KINDS["music"], NOW).after == NOW - timedelta(days=7)


# ------------------------------------------------------------------------------------------------ finding
def test_songs_are_found_by_title_time_and_number(clean):
    piano, _ = song(clean, "Calm Piano")
    song(clean, "Rain Walk", days_ago=1.5)
    song(clean, "Rain Drops", days_ago=40)
    assert names(clean, "music", "the song calm piano") == ["Calm Piano"]
    assert names(clean, "music", f"song {piano}") == ["Calm Piano"]
    assert names(clean, "music", "the last song") == ["Calm Piano"]
    assert names(clean, "music", "songs about rain") == ["Rain Walk", "Rain Drops"]  # several are meant
    assert names(clean, "music", "all my music") == ["Calm Piano", "Rain Walk", "Rain Drops"]
    assert names(clean, "music", "songs older than a week") == ["Rain Drops"]
    nothing = run_db(clean, lambda db: find(db, KINDS["music"], "the song Moonlight"))
    assert not nothing.things and "No song fits “Moonlight”" in nothing.problem and "Calm Piano" in nothing.problem


def test_when_it_is_not_clear_the_user_picks(clean):
    """"Delete my song" with several of them: they are listed, and none is ticked."""
    song(clean, "Calm Piano")
    song(clean, "Rain Walk")
    for which in ("my song", "the rain song or piano"):
        found = run_db(clean, lambda db, which=which: find(db, KINDS["music"], which))
        assert not found.ticked, which
    assert len(run_db(clean, lambda db: find(db, KINDS["music"], "my song")).things) == 2


@pytest.mark.parametrize("title", ["Yesterday", "All of Me", "The Last Song", "First Light"])
def test_a_title_is_a_title_also_when_it_sounds_like_a_time(clean, title):
    song(clean, title)
    song(clean, "Calm Piano")
    assert names(clean, "music", f"the song {title}") == [title]


def test_notes_to_dos_reminders_contacts_and_files_are_found(clean):
    later = datetime.now(UTC) + timedelta(days=1)
    for row in (Note(title="Boiler", body="Call the plumber"), Note(title="Groceries", body="milk, bread"),
                Todo(title="Buy milk"), Todo(title="Pay the rent", done=True),
                Reminder(text="Dentist", remind_at=later), Contact(name="Riley Stone", email="riley@example.org"),
                Contact(name="Sam Field")):
        add(clean, row)
    assert names(clean, "note", "my note about the boiler") == ["Boiler"]
    assert names(clean, "note", "the note with the plumber") == ["Boiler"]  # its text counts when no title fits
    assert names(clean, "to-do", "milk from my to-do list") == ["Buy milk"]
    assert names(clean, "to-do", "all finished to-dos") == ["Pay the rent"]
    assert len(names(clean, "to-do", "my to-do list")) == 2
    assert names(clean, "reminder", "the reminder about the dentist") == ["Dentist"]
    assert names(clean, "contact", "Riley from my contacts") == ["Riley Stone"]
    _item, file_id = song(clean, "Kestrel")  # a word no other test's file has ("report.pdf" of another test made two)
    assert names(clean, "file", "the file kestrel") and names(clean, "file", f"file {file_id} “kestrel.wav”")


def test_memories_are_found_by_what_they_are_about(clean):
    add(clean, Memory(kind="like", content="Likes green tea"),
        Memory(kind="fact", content="Worked at the harbour office"),
        Memory(kind="error", content="Answered about green tea wrongly"))
    assert names(clean, "memory", "I like green tea") == ["Likes green tea"]  # never the app's own notes on mistakes
    assert names(clean, "memory", "my old job at the harbour") in ([], ["Worked at the harbour office"])
    assert names(clean, "memory", "the harbour") == ["Worked at the harbour office"]
    assert sorted(names(clean, "memory", "all my memories")) == ["Likes green tea", "Worked at the harbour office"]
    assert "nothing about" in run_db(clean, lambda db: find(db, KINDS["memory"], "quantum chromodynamics")).problem


# ------------------------------------------------------------------------------------------------ in a chat
def say(client, text: str, chat: int | None = None) -> tuple[int, dict[str, Any]]:
    chat = chat or client.post("/api/chats", json={}, headers=api_headers(client)).json()["id"]
    r = client.post(f"/api/chats/{chat}/messages", json={"content": text}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    drain_jobs()
    return chat, replies(client, chat)[-1]


def replies(client, chat: int) -> list[dict[str, Any]]:
    items = client.get(f"/api/chats/{chat}/messages?limit=50", headers=api_headers(client)).json()["items"]
    return [m for m in items if m["role"] == "assistant"]


def waiting(client) -> list[dict[str, Any]]:
    return client.get("/api/approvals?status=pending", headers=api_headers(client)).json()["items"]


def decide(client, approval: dict[str, Any], approve: bool = True, **body: Any):
    r = client.post(f"/api/approvals/{approval['id']}", json={"approve": approve, **body},
                    headers=api_headers(client))
    drain_jobs()
    return r


def library(client) -> list[str]:
    return [i["title"] for i in client.get("/api/media/items", headers=api_headers(client)).json()["items"]]


def test_a_song_is_deleted_after_the_approval_and_comes_back(clean, fake_llm):
    song(clean, "Calm Piano")
    song(clean, "Rain Walk")
    fake_llm.calls.clear()
    chat, first = say(clean, "delete the song Calm Piano")
    (asked,) = waiting(clean)
    assert asked["kind"] == "media.delete" and asked["title"] == "Delete the song “Calm Piano”?"
    assert [i["label"] for i in asked["preview"]["pick"]["items"]] == ["Calm Piano"]
    assert "recycle bin" in asked["summary"]
    assert not asked["requires_password"] and "Calm Piano" in first["content"]
    assert len(library(clean)) == 2  # nothing happened yet
    assert decide(clean, asked).status_code == 200
    told = replies(clean, chat)[-1]["content"]
    assert told.startswith("Deleted the song “Calm Piano”.") and "recycle bin" in told
    assert library(clean) == ["Rain Walk"]
    _, back = say(clean, "bring it back", chat)
    assert back["content"].startswith("Back again: “Calm Piano”")
    assert sorted(library(clean)) == ["Calm Piano", "Rain Walk"]
    assert not [c for c in fake_llm.calls if "chat titles" not in str(c[0]["content"])]  # none of it needs a model


def test_declined_means_nothing_is_deleted(clean, fake_llm):
    song(clean, "Calm Piano")
    say(clean, "delete all my music")
    assert decide(clean, waiting(clean)[0], approve=False).status_code == 200
    assert library(clean) == ["Calm Piano"]


def test_only_what_stays_ticked_goes(clean, fake_llm):
    ids = add(clean, *[Note(title=f"Idea {n}", body="x") for n in range(4)])
    say(clean, "delete all my notes")
    (asked,) = waiting(clean)
    listed = asked["preview"]["pick"]["items"]
    assert asked["title"] == "Delete 4 notes?" and all(i["on"] for i in listed)
    assert "can't be undone" in asked["summary"]
    assert decide(clean, asked, picked=[ids[0], ids[2], 999_999]).status_code == 200  # nothing can be added

    async def left(db):
        return sorted(n.title for n in (await db.execute(select(Note))).scalars())

    assert run_db(clean, left) == ["Idea 1", "Idea 3"]


def test_an_unclear_request_needs_a_tick(clean, fake_llm):
    ids = [song(clean, t)[0] for t in ("Calm Piano", "Rain Walk")]
    say(clean, "delete my song")
    (asked,) = waiting(clean)
    assert asked["title"] == "Which song should be deleted?"
    refused = decide(clean, asked)
    assert refused.status_code == 400 and "tick" in refused.json()["detail"] and len(library(clean)) == 2
    assert decide(clean, asked, picked=[ids[1]]).status_code == 200 and library(clean) == ["Calm Piano"]


def test_forgetting_many_things_needs_the_password(clean, fake_llm, monkeypatch):
    monkeypatch.setitem(LIMITS, "delete_without_password", 2)
    add(clean, *[Memory(kind="like", content=f"Likes tea number {n}") for n in range(3)])
    chat, _ = say(clean, "delete everything you know about me")
    (asked,) = waiting(clean)
    assert asked["requires_password"] and asked["risk"] == "high" and asked["title"] == "Delete 3 memories?"
    assert decide(clean, asked).status_code == 403
    assert decide(clean, asked, password=ADMIN_PASS).status_code == 200
    assert names(clean, "memory", "all") == [] and "Deleted 3 memories" in replies(clean, chat)[-1]["content"]


def test_nothing_fits(clean, fake_llm, monkeypatch):
    song(clean, "Calm Piano")
    from app.services import planner

    async def another_way(self, step, budget):
        raise AssertionError("it searched again although nothing fits")

    monkeypatch.setattr(planner.PlanRun, "_llm_alternatives", another_way)
    _, reply = say(clean, "delete the song Moonlight")
    assert not waiting(clean) and "No song fits “Moonlight”" in reply["content"]
    assert "Nothing was deleted" in reply["content"]

    async def lessons(db):
        rows = (await db.execute(select(Memory).where(Memory.kind == "error"))).scalars()
        return [m.content for m in rows if "Moonlight" in m.content]

    assert run_db(clean, lessons) == []  # it is an answer, not a mistake to learn from


def test_delete_it_means_the_last_thing(clean, fake_llm):
    chat, _ = say(clean, "add a to-do: buy oat milk")
    say(clean, "delete it", chat)
    (asked,) = waiting(clean)
    assert asked["kind"] == "todo.delete" and asked["title"] == "Delete this to-do?"
    assert [i["label"] for i in asked["preview"]["pick"]["items"]] == ["Buy oat milk"]


def test_private_texts_stay_out_of_the_plain_columns(clean, fake_llm):
    """Notes, memories, to-dos, reminders and contacts are encrypted at rest; the title and the result of an approval,
    the audit log and the activity log are not."""
    from sqlalchemy import text

    add(clean, Note(title="Zephyrium boiler", body="x"), Note(title="Zephyrium stove", body="x"))
    chat, first = say(clean, "delete my notes about the zephyrium")
    assert "“Zephyrium stove”, “Zephyrium boiler”" in first["content"]
    assert decide(clean, waiting(clean)[0]).status_code == 200
    assert replies(clean, chat)[-1]["content"] == "Deleted 2 notes: “Zephyrium stove”, “Zephyrium boiler”."

    async def stored(db):
        found = []
        for query in ("SELECT title, result FROM approvals", "SELECT action, target, detail FROM audit_log"):
            found += [str(r) for r in (await db.execute(text(query))).all()]
        return found

    plain = run_db(clean, stored)
    assert plain and not [row for row in plain if "ephyrium" in row]


@pytest.mark.parametrize("text", ["forget it", "don't forget to buy milk", "how do I delete a note?",
                                  "remove the background from this picture", "add a to-do: delete old files",
                                  "remind me to delete old photos tomorrow at 9"])
def test_these_delete_nothing(clean, fake_llm, text):
    from app.skills import routing

    found = routing.match(text)
    assert not set(found) & {"forget", "media_delete", "file_delete", "delete_item"}, (text, found)


# ------------------------------------------------------------------------------------------------ found live
@pytest.mark.parametrize(("text", "intent"), [
    ("delete the song Rain Walk", "media_delete"), ("delete the file umbrella.txt", "file_delete"),
    ("delete my note about the weather in Oslo", "delete_item"), ("forget that I like sunny weather", "forget"),
    ("delete the document about Tesla stock prices", "file_delete"), ("delete the picture sunset.png", "file_delete"),
])
def test_the_words_of_a_name_ask_for_nothing_else(text, intent):
    """"delete the file umbrella.txt" was also a question about the weather, so the model planned it and guessed a
    file number."""
    from app.skills import routing

    found = routing.match(text)
    assert found[0] == intent and not set(found) - {intent, "files"} and routing.direct(found, text)
    both = routing.match("delete the song Rain. What is the weather in Oslo?")
    assert "media_delete" in both and not routing.direct(both, "delete the song Rain. What is the weather in Oslo?")


def test_a_guessed_file_number_is_not_used(clean, fake_llm):
    """The model planned files.delete with a number it made up: the name the user wrote counts."""
    from app.skills.files_tools import files_delete
    from app.skills.tools import ToolContext

    _, right = song(clean, "Umbrella")
    _, wrong = song(clean, "Groceries")

    async def name_of(db):
        return (await db.get(WorkspaceFile, right)).name

    name = run_db(clean, name_of)
    for number in (wrong, 987_654):
        ctx = ToolContext(extra={"user_text": f"please delete {name}, I do not need it"})
        out = run_db(clean, lambda db, ctx=ctx, number=number: files_delete(ctx, file_id=number))
        assert out["pending_approval"] and out["names"] == [name]


def test_a_sentence_with_that_is_no_follow_up():
    from app.services import follow_up as f

    earlier = f.Earlier(requests=["make a note"], items=[{"kind": "note", "id": 61, "title": "Boiler"}],
                        tools=["notes.add"], answer="Saved.")
    assert not f.leans("Remember that my sister lives in Graz", earlier)
    assert f.leans("remember that", earlier) and f.leans("save that as a note", earlier)
    assert not f.faithful("Update note 61 “Boiler” to x and remember that my sister lives in Graz",
                          "remember that my sister lives in Graz", earlier)
    assert f.faithful("Add water 450 to note 61 “Boiler”", "add water 450", earlier)


def test_names_do_not_decide_the_language():
    from app.services.text_fix import in_english

    for text in ("Delete note 61 “zz”", "delete the file Prallhans Zephyr.txt", "delete the song Zauberflöte"):
        assert in_english(text), text
    for text in ("Lösche die Datei Bericht bitte", "Supprime la chanson Calm Piano", "Borra la nota Compras"):
        assert not in_english(text), text


def test_a_folder_nobody_asked_for_does_not_lose_the_file(clean):
    """The model filed a text file into "projects", the app refused that folder, and nothing was saved."""
    from app.skills.files_tools import files_create
    from app.skills.tools import ToolContext

    said = "create a text file called fern-care.txt with the text: water them on Sundays"
    out = run_db(clean, lambda db: files_create(ToolContext(extra={"user_text": said}), name="fern-care.txt",
                                                done=True, content="water them on Sundays", folder="projects"))
    assert out["ok"] and out["file"]["path"].startswith("text/"), out
    asked = "save a text file notes-x.txt in the projects folder with the text: hi"
    refused = run_db(clean, lambda db: files_create(ToolContext(extra={"user_text": asked}), name="notes-x.txt",
                                                    done=True, content="hi", folder="projects"))
    assert refused["ok"] is False and "cannot be stored" in refused["error"]  # what the user asked for is not changed


def test_delete_it_after_a_file_was_made():
    from app.services import follow_up as f

    (item,) = f.items_from([("files.create", {"ok": True, "file": {"id": 9, "name": "umbrella.txt"}})])
    assert item == {"kind": "file", "id": 9, "title": "umbrella.txt"}
    earlier = f.Earlier(requests=["make a file"], items=[item], tools=["files.create"], answer="Done.", one=item)
    assert f.plainly("delete it", earlier).text == "Delete file 9 “umbrella.txt”"
    (made,) = f.items_from([("music.generate", {"ok": True, "items": [{"id": 4, "title": "Rain", "kind": "music"}]})])
    assert made["kind"] == "song"


# ------------------------------------------------------------------------------------------------ around it
def test_the_library_follows_the_recycle_bin(clean):
    """A song whose file was deleted on the Files page stayed in the library and could not be played."""
    _, file_id = song(clean, "Calm Piano")
    assert clean.delete(f"/api/files/{file_id}", headers=api_headers(clean)).status_code == 200
    assert library(clean) == []
    assert clean.post(f"/api/files/{file_id}/restore", headers=api_headers(clean)).status_code == 200
    assert library(clean) == ["Calm Piano"]

    async def for_good(db):
        from app.services import file_ops

        row = await db.get(WorkspaceFile, file_id)
        await file_ops.trash_file(db, row)
        await file_ops.purge(db, ids=[file_id])
        return (await db.execute(select(MediaItem))).scalars().all()

    assert run_db(clean, for_good) == []  # no entry is left without its file


def test_the_chat_of_an_api_key_never_forgets_the_users_memories():
    from app.services import api_scope

    assert "memory.forget" in api_scope.NEVER
    for tool, area in (("media.delete", "media"), ("notes.delete", "notes"), ("contacts.delete", "contacts"),
                       ("files.delete", "files"), ("files.undelete", "files")):
        assert api_scope.needs(tool) == (area,)


def test_every_delete_tool_asks_by_itself():
    from app.services.approvals import has_executor
    from app.skills import schema
    from app.skills.delete_tools import DELETE_TOOLS
    from app.skills.tools import FLOWS, TOOLS, WRITE

    for name in (*DELETE_TOOLS, "files.delete"):
        assert has_executor(name) and schema.contract_tool(name).approval and FLOWS[name].effect == WRITE
        assert "asks" in TOOLS[name].description


def test_what_was_deleted_is_told_from_the_records(clean, fake_llm):
    """"What did you delete today?" was struck through as unproven, and it said that the note is in the recycle bin."""
    from app.services.planner import correct_claims
    from app.skills.activity_tools import search_activity

    add(clean, Note(title="Boiler", body="x"), Note(title="Stove", body="x"))
    say(clean, "delete my note about the boiler")
    decide(clean, waiting(clean)[0])
    say(clean, "delete my note about the stove")
    decide(clean, waiting(clean)[0], approve=False)
    found = run_db(clean, lambda db: search_activity("what did you delete?"))
    told = str(found)
    assert "Deleted the note “Boiler”." in told and "recycle bin" not in told
    assert "Delete this note? - not done: “Stove”" in told
    answer = "Yes, I deleted the note “Boiler”."
    assert correct_claims(answer, ["activity.search"]) == (answer, [])
    assert correct_claims(answer, ["activity.search"], pending=["Delete a note"])[1]  # nothing ran yet
    assert correct_claims(answer, [])[1]


# ------------------------------------------------------------------------------------------------ the dialog
def test_the_dialog_has_a_tick_per_thing(chromium, clean):  # noqa: F811
    ids = add(clean, *[Note(title=f"Idea {n}", body="x") for n in range(3)])

    async def ask(db):
        found = await find(db, KINDS["note"], "all")
        db.add(Approval(kind="notes.delete", title="Delete 3 notes?", summary="Only what is ticked.", risk="medium",
                        status="pending", payload={"thing": "note", "ids": ids},
                        preview={"pick": {"what": "notes", "items": [
                            {"id": t.id, "label": t.name, "detail": t.detail, "on": True} for t in found.things]}}))
        await db.commit()

    run_db(clean, ask)
    clean.post("/api/notifications/read", json={}, headers=api_headers(clean))  # the bell counts those as well
    page, errors = open_page(chromium, clean, "/reminders", approvals=True)
    page.wait_for_function("document.querySelector('#notif-count').textContent === '1'")
    _connected(page)
    dialog = page.locator(DIALOG)
    dialog.wait_for(timeout=20_000)
    boxes = dialog.locator("input[type=checkbox]")
    approve = dialog.get_by_role("button", name="Approve")
    assert boxes.count() == 3 and "3 of 3 notes ticked" in dialog.inner_text() and approve.is_enabled()
    dialog.get_by_role("button", name="Tick none").click()
    assert approve.is_disabled() and "0 of 3" in dialog.inner_text()
    dialog.get_by_text("Idea 1").click()  # the whole line is the target
    assert approve.is_enabled()
    approve.click()
    dialog.wait_for(state="detached", timeout=10_000)
    assert not errors

    async def left(db):
        return sorted(n.title for n in (await db.execute(select(Note))).scalars())

    assert run_db(clean, left) == ["Idea 0", "Idea 2"]


def test_the_answer_says_what_went_and_what_did_not():
    note, file = KINDS["note"], KINDS["file"]
    assert removals.told(note, ["Boiler"]) == "Deleted the note “Boiler”."
    many = removals.told(file, [f"a{n}.txt" for n in range(10)])
    assert many.startswith("Deleted 10 files: “a0.txt”") and "and 2 more" in many and "/files?view=recycle" in many
    assert "Not deleted - “x”: it is open" in removals.told(file, [], ["“x”: it is open"])
