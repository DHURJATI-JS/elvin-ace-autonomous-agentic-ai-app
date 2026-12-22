"""Shared helpers and fixtures for the file-manager tests (tests/test_files_*.py). No tests live here.

* ``clam`` - ClamAV switched on with a fake scanner: content containing ``MALWARE_MARK`` is "infected",
  ``clam.mode = "down"`` makes it unreachable (fail closed);
* ``upload(client, [(name, bytes)], **form)`` - multipart upload through the real API;
* ``run(coro)`` - run a coroutine against the app's database (fresh event loop);
* tiny valid PNG/PDF/DOCX/XLSX/PPTX builders.
"""

from __future__ import annotations

import asyncio
import io
import uuid
import zipfile
from collections.abc import Iterator
from typing import Any

import pytest

from tests.conftest import api_headers

MALWARE_MARK = b"ELVIN-TEST-MALWARE-SIGNATURE"


class FakeClam:
    def __init__(self) -> None:
        self.mode = "ok"
        self.scans = 0

    def _verdict(self, data: bytes) -> Any:
        from app.services.clamav import ClamAVUnavailable, ScanResult

        self.scans += 1
        if self.mode == "down":
            raise ClamAVUnavailable("fake clamd is down")
        if MALWARE_MARK in data:
            return ScanResult(clean=False, signature="Elvin.Test.Malware", raw="stream: Elvin.Test.Malware FOUND")
        return ScanResult(clean=True, raw="stream: OK")

    async def scan_bytes(self, data: bytes) -> Any:
        return self._verdict(data)

    async def scan_stream(self, chunks: Any) -> Any:
        data = b"".join([chunk async for chunk in chunks])
        return self._verdict(data)


@pytest.fixture
def clam(monkeypatch: pytest.MonkeyPatch) -> FakeClam:
    from app.core.config import get_settings
    from app.services import file_ops

    fake = FakeClam()
    monkeypatch.setattr(get_settings(), "CLAMAV_ENABLED", True)
    monkeypatch.setattr(get_settings(), "CLAMAV_FAIL_OPEN", False)
    monkeypatch.setattr(file_ops, "get_clamav", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def _integrity_safety_net() -> Iterator[None]:
    """A test that leaves the workspace inconsistent must not lock every later test out of the app."""
    yield
    from app.core.access import INTEGRITY

    INTEGRITY["blocked"] = False


def uid() -> str:
    return uuid.uuid4().hex[:8]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def upload(client: Any, files: list[tuple[str, bytes]], **form: Any) -> Any:
    data = {k: str(v) for k, v in form.items() if v is not None}
    parts = [("files", (name, content, "application/octet-stream")) for name, content in files]
    return client.post("/api/files/upload", files=parts, data=data, headers=api_headers(client))


def png_bytes(color: tuple[int, int, int] = (124, 92, 255), size: tuple[int, int] = (24, 16)) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


def pdf_bytes(text: str) -> bytes:
    """A minimal one-page PDF with real text (Helvetica)."""
    content = f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode("latin-1")
    stream = b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 144] /Contents 4 0 R "
               b"/Resources << /Font << /F1 5 0 R >> >> >>", stream,
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return out


def docx_bytes(*paragraphs: str) -> bytes:
    from docx import Document

    document = Document()
    for text in paragraphs:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def xlsx_bytes(rows: list[list[Any]]) -> bytes:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "Budget"
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def pptx_bytes(title: str, body: str) -> bytes:
    from pptx import Presentation

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = title
    slide.placeholders[1].text = body
    buffer = io.BytesIO()
    deck.save(buffer)
    return buffer.getvalue()


def zip_bytes(entries: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def pe_bytes() -> bytes:
    """Looks like a Windows program: MZ header whose e_lfanew points at a PE signature."""
    head = bytearray(b"MZ" + b"\x00" * 0x3A + (0x80).to_bytes(4, "little") + b"\x00" * (0x80 - 0x40))
    return bytes(head) + b"PE\x00\x00" + b"\x00" * 64


async def get_row(file_id: int) -> Any:
    from app.db.session import get_sessionmaker
    from app.models.files import WorkspaceFile

    async with get_sessionmaker()() as db:
        return await db.get(WorkspaceFile, file_id)


async def versions_of(file_id: int) -> list[Any]:
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.files import FileVersion

    async with get_sessionmaker()() as db:
        return list((await db.execute(select(FileVersion).where(FileVersion.file_id == file_id)
                                      .order_by(FileVersion.version_no))).scalars())


async def create_text(name: str, text: str, *, folder: str | None = None, project_id: int | None = None,
                      author: str = "user") -> Any:
    from app.db.session import get_sessionmaker
    from app.services import file_ops

    async with get_sessionmaker()() as db:
        return await file_ops.create_file(db, name=name, data=text.encode("utf-8"), done=True, folder=folder,
                                          project_id=project_id, origin="user", author=author)


async def check_integrity() -> dict[str, Any]:
    from app.db.session import get_sessionmaker
    from app.services import workspace

    async with get_sessionmaker()() as db:
        return await workspace.startup_integrity_check(db)


async def resolve_integrity(**kwargs: Any) -> dict[str, Any]:
    from app.db.session import get_sessionmaker
    from app.services import file_ops

    async with get_sessionmaker()() as db:
        return await file_ops.resolve_integrity(db, **kwargs)
