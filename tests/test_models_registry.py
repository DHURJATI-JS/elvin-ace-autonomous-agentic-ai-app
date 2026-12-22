"""Registry of the AI models the assistant can command (app/services/model_registry.py, /api/ai-models):
CRUD, the write-only encrypted key, the SSRF guard for cloud endpoints, explicit local endpoints, and the CLI
argv template (no shell: a prompt with quotes, ``;`` or ``&&`` stays one argument)."""

from __future__ import annotations

import asyncio

import pytest

from tests.conftest import api_headers

SECRET = "sk-test-SECRET-key-0123456789"  # a fake key for the tests


@pytest.fixture(autouse=True)
def clean_registry(client, monkeypatch):
    """Empty registry, and DNS answers without the network: evil.example points into the LAN."""
    from sqlalchemy import delete

    from app.db.session import get_sessionmaker
    from app.models.delegation_models import DelegateModel
    from app.services import safe_http

    async def wipe():
        from app.skills.models_tools import refresh_gate

        async with get_sessionmaker()() as db:
            await db.execute(delete(DelegateModel))
            await db.commit()
        refresh_gate([])  # no registered names leak into other tests' intent detection

    async def fake_resolve(host, port, *, allow_private=False):
        if host.startswith("evil"):
            raise safe_http.UnsafeURL(f"{host} resolves to a non-public address")
        return ["93.184.216.34"]

    monkeypatch.setattr(safe_http, "resolve_public", fake_resolve)
    asyncio.run(wipe())
    yield
    asyncio.run(wipe())


def _post(client, body):
    return client.post("/api/ai-models", json=body, headers=api_headers(client))


CLOUD = {"name": "GPT", "aliases": ["chatgpt"], "kind": "api", "provider": "openai",
         "base_url": "https://api.example.com/v1", "model": "gpt-4o-mini", "description": "general questions"}


# ============================================================================ CRUD + the key
def test_anonymous_requests_are_refused(client):
    assert client.get("/api/ai-models", headers={"accept": "application/json"}).status_code in (401, 403)


def test_crud_never_returns_the_key_and_stores_it_encrypted(auth_client):
    r = _post(auth_client, {**CLOUD, "api_key": SECRET})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert SECRET not in r.text and item["has_key"] is True and "api_key" not in item
    assert item["scope"] == "cloud" and item["needs_approval"] is True and item["aliases"] == ["chatgpt"]

    listed = auth_client.get("/api/ai-models")
    assert listed.status_code == 200 and SECRET not in listed.text
    assert [i["name"] for i in listed.json()["items"]] == ["GPT"] and listed.json()["total"] == 1

    from sqlalchemy import text

    from app.db.session import get_sessionmaker
    from app.models.delegation_models import DelegateModel

    async def raw_and_orm():
        async with get_sessionmaker()() as db:
            raw = (await db.execute(text("SELECT api_key FROM delegate_models"))).scalar_one()
            row = await db.get(DelegateModel, item["id"])
            return raw, row.api_key

    raw, decrypted = asyncio.run(raw_and_orm())
    assert raw and SECRET not in raw and decrypted == SECRET  # encrypted at rest, readable by the server only

    # an update without a key keeps it; clear_key removes it
    r = auth_client.patch(f"/api/ai-models/{item['id']}", json={"description": "second opinions"},
                          headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["item"]["has_key"] is True
    assert r.json()["item"]["description"] == "second opinions" and SECRET not in r.text
    r = auth_client.patch(f"/api/ai-models/{item['id']}", json={"clear_key": True}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["item"]["has_key"] is False

    assert auth_client.delete(f"/api/ai-models/{item['id']}", headers=api_headers(auth_client)).status_code == 200
    assert auth_client.get("/api/ai-models").json()["items"] == []
    assert auth_client.delete(f"/api/ai-models/{item['id']}", headers=api_headers(auth_client)).status_code == 404


def test_names_and_aliases_are_unique_and_validated(auth_client):
    assert _post(auth_client, CLOUD).status_code == 200
    clash = _post(auth_client, {**CLOUD, "name": "Other", "aliases": ["ChatGPT"]})
    assert clash.status_code == 409 and "chatgpt" in clash.json()["detail"].lower()
    assert _post(auth_client, {**CLOUD, "name": "bad;name"}).status_code == 400
    assert _post(auth_client, {**CLOUD, "name": "x", "kind": "api", "model": ""}).status_code == 400
    assert _post(auth_client, {**CLOUD, "name": "y", "aliases": [], "api_key": "has space"}).status_code == 400


def test_the_page_and_presets(auth_client):
    page = auth_client.get("/settings/models", headers={"accept": "text/html"})
    assert page.status_code == 200 and "AI models the assistant can command" in page.text
    assert 'id="model-form"' in page.text and "Disclaimer" in page.text
    presets = auth_client.get("/api/ai-models/presets").json()["items"]
    assert {p["id"] for p in presets} >= {"claude-code", "codex", "gemini", "ollama", "openai-compatible"}
    assert auth_client.get("/api/ai-models").json()["items"] == []  # nothing is seeded
    settings = auth_client.get("/settings", headers={"accept": "text/html"})
    assert 'href="/settings/models"' in settings.text


# ============================================================================ SSRF + local endpoints
@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/v1",  # cloud metadata (link-local)
    "http://metadata.google.internal/v1",  # internal name
    "https://evil.example/v1",  # resolves into the LAN
    "http://0x7f.1/v1",  # numeric trick
    "http://user:pass@api.example.com/v1",  # credentials in the URL
    "ftp://api.example.com/v1",
    "http://127.0.0.1:5432/v1",  # the database's port
    "http://127.0.0.1:8777/v1",  # this app
    "http://100.64.1.2/v1",  # CGNAT
])
def test_bad_endpoints_are_refused(auth_client, url):
    r = _post(auth_client, {**CLOUD, "base_url": url})
    assert r.status_code == 400, (url, r.text)


