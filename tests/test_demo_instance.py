"""scripts/demo_instance.py: the throwaway instance can never use the live database, Redis DB, data folder, port or
model servers, and its secrets are fresh and never equal to the live ones. (Invented settings: no real .env is read.)"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import demo_instance as demo  # noqa: E402

LIVE = {
    "SECRET_KEY": "live-session-secret-0123456789",
    "DATA_ENCRYPTION_KEY": "live-data-key",
    "ADMIN_USERNAME": "admin",
    "ADMIN_PASSWORD": "live-login-password",
    "GATEWAY_API_KEY": "live-gateway-key",
    "PORT": "8777",
    "DATABASE_URL": "postgresql+asyncpg://elvin:dbpass@127.0.0.1:5544/elvin",
    "REDIS_URL": "redis://127.0.0.1:6390/0",
    "POSTGRES_PASSWORD": "dbpass",
    "CACHE_KEY_PREFIX": "elvin-ace",
    "SMTP_HOST": "smtp.example.com",
    "SSL_CERTFILE": "data/tls/cert.pem",
    "GITHUB_TOKEN": "live-github-token",
}


def test_the_demo_gets_its_own_everything():
    env = demo.demo_env("a" * 32, 8790, LIVE)
    demo.assert_not_live(env, LIVE)
    assert env["DATABASE_URL"] == "postgresql+asyncpg://elvin:dbpass@127.0.0.1:5544/elvin_demo"
    assert env["REDIS_URL"] == "redis://127.0.0.1:6390/7" and env["CACHE_KEY_PREFIX"] != LIVE["CACHE_KEY_PREFIX"]
    assert env["PORT"] == "8790" and env["HOST"] == "127.0.0.1" and env["SESSION_COOKIE"]
    for key in ("DATA_DIR", "UPLOAD_DIR", "MINIFY_CACHE_DIR", "SKILLS_DIR", "VOICE_HOME", "ENV_FILE"):
        assert Path(env[key]).is_relative_to(demo.DEMO_DIR), key
    assert not Path(env["ENV_FILE"]).exists()
    assert env["MODELS_MANAGE"] == "false" and env["SELF_HEAL_ENABLED"] == "false"
    for key in ("GATEWAY_CONTROL_URL", "GATEWAY_BASE_URL", "LLM_BASE_URL", "DMR_BASE_URL", "EMBED_BASE_URL"):
        assert env[key].startswith("http://127.0.0.1:9"), key  # a closed port
    assert all(env[key] == "" for key in demo.BLANK) and "POSTGRES_PASSWORD" not in env


def test_secrets_are_fresh_and_never_the_live_ones():
    one, two = demo.demo_env("a" * 32, 8790, LIVE), demo.demo_env("b" * 32, 8790, LIVE)
    for key in ("SECRET_KEY", "DATA_ENCRYPTION_KEY", "ADMIN_PASSWORD"):
        assert one[key] != two[key] and one[key] != LIVE[key] and len(one[key]) >= 40
    assert len(base64.b64decode(one["DATA_ENCRYPTION_KEY"])) == 32
    assert one == demo.demo_env("a" * 32, 8790, LIVE)  # "exec" and the audit compute the same ones again
    for value in (
        "live-session-secret-0123456789",
        "live-data-key",
        "live-login-password",
        "live-gateway-key",
        "live-github-token",
    ):
        assert value not in one.values()
    with pytest.raises(demo.DemoError):
        demo.demo_env("a" * 32, 8790, {**LIVE, "SECRET_KEY": ""})


@pytest.mark.parametrize(
    ("change", "what"),
    [
        ({"DATABASE_URL": "postgresql+asyncpg://u:p@127.0.0.1:5544/elvin_demo"}, "live database"),
        ({"REDIS_URL": "redis://127.0.0.1:6390/7"}, "live Redis DB"),
        ({"CACHE_KEY_PREFIX": demo.PREFIX}, "Redis key prefix"),
        ({"DATA_DIR": str(demo.DEMO_DIR / "data")}, "live data folder"),
        ({"PORT": "8790"}, "live port"),
    ],
)
def test_it_refuses_to_run_on_live_data(change, what):
    live = {**LIVE, **change}
    with pytest.raises(demo.DemoError, match=what):
        demo.assert_not_live(demo.demo_env("a" * 32, 8790, live), live)


def test_only_its_own_process_is_ever_stopped():
    import os

    import psutil

    me = psutil.Process(os.getpid())
    assert demo.process_of({"pid": me.pid, "started": me.create_time()}).pid == me.pid
    assert demo.process_of({"pid": me.pid, "started": me.create_time() - 60}) is None  # the PID was used again
    assert demo.process_of({}) is None and demo.stop({}) is False
