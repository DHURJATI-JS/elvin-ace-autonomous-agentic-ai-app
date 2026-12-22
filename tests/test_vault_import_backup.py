"""Password vault import / encrypted backup / restore: the browser parses and encrypts, the server stores ciphertext
only - batch import is all or nothing and capped, restore only fills an empty vault and validates every entry."""

from __future__ import annotations

import asyncio
import base64
import json
import os

import pytest
from sqlalchemy import select

from tests.conftest import ADMIN_PASS, api_headers


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def box(n: int = 64) -> str:
    return json.dumps({"v": 1, "iv": b64(os.urandom(12)), "ct": b64(os.urandom(n))}, separators=(",", ":"))


def meta() -> dict:
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iterations": 600000, "salt": b64(os.urandom(16)),
            "check": {"v": 1, "iv": b64(os.urandom(12)), "ct": b64(os.urandom(40))}}


def rows():
    from app.db.session import get_sessionmaker
    from app.models.system import VaultItem

    async def go():
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(VaultItem))).scalars().all())

    return asyncio.run(go())


def reset(client) -> None:
    r = client.post("/api/vault/reset", json={"password": ADMIN_PASS, "confirm_text": "DELETE ALL PASSWORDS"},
                    headers=api_headers(client))
    assert r.status_code == 200


@pytest.fixture
def vault(auth_client):
    reset(auth_client)
    created = auth_client.post("/api/vault/meta", json={"meta": meta()}, headers=api_headers(auth_client))
    assert created.status_code == 200
    return auth_client


@pytest.fixture
def synced(monkeypatch) -> list[tuple]:
    from app.routers import vault as vault_router

    events: list[tuple] = []

    async def capture(user_id, entity, action, ident=None, data=None):
        events.append((entity, action, data))

    monkeypatch.setattr(vault_router, "sync", capture)
    return events


def test_batch_import_stores_ciphertext_all_or_nothing(vault, synced):
    h = api_headers(vault)
    blobs = [box(80 + i) for i in range(25)]
    r = vault.post("/api/vault/items/batch", json={"blobs": blobs}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 25 and len(r.json()["ids"]) == 25
    stored = [row.blob for row in rows() if row.kind == "login"]
    assert sorted(stored) == sorted(blobs)
    assert ("vault", "import", {"count": 25}) in synced
    # One plaintext entry (even base64-wrapped) and nothing at all is stored.
    sneaky = json.dumps({"v": 1, "iv": b64(os.urandom(12)),
                         "ct": b64(b'{"title":"GitHub","username":"me","password":"hunter2-qz61"}')})
    r = vault.post("/api/vault/items/batch", json={"blobs": [box(), sneaky, box()]}, headers=api_headers(vault))
    assert r.status_code == 400 and "not ciphertext" in r.json()["detail"]
    plain = json.dumps({"title": "x", "password": "hunter2-qz61"})
    assert vault.post("/api/vault/items/batch", json={"blobs": [plain]}, headers=api_headers(vault)).status_code == 400
    assert len([row for row in rows() if row.kind == "login"]) == 25
    assert all("hunter2" not in row.blob for row in rows())
    assert vault.post("/api/vault/items/batch", json={"blobs": []}, headers=api_headers(vault)).status_code == 422


def test_batch_import_respects_the_limit(vault, monkeypatch):
    from app.routers import vault as vault_router

    monkeypatch.setattr(vault_router, "VAULT_MAX_ITEMS", 5)
    assert vault.post("/api/vault/items/batch", json={"blobs": [box() for _ in range(3)]},
                      headers=api_headers(vault)).status_code == 200
    r = vault.post("/api/vault/items/batch", json={"blobs": [box() for _ in range(3)]}, headers=api_headers(vault))
    assert r.status_code == 409 and "at most 5" in r.json()["detail"]
    assert len([row for row in rows() if row.kind == "login"]) == 3  # nothing of the refused batch


def test_batch_import_needs_a_vault_and_login(auth_client, client):
    reset(auth_client)
    r = auth_client.post("/api/vault/items/batch", json={"blobs": [box()]}, headers=api_headers(auth_client))
    assert r.status_code == 409
    auth_client.post("/auth/logout", headers=api_headers(auth_client))
    r = client.post("/api/vault/items/batch", json={"blobs": [box()]}, headers={"Accept": "application/json"})
    assert r.status_code in (401, 403)


def test_backup_material_is_only_ciphertext(vault):
    """The browser builds the backup file from these two answers: header + entries, all still encrypted."""
    vault.post("/api/vault/items/batch", json={"blobs": [box(), box()]}, headers=api_headers(vault))
    m = vault.get("/api/vault/meta").json()
    items = vault.get("/api/vault/items?limit=500").json()["items"]
    assert m["exists"] and set(m["meta"]) == {"v", "kdf", "iterations", "salt", "check"}
    assert len(items) == 2 and all(set(json.loads(i["blob"])) == {"v", "iv", "ct"} for i in items)


def test_restore_fills_an_empty_vault_only(auth_client, synced):
    reset(auth_client)
    backup_meta = meta()
    blobs = [box(70), box(90), box(110)]
    r = auth_client.post("/api/vault/restore", json={"meta": backup_meta, "blobs": blobs},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json() == {"ok": True, "count": 3}
    now = auth_client.get("/api/vault/meta").json()
    assert now["exists"] and now["meta"]["salt"] == backup_meta["salt"] and now["count"] == 3
    assert sorted(row.blob for row in rows() if row.kind == "login") == sorted(blobs)
    assert ("vault", "create", {"restored": 3}) in synced
    again = auth_client.post("/api/vault/restore", json={"meta": meta(), "blobs": [box()]},
                             headers=api_headers(auth_client))
    assert again.status_code == 409 and "already exists" in again.json()["detail"]
    assert auth_client.get("/api/vault/meta").json()["meta"]["salt"] == backup_meta["salt"]  # unchanged


def test_restore_validates_everything_first(auth_client):
    reset(auth_client)
    bad_meta = {**meta(), "iterations": 10}
    r = auth_client.post("/api/vault/restore", json={"meta": bad_meta, "blobs": [box()]},
                         headers=api_headers(auth_client))
    assert r.status_code == 400
    plain = json.dumps({"title": "GitHub", "password": "hunter2-qz62"})
    r = auth_client.post("/api/vault/restore", json={"meta": meta(), "blobs": [box(), plain]},
                         headers=api_headers(auth_client))
    assert r.status_code == 400
    assert rows() == []  # all or nothing: no header, no entries
    assert auth_client.get("/api/vault/meta").json()["exists"] is False