@pytest.mark.parametrize("url", ["http://127.0.0.1:11434/v1", "http://localhost:1234/v1", "http://192.168.1.20:11434/v1"])
def test_local_endpoints_are_allowed_when_added_explicitly(auth_client, url):
    r = _post(auth_client, {"name": "Local llama", "aliases": ["llama"], "kind": "api", "base_url": url,
                            "model": "llama3.2"})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["scope"] == "local" and item["needs_approval"] is False


def test_endpoint_scope_classifies_hosts():
    from app.services.model_registry import RegistryError, endpoint_scope

    assert endpoint_scope("http://127.0.0.1:11434/v1") == ("local", "127.0.0.1")
    assert endpoint_scope("http://[::1]:11434/v1")[0] == "local"
    assert endpoint_scope("https://api.openai.com/v1") == ("cloud", "api.openai.com")
    assert endpoint_scope("http://10.0.0.7:8080/v1")[0] == "local"
    with pytest.raises(RegistryError):
        endpoint_scope("http://169.254.169.254/")
    with pytest.raises(RegistryError):
        endpoint_scope("http://127.0.0.1:6379/")  # Redis


# ============================================================================ CLI templates
INJECTION = 'say "hi"; rm -rf / && echo pwned | tee $(whoami) `id` %PATH%'


def test_cli_prompt_stays_one_argument():
    from app.services.model_registry import build_argv, check_command

    tokens = check_command("codex exec {prompt}", "arg")
    argv, stdin = build_argv(tokens, INJECTION)
    assert argv == ["codex", "exec", INJECTION] and stdin is None  # one element, never parsed by a shell
    argv, _ = build_argv(check_command("gemini --prompt={prompt}", "arg"), INJECTION)
    assert argv == ["gemini", "--prompt=" + INJECTION]
    argv, _ = build_argv(tokens, "--dangerously-skip-permissions")
    assert argv[2] == " --dangerously-skip-permissions"  # cannot become an option of the CLI
    argv, stdin = build_argv(check_command("claude -p", "stdin"), INJECTION, "stdin")
    assert argv == ["claude", "-p"] and stdin == INJECTION
    argv, _ = build_argv(tokens, "has {prompt} inside")
    assert argv[2] == "has {prompt} inside"  # substituted once, never re-scanned


def test_windows_paths_and_quotes_survive_the_template():
    from app.services.model_registry import check_command

    tokens = check_command(r'"C:\Program Files\Codex\codex.exe" exec {prompt}', "arg")
    assert tokens == [r"C:\Program Files\Codex\codex.exe", "exec", "{prompt}"]
    assert check_command(["ollama", "run", "llama3.2", "{prompt}"], "arg")[-1] == "{prompt}"


