"""Helpers of the external API's tests (test_ext_api*.py): keys with a policy, calls, uploads, a fake virus scanner."""

from __future__ import annotations

import asyncio
import hashlib
import io
from typing import Any

import pytest

from app.services.clamav import ClamAVUnavailable, ScanResult

BASE = "/api/ext/v1"


def _png() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (4, 4), (200, 30, 30)).save(out, "PNG")
    return out.getvalue()


PNG = _png()


_MADE: list[int] = []  # keys of the running test
_OLD: list[int] = []  # keys of earlier tests, removed before the next one is made (at most 20 keys may be active)


async def _remove_old() -> None:
    from sqlalchemy import delete, update

    from app.db.session import get_sessionmaker
    from app.models.api_models import ApiChat
    from app.models.jobs import Job
    from app.models.system import ApiKey
    from app.services import api_policy

    async with get_sessionmaker()() as db:
        if not _MADE:  # the first key of this test: jobs other tests left in the queue must not run in it
            await db.execute(update(Job).where(Job.status == "queued").values(status="cancelled"))
        while _OLD:
            key_id = _OLD.pop()
            await api_policy.forget_key(db, key_id)
            # the key and chat rows stay: SQLite would give their ids to the next ones (PostgreSQL never does)
            await db.execute(delete(ApiChat).where(ApiChat.key_id == key_id))
            await db.execute(update(ApiKey).where(ApiKey.id == key_id).values(revoked=True))
        await db.commit()


def make_key(name: str = "Phone app", **policy: Any) -> tuple[dict[str, str], int, int]:
    """``(request headers, key id, the key's chat id)`` of a new key. Files are allowed unless the policy says so."""
    from app.db.session import get_sessionmaker
    from app.services import api_policy
    from app.services.api_keys import create_key

    values = {"send_types": ["text", "images", "documents", "code", "spreadsheets"],
              "receive_types": ["text", "images", "documents", "code", "spreadsheets"], "max_concurrent": 20, **policy}

    async def go() -> tuple[dict[str, str], int, int]:
        await _remove_old()
        async with get_sessionmaker()() as db:
            row, raw = await create_key(db, name)
            await api_policy.ensure(db, row, values)
            chat_id = (await api_policy.chats_of(db, row.id))[0].chat_id
            await db.commit()
            _MADE.append(row.id)
            return {"Authorization": f"Bearer {raw}"}, row.id, chat_id

    return asyncio.run(go())


def set_policy(key_id: int, **values: Any) -> None:
    from app.db.session import get_sessionmaker
    from app.models.system import ApiKey
    from app.services import api_policy

    async def go() -> None:
        async with get_sessionmaker()() as db:
            await api_policy.update(db, await db.get(ApiKey, key_id), values)
            await db.commit()

    asyncio.run(go())


def rows(model: Any, *where: Any) -> list[Any]:
    from sqlalchemy import select

    from app.db.session import get_sessionmaker

    async def go() -> list[Any]:
        async with get_sessionmaker()() as db:
            return list((await db.execute(select(model).where(*where).order_by(model.id))).scalars())

    return asyncio.run(go())


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def multipart(*files: tuple[str, bytes], sums: list[str] | None = None, **fields: Any) -> dict[str, Any]:
    """``files=`` and ``data=`` of an upload; the right checksums unless ``sums`` gives others."""
    return {"files": [("files", (name, data, "application/octet-stream")) for name, data in files],
            "data": {"sha256": sums if sums is not None else [sha(d) for _, d in files], **fields}}


class FakeClam:
    """ClamAV that finds malware in content with the word MALWARE; ``down`` = not reachable."""

    down = False
    scanned = 0

    async def scan_stream(self, chunks: Any) -> ScanResult:
        data = b"".join([c async for c in chunks])
        return await self.scan_bytes(data)

    async def scan_bytes(self, data: bytes) -> ScanResult:
        if self.down:
            raise ClamAVUnavailable("no scanner")
        self.scanned += 1
        return ScanResult(clean=b"MALWARE" not in data, signature="Test.Signature" if b"MALWARE" in data else None)


@pytest.fixture
def clam(monkeypatch: pytest.MonkeyPatch) -> FakeClam:
    from app.core.config import get_settings
    from app.services import file_ops

    fake = FakeClam()
    monkeypatch.setattr(get_settings(), "CLAMAV_ENABLED", True)
    monkeypatch.setattr(file_ops, "get_clamav", lambda: fake)
    return fake


@pytest.fixture
def fresh_limits() -> Any:
    """No counters, leases, cached chats or keys from other tests."""
    from app.services import api_limits, api_scope

    def clear() -> None:
        api_limits._LOCAL.clear()
        api_limits._LEASES.clear()
        api_scope._KEYS.clear()

    clear()
    yield
    clear()
    _OLD.extend(_MADE)
    _MADE.clear()


def no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every AI model is down."""
    from app.services import llm_router

    async def stream(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise llm_router.LLMUnavailable("all models are down")
        yield ""  # pragma: no cover - makes this an async generator

    async def json_call(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise llm_router.LLMUnavailable("all models are down")

    monkeypatch.setattr(llm_router.LLMRouter, "stream", stream)
    monkeypatch.setattr(llm_router.LLMRouter, "json", json_call)
