"""Version history cap: editor autosaves of one burst replace each other (one version per burst, the number still
moves on so other devices see the change); explicit saves, restores, forced "keep mine" saves and AI edits always add
a version; 60 autosaves do not use up the 50-version cap. Both the files-module writer and the built-in fallback."""

from __future__ import annotations

import asyncio
import copy
import uuid

import pytest
from sqlalchemy import select

from tests.conftest import api_headers


@pytest.fixture
def office(auth_client):
    from app.core.access import INTEGRITY

    INTEGRITY["blocked"] = False
    yield auth_client
    INTEGRITY["blocked"] = False


def uid() -> str:
    return uuid.uuid4().hex[:8]


def run(coro):
    return asyncio.run(coro)


def new_doc(client, title: str) -> dict:
    r = client.post("/api/office/files", json={"kind": "doc", "title": title}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def content_of(client, file_id: int) -> dict:
    return client.get(f"/api/office/files/{file_id}", headers=api_headers(client)).json()["content"]


def save(client, file_id: int, content: dict, base: int | None, **extra):
    body = {"content": content, "base_version": base, "client": "test", **extra}
    return client.put(f"/api/office/files/{file_id}", json=body, headers=api_headers(client))


def edit(content: dict, text: str) -> dict:
    out = copy.deepcopy(content)
    out["blocks"][-1] = {"id": "bedit1", "type": "paragraph", "runs": [{"t": text}]}
    return out


async def _versions(file_id: int) -> list[tuple[int, str, str, str]]:
    from app.db.session import get_sessionmaker
    from app.models.files import FileVersion

    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(FileVersion).where(FileVersion.file_id == file_id)
                                 .order_by(FileVersion.version_no.desc()))).scalars().all()
        return [(v.version_no, v.author, v.note, v.blob_path) for v in rows]


def numbers(file_id: int) -> list[int]:
    return [v[0] for v in run(_versions(file_id))]


def _burst_cycle(office) -> None:
    f = new_doc(office, f"Autosave {uid()}")
    base = content_of(office, f["id"])
    r = save(office, f["id"], edit(base, "a"), 1)  # autosave (the default note) -> v2 starts a burst
    assert r.status_code == 200 and r.json()["version"] == 2
    r = save(office, f["id"], edit(base, "ab"), 2)  # same burst -> v3 replaces v2
    assert r.status_code == 200 and r.json()["version"] == 3
    r = save(office, f["id"], edit(base, "abc"), 3)
    assert r.json()["version"] == 4
    assert numbers(f["id"]) == [4, 1]
    # a stale autosave is still refused (the number moved on, other devices see the change)
    stale = save(office, f["id"], edit(base, "other device"), 3)
    assert stale.status_code == 409 and stale.json()["version"] == 4
    # an explicit save always adds a version and ends the burst
    r = save(office, f["id"], edit(base, "saved"), 4, note="saved")
    assert r.json()["version"] == 5 and numbers(f["id"]) == [5, 4, 1]
    r = save(office, f["id"], edit(base, "new burst"), 5)
    assert r.json()["version"] == 6 and numbers(f["id"]) == [6, 5, 4, 1]
    r = save(office, f["id"], edit(base, "new burst 2"), 6)
    assert r.json()["version"] == 7 and numbers(f["id"]) == [7, 5, 4, 1]
    # "keep mine" over a conflict is a deliberate version
    r = save(office, f["id"], edit(base, "forced"), 2, force=True)
    assert r.json()["version"] == 8 and numbers(f["id"]) == [8, 7, 5, 4, 1]
    latest = content_of(office, f["id"])
    assert latest["blocks"][-1]["runs"][0]["t"] == "forced"
    v7 = office.get(f"/api/office/files/{f['id']}/versions/7", headers=api_headers(office)).json()["content"]
    assert v7["blocks"][-1]["runs"][0]["t"] == "new burst 2"


def test_autosaves_of_a_burst_replace_each_other(office):
    _burst_cycle(office)


def test_autosaves_coalesce_with_the_builtin_fallback_writer_too(office, monkeypatch):
    from app.services.office import store

    monkeypatch.setattr(store, "_FORCE_FALLBACK", True)
    _burst_cycle(office)


def test_the_superseded_autosave_blob_is_removed(office):
    from app.services.office import store

    f = new_doc(office, f"Blobs {uid()}")
    base = content_of(office, f["id"])
    save(office, f["id"], edit(base, "one"), 1)
    first = {v[0]: v[3] for v in run(_versions(f["id"]))}[2]
    assert store.blob_abs(first).is_file()
    save(office, f["id"], edit(base, "two"), 2)
    assert not store.blob_abs(first).exists()


def test_a_burst_ends_after_its_window(office, monkeypatch):
    from app.services.office import store

    f = new_doc(office, f"Window {uid()}")
    base = content_of(office, f["id"])
    save(office, f["id"], edit(base, "a"), 1)
    monkeypatch.setattr(store, "AUTOSAVE_COALESCE_S", 0)  # every burst is over at once
    save(office, f["id"], edit(base, "b"), 2)
    save(office, f["id"], edit(base, "c"), 3)
    assert numbers(f["id"]) == [4, 3, 2, 1]


def test_ai_edits_always_create_a_version(office):
    from app.db.session import get_sessionmaker
    from app.services.office import store

    f = new_doc(office, f"AI {uid()}")
    base = content_of(office, f["id"])
    save(office, f["id"], edit(base, "user typing"), 1)

    async def ai_save(text: str, version: int) -> dict:
        async with get_sessionmaker()() as db:
            wf = await store.get_file(db, f["id"])
            return await store.save(db, wf, edit(base, text), base_version=version, author="ai",
                                    note="AI edit: x", done=True)

    assert run(ai_save("ai 1", 2))["version"] == 3
    save(office, f["id"], edit(base, "user again"), 3)
    assert numbers(f["id"]) == [4, 3, 2, 1]  # the autosave after the AI edit starts a new burst
    versions = run(_versions(f["id"]))
    assert versions[1][1] == "ai"


def test_sixty_autosaves_do_not_use_up_the_version_cap(office):
    f = new_doc(office, f"Cap {uid()}")
    base = content_of(office, f["id"])
    save(office, f["id"], edit(base, "explicit"), 1, note="saved")
    version = 2
    for n in range(60):
        r = save(office, f["id"], edit(base, f"typing {n}"), version)
        assert r.status_code == 200, r.text
        version = r.json()["version"]
    assert version == 62 and numbers(f["id"]) == [62, 2, 1]
