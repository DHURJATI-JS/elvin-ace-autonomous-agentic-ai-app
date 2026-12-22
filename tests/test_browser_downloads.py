"""Download pipeline: size cap, executables refused, ClamAV (mock) fail-closed, saved to workspace downloads/."""

# ruff: noqa: E501 - long fixture HTML and assertion lines
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.models.files import WorkspaceFile
from app.models.system import BrowserDownload
from app.services.browser import downloads
from app.services.clamav import ClamAVUnavailable, ScanResult


class FakeClam:
    def __init__(self, verdict: str = "clean") -> None:
        self.verdict = verdict
        self.scanned: list[bytes] = []

    async def scan_bytes(self, data: bytes) -> ScanResult:
        self.scanned.append(data)
        if self.verdict == "down":
            raise ClamAVUnavailable("clamd not reachable")
        if self.verdict == "infected":
            return ScanResult(clean=False, signature="Eicar-Test-Signature", raw="stream: Eicar FOUND")
        return ScanResult(clean=True, raw="stream: OK")


@pytest.fixture
async def db_ready():
    from app.db.init_db import create_all

    await create_all()


@pytest.fixture
def clam(monkeypatch):
    fake = FakeClam()
    monkeypatch.setattr(get_settings(), "CLAMAV_ENABLED", True)
    monkeypatch.setattr(get_settings(), "CLAMAV_FAIL_OPEN", False)
    monkeypatch.setattr(downloads, "get_clamav", lambda: fake)
    return fake


@pytest.mark.parametrize("name,head,refused", [
    ("setup.exe", b"anything", True),
    ("installer.msi", b"x", True),
    ("script.ps1", b"x", True),
    ("payload.bin", b"x", True),
    ("report.pdf", b"MZ\x90\x00", True),           # PE header behind an innocent name
    ("notes.txt", b"\x7fELF\x02\x01", True),       # ELF
    ("run.txt", b"#!/bin/sh\nrm -rf /", True),      # shebang script
    ("photo.jpg", b"\xff\xd8\xff\xe0", False),
    ("data.csv", b"a,b,c\n1,2,3", False),
    ("archive.zip", b"PK\x03\x04", False),
])
def test_executable_detection(name, head, refused):
    assert (downloads.executable_reason(name, head) is not None) is refused


def test_safe_filenames():
    assert downloads.safe_filename("../../etc/passwd") == "passwd"
    assert downloads.safe_filename("C:\\Windows\\evil<>.txt") == "evil.txt"
    assert downloads.safe_filename("CON.txt").startswith("_")
    assert downloads.safe_filename("", "https://x.org/files/My%20Report.pdf") == "My Report.pdf"
    assert downloads.safe_filename(None, "https://x.org/", "application/pdf").endswith(".pdf")
    long = downloads.safe_filename("a" * 400 + ".pdf")
    assert len(long) <= 150 and long.endswith(".pdf")
    assert downloads.filename_from_headers({"content-disposition": "attachment; filename*=UTF-8''r%C3%A9sum%C3%A9.pdf"}) \
        == "résumé.pdf"
    assert downloads.filename_from_headers({"content-disposition": 'attachment; filename="a b.zip"'}) == "a b.zip"
    assert downloads.filename_from_headers({}) is None


async def test_clean_file_is_scanned_and_saved(db_ready, clam):
    res = await downloads.save_download(b"%PDF-1.7 fake pdf body", "invoice.pdf", "https://shop.example.com/inv.pdf",
                                        by_ai=True)
    assert res["ok"] and res["status"] == "ok" and res["file_id"]
    assert clam.scanned == [b"%PDF-1.7 fake pdf body"]
    assert res["path"].startswith("downloads/invoice")
    path = get_settings().DATA_DIR / "workspace" / res["path"]
    assert path.read_bytes() == b"%PDF-1.7 fake pdf body"
    async with get_sessionmaker()() as db:
        row = await db.get(WorkspaceFile, res["file_id"])
        assert row.origin == "download" and row.scan_status == "clean" and row.category == "pdfs"
        assert row.path.startswith("downloads/") and row.sha256 and row.size == len(b"%PDF-1.7 fake pdf body")
        assert row.meta["by_ai"] is True and row.meta["source_url"].endswith("inv.pdf")
        dl = await db.get(BrowserDownload, res["download_id"])
        assert dl.status == "ok" and dl.file_id == row.id
    again = await downloads.save_download(b"%PDF-1.4 second", "invoice.pdf", "https://shop.example.com/inv.pdf",
                                          by_ai=True)
    assert again["path"] != res["path"] and "(2)" in again["path"]  # never overwrites


