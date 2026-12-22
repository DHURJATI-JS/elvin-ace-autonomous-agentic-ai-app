"""Settings -> API keys: created once (raw key shown only in the create response), stored as an HMAC-SHA256 hash,
listed without the secret, revoked keys stop working, the active-key limit is enforced."""

from __future__ import annotations

import asyncio
import hashlib

from tests.conftest import api_headers


def _row(key_id: int):
    from app.db.session import get_sessionmaker
    from app.models.system import ApiKey

    async def run():
        async with get_sessionmaker()() as db:
            return await db.get(ApiKey, key_id)

    return asyncio.run(run())


def test_create_key_shown_once_and_hashed(auth_client):
    from app.services.api_keys import hash_key

    r = auth_client.post("/api/settings/api-keys", json={"name": "VS Code"}, headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    body = r.json()
    raw = body["key"]
    assert raw.startswith("elv_") and len(raw) >= 40
    assert body["base_url"].endswith("/v1") and "only as a hash" in body["notice"]
    row = _row(body["item"]["id"])
    assert row.key_hash == hash_key(raw) and len(row.key_hash) == 64
    assert row.key_hash != hashlib.sha256(raw.encode()).hexdigest()  # keyed HMAC, not a bare hash
    assert raw not in row.key_hash and row.prefix == raw[:12]
    listing = auth_client.get("/api/settings/api-keys").text
    assert raw not in listing and body["item"]["prefix"] in listing
    # the key works for the OpenAI-compatible API (no cookie needed)
    assert auth_client.get("/v1/models", headers={"Authorization": f"Bearer {raw}"}).status_code == 200


def test_revoke_key_and_delete(auth_client):
    r = auth_client.post("/api/settings/api-keys", json={"name": "phone"}, headers=api_headers(auth_client)).json()
    raw, key_id = r["key"], r["item"]["id"]
    assert auth_client.delete(f"/api/settings/api-keys/{key_id}", headers=api_headers(auth_client)).status_code == 409
    assert auth_client.post(f"/api/settings/api-keys/{key_id}/revoke", json={},
                            headers=api_headers(auth_client)).json()["item"]["revoked"] is True
    denied = auth_client.get("/v1/models", headers={"Authorization": f"Bearer {raw}"})
    assert denied.status_code == 401 and denied.json()["error"]["code"] == "invalid_api_key"
    assert auth_client.delete(f"/api/settings/api-keys/{key_id}", headers=api_headers(auth_client)).status_code == 200
    assert auth_client.post("/api/settings/api-keys/999999/revoke", json={},
                            headers=api_headers(auth_client)).status_code == 404


def test_active_key_limit(auth_client, monkeypatch):
    from app.services import api_keys

    monkeypatch.setattr(api_keys, "MAX_ACTIVE_KEYS", 0)
    r = auth_client.post("/api/settings/api-keys", json={"name": "too many"}, headers=api_headers(auth_client))
    assert r.status_code == 409 and "at most" in r.json()["detail"]


def test_api_key_endpoints_need_login(client):
    assert client.get("/api/settings/api-keys").status_code == 401
    assert client.get("/api/settings").status_code == 401


def test_api_key_create_needs_csrf(auth_client):
    no_csrf = auth_client.post("/api/settings/api-keys", json={"name": "x"}, headers={"Accept": "application/json"})
    assert no_csrf.status_code == 403