@pytest.mark.parametrize("template,via", [
    ("bash -c {prompt}", "arg"),  # a shell
    ("cmd /c {prompt}", "arg"),
    ("powershell -Command {prompt}", "arg"),
    ("python -c {prompt}", "arg"),  # an interpreter
    ("codex exec {prompt} | tee out.txt", "arg"),  # shell syntax
    ("codex exec {prompt}; calc", "arg"),
    ("codex exec {prompt} && calc", "arg"),
    ("aichat -e {prompt}", "arg"),  # the prompt would run as a command
    ("codex.cmd exec {prompt}", "arg"),  # scripts are re-parsed by cmd.exe
    ("run.bat {prompt}", "arg"),
    ("{prompt}", "arg"),  # the prompt as the program
    ("codex exec {prompt} {prompt}", "arg"),
    ("codex exec {other}", "arg"),
    ("codex exec", "arg"),  # no place for the prompt
    ("claude -p {prompt}", "stdin"),  # stdin mode takes no placeholder
    ('codex exec "{prompt}', "arg"),  # unbalanced quote
    ("", "arg"),
])
def test_unsafe_templates_are_refused(template, via):
    from app.services.model_registry import RegistryError, check_command

    with pytest.raises(RegistryError):
        check_command(template, via)


def test_cli_entries_need_a_folder_and_store_tokens(auth_client):
    body = {"name": "Codex", "aliases": ["codex"], "kind": "cli", "command": "codex exec {prompt}",
            "folder": r"C:\work", "device": "Gaming PC"}
    assert _post(auth_client, {**body, "folder": ""}).status_code == 400
    assert _post(auth_client, {**body, "folder": r"C:\work\..\Windows"}).status_code == 400
    assert _post(auth_client, {**body, "command": "bash -c {prompt}"}).status_code == 400
    r = _post(auth_client, body)
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["command"] == "codex exec {prompt}" and item["scope"] == "device" and item["needs_approval"]
    assert _post(auth_client, {**body, "name": "Codex 2", "aliases": [], "api_key": "sk-x"}).status_code == 400


def test_registry_limit_comes_from_env(auth_client, monkeypatch):
    from app.core.limits import get_limits

    monkeypatch.setenv("LIMIT_AI_MODELS_TOTAL", "1")
    get_limits().reload()  # the Limits singleton reads .env / the environment (as at startup)
    try:
        assert _post(auth_client, CLOUD).status_code == 200
        r = _post(auth_client, {**CLOUD, "name": "Second", "aliases": []})
        assert r.status_code == 409 and "LIMIT_AI_MODELS_TOTAL" in r.json()["detail"]
    finally:
        monkeypatch.delenv("LIMIT_AI_MODELS_TOTAL")
        get_limits().reload()


def test_check_reaches_the_model_without_sending_a_prompt(auth_client, monkeypatch):
    import json

    from app.services import model_registry as reg
    from app.services import safe_http

    seen: list[tuple] = []

    async def fake_get(url, *, headers):
        seen.append(("GET", url, headers, False))
        return safe_http.SafeResponse(200, {}, json.dumps({"data": [{"id": "llama3.2"}]}).encode(), url)

    async def fake_request(method, url, *, headers=None, follow_redirects=True, **kw):
        seen.append((method, url, headers, follow_redirects))
        return safe_http.SafeResponse(401, {}, json.dumps({"error": {"message": f"bad key {SECRET}"}}).encode(), url)

    monkeypatch.setattr(reg, "_local_get", fake_get)
    monkeypatch.setattr(safe_http, "safe_request", fake_request)
    local = _post(auth_client, {"name": "Local llama", "kind": "api", "base_url": "http://127.0.0.1:11434/v1",
                                "model": "llama3.2"}).json()["item"]
    r = auth_client.post(f"/api/ai-models/{local['id']}/check", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["models"] == ["llama3.2"]
    assert seen[-1][:2] == ("GET", "http://127.0.0.1:11434/v1/models")

    cloud = _post(auth_client, {**CLOUD, "api_key": SECRET}).json()["item"]
    r = auth_client.post(f"/api/ai-models/{cloud['id']}/check", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["ok"] is False and "HTTP 401" in r.json()["detail"]
    assert SECRET not in r.text
    method, url, headers, follow = seen[-1]
    assert (method, url, follow) == ("GET", "https://api.example.com/v1/models", False)
    assert headers["authorization"] == f"Bearer {SECRET}"  # the key only goes to its own endpoint

    cli = _post(auth_client, {"name": "Codex", "kind": "cli", "command": "codex exec {prompt}", "folder": r"C:\w",
                              "device": "Nowhere PC"}).json()["item"]
    r = auth_client.post(f"/api/ai-models/{cli['id']}/check", json={}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["ok"] is False
    assert auth_client.post("/api/ai-models/99999/check", json={}, headers=api_headers(auth_client)).status_code == 404
