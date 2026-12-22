"""``scripts/init_env.py``: the .env writer of the installer (install.bat -> scripts/elvin.ps1 install).

It replaced the boilerplate's ``manage.py init-env``, so the .env tests live here now. The script
writes a hard-coded ``<project>/.env``: every test loads it as a module and points ``ENV`` and the
default gateway-keys file into a temp folder first, and a guard checks that the real .env was not
touched (by its modification time only: it is never opened).
"""

from __future__ import annotations

import base64
import importlib.util
import json
import re
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values
from sqlalchemy import make_url

from app.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]
REAL_ENV = ROOT / ".env"
URLSAFE = re.compile(r"^[A-Za-z0-9_-]+$")


def _real_env_stamp() -> int | bool:
    return REAL_ENV.exists() and REAL_ENV.stat().st_mtime_ns


@pytest.fixture(autouse=True)
def real_env_untouched() -> Iterator[None]:
    before = _real_env_stamp()
    yield
    assert _real_env_stamp() == before, "a test wrote the real .env"


@pytest.fixture
def init_env(tmp_path, monkeypatch) -> SimpleNamespace:
    spec = importlib.util.spec_from_file_location(f"elvin_init_env_{uuid.uuid4().hex[:8]}",
                                                  ROOT / "scripts" / "init_env.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # defines functions only (main() runs under __main__)
    env = tmp_path / ".env"
    monkeypatch.setattr(module, "ENV", env)
    monkeypatch.setattr(module, "DEFAULT_KEYS", tmp_path / "no-gateway-keys.json")

    def run(*argv: str) -> dict[str, str | None]:
        assert module.ENV == env != REAL_ENV  # never the real project's .env
        monkeypatch.setattr(sys, "argv", ["init_env.py", *argv])
        assert module.main() == 0
        return dotenv_values(env)

    return SimpleNamespace(module=module, env=env, run=run, tmp=tmp_path)


def test_writes_a_complete_env_with_fresh_secrets(init_env, capsys):
    values = init_env.run()
    out = capsys.readouterr().out

    raw = init_env.env.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")  # UTF-8 without BOM: the first key must stay readable
    raw.decode("utf-8")
    assert len(values["SECRET_KEY"]) >= 48 and URLSAFE.match(values["SECRET_KEY"])
    assert len(base64.b64decode(values["DATA_ENCRYPTION_KEY"])) == 32  # AES-256-GCM key
    assert values["ADMIN_USERNAME"] == "admin"
    password = values["ADMIN_PASSWORD"]
    assert len(password) >= 20 and re.search(r"\d", password) and re.search(r"[a-z]", password) \
        and re.search(r"[A-Z]", password)
    assert f"password: {password}" in out  # shown once, to the person installing
    db_password = values["POSTGRES_PASSWORD"]
    assert re.fullmatch(r"[A-Za-z0-9]{24}", db_password)  # nothing that needs escaping in a URL
    assert values["DATABASE_URL"] == f"postgresql+asyncpg://elvin:{db_password}@127.0.0.1:5544/elvin"
    assert make_url(values["DATABASE_URL"]).password == db_password
    assert values["REDIS_URL"] == "redis://127.0.0.1:6390/0"
    assert (values["POSTGRES_PORT"], values["REDIS_PORT"], values["CLAMAV_PORT"]) == ("5544", "6390", "3320")
    assert (values["EMBEDDINGS_BACKEND"], values["EMBEDDING_DIM"]) == ("openai", "768")
    assert {"localhost", "127.0.0.1"} <= set(values["ALLOWED_HOSTS"].split(","))
    assert "gateway-keys.json not found" in out


def test_two_installs_get_different_secrets(init_env, tmp_path, monkeypatch):
    first = init_env.run()
    other = tmp_path / "other.env"
    monkeypatch.setattr(init_env.module, "ENV", other)
    monkeypatch.setattr(sys, "argv", ["init_env.py"])
    assert init_env.module.main() == 0
    second = dotenv_values(other)
    for key in ("SECRET_KEY", "DATA_ENCRYPTION_KEY", "ADMIN_PASSWORD", "POSTGRES_PASSWORD"):
        assert first[key] != second[key], key


def test_running_it_again_keeps_every_value(init_env, capsys):
    first = init_env.run()
    capsys.readouterr()
    assert init_env.run() == first  # no secret, password or port is ever regenerated
    assert "ADMIN LOGIN" not in capsys.readouterr().out  # the password is shown only when it is generated


def test_existing_settings_and_the_database_identity_win(init_env, capsys):
    """User, name and password belong to the existing database volume: a re-run must keep all three."""
    init_env.env.write_text("APP_NAME=My Ace\nPOSTGRES_USER=shop\nPOSTGRES_DB=shopdb\nPOSTGRES_PASSWORD=oldsecret\n"
                            "POSTGRES_PORT=5545\nADMIN_PASSWORD=Already-Set-123\nCUSTOM_SETTING=kept\n",
                            encoding="utf-8")
    values = init_env.run()
    assert (values["APP_NAME"], values["CUSTOM_SETTING"], values["ADMIN_PASSWORD"]) == \
        ("My Ace", "kept", "Already-Set-123")
    assert values["DATABASE_URL"] == "postgresql+asyncpg://shop:oldsecret@127.0.0.1:5545/shopdb"
    assert values["SECRET_KEY"] and values["DATA_ENCRYPTION_KEY"]  # missing secrets are added
    assert "ADMIN LOGIN" not in capsys.readouterr().out


def test_output_is_a_valid_production_configuration(init_env):
    values = {k: v for k, v in init_env.run().items() if v}
    settings = Settings(**{**values, "APP_ENV": "production"})
    assert settings.secret_key == values["SECRET_KEY"]
    assert "*" not in settings.ALLOWED_HOSTS
    assert settings.ADMIN_PASSWORD.get_secret_value() == values["ADMIN_PASSWORD"]
    assert values["DATABASE_URL"] == settings.DATABASE_URL


def test_gateway_keys_are_copied_without_being_printed(init_env, capsys):
    keys = init_env.tmp / "gateway-keys.json"
    keys.write_text(json.dumps({"lan_key": "lan-123-secret", "control_key": "ctl-456-secret"}), encoding="utf-8")
    values = init_env.run("--gateway-keys", str(keys), "--username", "owner")
    out = capsys.readouterr().out
    assert (values["GATEWAY_API_KEY"], values["GATEWAY_CONTROL_KEY"]) == ("lan-123-secret", "ctl-456-secret")
    assert "lan-123-secret" not in out and "ctl-456-secret" not in out
    assert "(not shown)" in out
    assert values["ADMIN_USERNAME"] == "owner"


def test_strong_password_mixes_character_classes(init_env):
    for _ in range(20):
        password = init_env.module.strong_password()
        assert len(password) == 20
        assert re.search(r"\d", password) and re.search(r"[a-z]", password) and re.search(r"[A-Z]", password)
        assert set(password) <= set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.@")
