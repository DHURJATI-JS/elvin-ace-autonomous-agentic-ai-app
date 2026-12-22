"""Password vault (zero-knowledge): the server only accepts and stores ciphertext ({v, iv, ct}); plaintext - even
base64-wrapped - is refused; master-password change is all-or-nothing; reset needs the account password + phrase;
no AI tool can reach it."""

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


def cipher_box(n: int = 64) -> dict:
    return {"v": 1, "iv": b64(os.urandom(12)), "ct": b64(os.urandom(n))}


def meta() -> dict:
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iterations": 600000, "salt": b64(os.urandom(16)), "check": cipher_box(40)}


def _rows():
    from app.db.session import get_sessionmaker
    from app.models.system import VaultItem

    async def run():
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(VaultItem))).scalars().all())

    return asyncio.run(run())


@pytest.fixture
def fresh_vault(auth_client):
    r = auth_client.post("/api/vault/reset", json={"password": ADMIN_PASS, "confirm_text": "DELETE ALL PASSWORDS"},
                         headers=api_headers(auth_client))
    assert r.status_code == 200
    m = meta()
    assert auth_client.post("/api/vault/meta", json={"meta": m}, headers=api_headers(auth_client)).status_code == 200
    return m


def test_vault_page_renders(auth_client):
    r = auth_client.get("/vault", headers={"accept": "text/html"})
    assert r.status_code == 200 and "js/pages/vault.js" in r.text
    assert "there is no recovery" in r.text and "600,000" in r.text


def test_only_ciphertext_is_stored(auth_client, fresh_vault):
    h = api_headers(auth_client)
    plain = json.dumps({"title": "GitHub", "username": "me", "password": "hunter2-plaintext"})
    assert auth_client.post("/api/vault/items", json={"blob": plain}, headers=h).status_code == 400
    sneaky = json.dumps({"v": 1, "iv": b64(os.urandom(12)),
                         "ct": b64(b'{"title":"GitHub","password":"hunter2-plaintext","notes":"x"}')})
    r = auth_client.post("/api/vault/items", json={"blob": sneaky}, headers=api_headers(auth_client))
    assert r.status_code == 400 and "not ciphertext" in r.json()["detail"]
    extra = json.dumps({**cipher_box(), "password": "hunter2-plaintext"})
    assert auth_client.post("/api/vault/items", json={"blob": extra},
                            headers=api_headers(auth_client)).status_code == 400
    bad_iv = json.dumps({"v": 1, "iv": b64(os.urandom(8)), "ct": b64(os.urandom(40))})
    assert auth_client.post("/api/vault/items", json={"blob": bad_iv},
                            headers=api_headers(auth_client)).status_code == 400

    good = json.dumps(cipher_box(80), separators=(",", ":"))
    r = auth_client.post("/api/vault/items", json={"blob": good}, headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    item_id = r.json()["id"]
    listed = auth_client.get("/api/vault/items").json()["items"]
    assert [i["blob"] for i in listed if i["id"] == item_id] == [good]
    rows = _rows()
    assert all("hunter2" not in row.blob for row in rows)
    assert {row.kind for row in rows} == {"meta", "login"}
    for row in rows:
        obj = json.loads(row.blob)
        assert set(obj) <= {"v", "kdf", "iterations", "salt", "check", "iv", "ct"}

    upd = json.dumps(cipher_box(90), separators=(",", ":"))
    assert auth_client.put(f"/api/vault/items/{item_id}", json={"blob": upd},
                           headers=api_headers(auth_client)).json()["blob"] == upd
    assert auth_client.delete(f"/api/vault/items/{item_id}", headers=api_headers(auth_client)).status_code == 200
    assert auth_client.delete(f"/api/vault/items/{item_id}", headers=api_headers(auth_client)).status_code == 404


def test_meta_rules(auth_client, fresh_vault):
    info = auth_client.get("/api/vault/meta").json()
    assert info["exists"] is True and info["meta"]["salt"] == fresh_vault["salt"]
    assert auth_client.post("/api/vault/meta", json={"meta": meta()},
                            headers=api_headers(auth_client)).status_code == 409
    weak = {**meta(), "iterations": 1000}
    auth_client.post("/api/vault/reset", json={"password": ADMIN_PASS, "confirm_text": "DELETE ALL PASSWORDS"},
                     headers=api_headers(auth_client))
    assert auth_client.post("/api/vault/meta", json={"meta": weak}, headers=api_headers(auth_client)).status_code == 400
    assert auth_client.post("/api/vault/items", json={"blob": json.dumps(cipher_box())},
                            headers=api_headers(auth_client)).status_code == 409  # no vault yet


def test_rekey_is_all_or_nothing(auth_client, fresh_vault):
    ids = [auth_client.post("/api/vault/items", json={"blob": json.dumps(cipher_box())},
                            headers=api_headers(auth_client)).json()["id"] for _ in range(3)]
    new_meta = meta()
    partial = [{"id": i, "blob": json.dumps(cipher_box())} for i in ids[:2]]
    r = auth_client.post("/api/vault/rekey", json={"meta": new_meta, "items": partial},
                         headers=api_headers(auth_client))
    assert r.status_code == 409
    assert auth_client.get("/api/vault/meta").json()["meta"]["salt"] == fresh_vault["salt"]  # unchanged
    blobs = {i: json.dumps(cipher_box(), separators=(",", ":")) for i in ids}
    bad = [{"id": i, "blob": blobs[i]} for i in ids[:2]] + [{"id": ids[2], "blob": "not encrypted at all"}]
    assert auth_client.post("/api/vault/rekey", json={"meta": new_meta, "items": bad},
                            headers=api_headers(auth_client)).status_code == 400
    assert auth_client.get("/api/vault/meta").json()["meta"]["salt"] == fresh_vault["salt"]
    full = [{"id": i, "blob": blobs[i]} for i in ids]
    r = auth_client.post("/api/vault/rekey", json={"meta": new_meta, "items": full}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["items"] == 3
    assert auth_client.get("/api/vault/meta").json()["meta"]["salt"] == new_meta["salt"]
    stored = {i["id"]: i["blob"] for i in auth_client.get("/api/vault/items").json()["items"]}
    assert stored == blobs


def test_vault_reset_needs_phrase_and_account_password(auth_client, fresh_vault):
    auth_client.post("/api/vault/items", json={"blob": json.dumps(cipher_box())}, headers=api_headers(auth_client))
    assert auth_client.post("/api/vault/reset", json={"password": ADMIN_PASS, "confirm_text": "delete"},
                            headers=api_headers(auth_client)).status_code == 400
    assert auth_client.post("/api/vault/reset", json={"password": "wrong", "confirm_text": "DELETE ALL PASSWORDS"},
                            headers=api_headers(auth_client)).status_code == 403
    assert len(_rows()) >= 2
    assert auth_client.post("/api/vault/reset", json={"password": ADMIN_PASS, "confirm_text": "DELETE ALL PASSWORDS"},
                            headers=api_headers(auth_client)).status_code == 200
    assert _rows() == [] and auth_client.get("/api/vault/meta").json()["exists"] is False


def test_vault_item_limit_and_no_ai_access(auth_client, fresh_vault, monkeypatch):
    from app.routers import vault
    from app.skills import tools

    monkeypatch.setattr(vault, "VAULT_MAX_ITEMS", 0)
    r = auth_client.post("/api/vault/items", json={"blob": json.dumps(cipher_box())}, headers=api_headers(auth_client))
    assert r.status_code == 409
    assert not [name for name in tools.TOOLS if "vault" in name or "password" in name]