async def test_infected_file_is_never_written(db_ready, clam):
    clam.verdict = "infected"
    before = set((get_settings().DATA_DIR / "workspace" / "downloads").glob("*")) if \
        (get_settings().DATA_DIR / "workspace" / "downloads").exists() else set()
    res = await downloads.save_download(b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR", "eicar.txt", "https://x.test/e", by_ai=True)
    assert res["ok"] is False and res["status"] == "infected" and "Eicar" in res["detail"]
    after = set((get_settings().DATA_DIR / "workspace" / "downloads").glob("*"))
    assert after == before


async def test_scanner_down_fails_closed(db_ready, clam):
    clam.verdict = "down"
    res = await downloads.save_download(b"hello", "a.txt", "https://x.test/a", by_ai=False)
    assert res["status"] == "refused" and "fail closed" in res["detail"]


async def test_scanning_disabled(db_ready, monkeypatch):
    monkeypatch.setattr(get_settings(), "CLAMAV_ENABLED", False)
    ai = await downloads.save_download(b"hello", "a.txt", "https://x.test/a", by_ai=True)
    assert ai["status"] == "refused" and "disabled" in ai["detail"]  # autonomous downloads need a scan
    user = await downloads.save_download(b"hello", "b.txt", "https://x.test/b", by_ai=False)
    assert user["ok"] and user["detail"] == "virus scanning is disabled"
    async with get_sessionmaker()() as db:
        row = await db.get(WorkspaceFile, user["file_id"])
        assert row.scan_status == "unscanned"


async def test_executables_and_oversize_refused_before_scanning(db_ready, clam, monkeypatch):
    res = await downloads.save_download(b"MZ\x90" + b"\x00" * 10, "tool.exe", "https://x.test/t.exe", by_ai=True)
    assert res["status"] == "refused" and "executable" in res["detail"]
    monkeypatch.setitem(downloads.LIMITS, "downloads_mb", 0)
    res = await downloads.save_download(b"x" * 10, "small.txt", "https://x.test/s", by_ai=True)
    assert res["status"] == "refused" and "larger than" in res["detail"]
    assert clam.scanned == []
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(BrowserDownload).where(BrowserDownload.status == "refused"))).scalars().all()
        assert len(rows) >= 2


async def test_download_url_uses_safe_http(db_ready, clam, monkeypatch):
    from app.services import safe_http

    async def fake_get(url, **kwargs):
        assert kwargs["max_bytes"] == downloads.max_bytes()
        return safe_http.SafeResponse(200, {"content-type": "text/csv",
                                            "content-disposition": 'attachment; filename="prices.csv"'},
                                      b"a,b\n1,2\n", url)

    monkeypatch.setattr(safe_http, "safe_get", fake_get)
    res = await downloads.download_url("https://data.example.com/export?id=1", by_ai=True)
    assert res["ok"] and res["name"] == "prices.csv" and res["path"].startswith("downloads/prices")


async def test_download_url_refuses_private_targets(db_ready, clam):
    res = await downloads.download_url("http://127.0.0.1:8777/api/files", by_ai=True)
    assert res["ok"] is False and res["status"] == "refused"
    res = await downloads.download_url("http://169.254.169.254/latest/meta-data/", by_ai=True)
    assert res["ok"] is False and res["status"] == "refused"
    assert clam.scanned == []


async def test_browser_temp_download_is_moved_and_deleted(db_ready, clam, tmp_path):
    tmp = tmp_path / "guid-123"
    tmp.write_bytes(b"col1,col2\n")
    res = await downloads.process_browser_download(str(tmp), "table.csv", "https://x.test/t.csv", by_ai=False)
    assert res["ok"] and not tmp.exists()


async def test_content_must_match_its_extension(db_ready, clam):
    """The file manager's type policy applies to downloads too: a ".pdf" that is not a PDF is refused."""
    res = await downloads.save_download(b"not really a pdf", "fake.pdf", "https://x.test/fake.pdf", by_ai=True)
    assert res["ok"] is False and res["status"] == "refused"
