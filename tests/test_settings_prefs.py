"""Settings page + preferences: theme / effort / notification prefs stored on the account and synced, wellbeing
sensitivities feeding memory.sensitivities(), integrations without secrets, feature availability."""

from __future__ import annotations

import asyncio

from tests.conftest import ADMIN_PASS, api_headers


def test_settings_page_renders(auth_client):
    r = auth_client.get("/settings", headers={"accept": "text/html"})
    assert r.status_code == 200
    assert "Global reset" in r.text and "js/pages/settings.js" in r.text and "Disclaimer" in r.text
    assert "aria-checked:bg-brand-500" in r.text  # the radio styling macro variable reached the blocks


def test_prefs_update_and_validation(auth_client):
    r = auth_client.patch("/api/settings/prefs", json={"theme": "light", "default_effort": "high",
                                                       "notifications": {"sound": True}},
                          headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    prefs = r.json()["prefs"]
    assert prefs == {"theme": "light", "default_effort": "high", "notifications": {"sound": True, "speak": False}}
    assert auth_client.get("/api/settings/prefs").json()["prefs"]["theme"] == "light"
    bad_theme = auth_client.patch("/api/settings/prefs", json={"theme": "neon"}, headers=api_headers(auth_client))
    assert bad_theme.status_code == 422
    # partial update keeps the rest
    r = auth_client.patch("/api/settings/prefs", json={"notifications": {"speak": True}},
                          headers=api_headers(auth_client))
    assert r.json()["prefs"]["notifications"] == {"sound": True, "speak": True}
    assert r.json()["prefs"]["default_effort"] == "high"
    auth_client.patch("/api/settings/prefs", json={"theme": "dark", "default_effort": "medium",
                                                   "notifications": {"sound": False, "speak": False}},
                      headers=api_headers(auth_client))


def test_wellbeing_sensitivities_feed_memory(auth_client):
    from app.db.session import get_sessionmaker
    from app.services import memory

    r = auth_client.put("/api/settings/wellbeing", json={"sensitivities": ["PTSD", " panic  attacks ", "ptsd"]},
                        headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["sensitivities"] == ["ptsd", "panic attacks"]

    async def sens() -> list[str]:
        async with get_sessionmaker()() as db:
            return await memory.sensitivities(db)

    assert {"ptsd", "panic attacks"} <= set(asyncio.run(sens()))
    bad = auth_client.put("/api/settings/wellbeing", json={"sensitivities": ["<script>"]},
                          headers=api_headers(auth_client))
    assert bad.status_code == 400
    assert auth_client.get("/api/settings/wellbeing").json()["detected"] is None  # health-derived only on reveal
    assert isinstance(auth_client.get("/api/settings/wellbeing?reveal=true").json()["detected"], list)
    auth_client.put("/api/settings/wellbeing", json={"sensitivities": []}, headers=api_headers(auth_client))


def test_settings_never_expose_secrets(auth_client, monkeypatch):
    from pydantic import SecretStr

    from app.core.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "GITHUB_TOKEN", SecretStr("ghp_super_secret_token_value"))
    monkeypatch.setattr(s, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(s, "SMTP_USER", "me@example.com")
    monkeypatch.setattr(s, "SMTP_PASSWORD", SecretStr("smtp-password-value"))
    data = auth_client.get("/api/settings").json()
    text = str(data)
    for secret in ("ghp_super_secret_token_value", "smtp-password-value", ADMIN_PASS, "me@example.com",
                   "test-secret-key-for-the-test-suite"):
        assert secret not in text
    integ = {i["key"]: i for i in data["integrations"]}
    assert integ["github"]["configured"] is True and integ["smtp"]["configured"] is True
    assert "smtp.example.com" in integ["smtp"]["detail"]
    assert {"image", "music", "voice", "stt", "embeddings"} <= set(data["features"])
    assert data["features"]["image"]["available"] is False and data["features"]["image"]["reason"]
    assert data["limits"]["chats_total"] > 0
