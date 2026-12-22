"""Workspace boundary and content policy: traversal, reserved names, links escaping the workspace, safe names,
valid locations, magic bytes, executables, zip bombs and macros."""

from __future__ import annotations

import io
import os
import shutil
import tempfile
from pathlib import Path

import pytest

from app.services import file_ops
from app.services import workspace as ws
from tests.test_files_support import (
    _integrity_safety_net,  # noqa: F401 - autouse pytest fixture
    pdf_bytes,
    pe_bytes,
    png_bytes,
    zip_bytes,
)


@pytest.mark.parametrize("bad", [
    "../etc/passwd", "..\\windows\\system32", "/abs/path.txt", "C:/Windows/x.txt", "\\\\server\\share\\x.txt",
    "//server/share", "images/../../secret", "con.txt", "images/NUL", "documents/COM1.docx", "a/lpt9",
    "a/file.txt:hidden", "a/b. ", "a/b.", "~/x", "images/~$lock.docx", "a\x00b", "images/<x>.png",
    "images/a|b.png", "images/a?b", "images/a*b", 'images/a"b', "images/tab\there", "", "   ", ".",
])
def test_clean_rel_rejects_escapes_and_reserved_names(bad: str) -> None:
    with pytest.raises(ws.PathRejected):
        ws.clean_rel(bad)


def test_clean_rel_normalises_good_paths() -> None:
    assert ws.clean_rel("images\\holiday/./beach.png") == "images/holiday/beach.png"
    assert ws.clean_rel("projects/kyoto/notes.md") == "projects/kyoto/notes.md"
    assert ws.resolve("images/a.png") == (ws.root() / "images" / "a.png").resolve()


def _make_dir_link(link: Path, target: Path) -> bool:
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        try:
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            return True
        except (ImportError, OSError):
            return False
    return False


def test_symlink_or_junction_escape_is_refused() -> None:
    ws.ensure_layout()
    outside = Path(tempfile.mkdtemp(prefix="elvin-outside-"))
    (outside / "secret.txt").write_text("top secret", encoding="utf-8")
    link = ws.root() / "images" / f"escape-{os.getpid()}"
    if not _make_dir_link(link, outside):
        shutil.rmtree(outside, ignore_errors=True)
        pytest.skip("cannot create symlinks or junctions on this machine")
    try:
        with pytest.raises(ws.PathRejected):
            ws.resolve(f"images/{link.name}/secret.txt")
        # the integrity walk never follows links (reported, not indexed)
        files, links = ws._walk_disk(set())
        assert f"images/{link.name}" in links
        assert not any(p.startswith(f"images/{link.name}/") for p in files)
    finally:
        if link.is_symlink():
            link.unlink()
        else:
            os.rmdir(link)  # junction: removing it never touches the target
        shutil.rmtree(outside, ignore_errors=True)


@pytest.mark.parametrize(("raw", "expected"), [
    ("report.pdf", "report.pdf"), ("con.txt", "_con.txt"), ("a\u202egnp.exe", "agnp.exe"),
    ("~$temp.docx", "$temp.docx"),
    ("bad<name>.txt", "bad_name_.txt"), ("trailing. . ", "trailing"), ("", "file"), ("..", "file"),
    (".elvin-tmp-x", "_.elvin-tmp-x"),
])
def test_safe_name(raw: str, expected: str) -> None:
    assert ws.safe_name(raw) == expected
    ws.clean_rel(f"text/{ws.safe_name(raw)}")  # always a valid component


def test_safe_name_keeps_extension_when_truncating() -> None:
    name = ws.safe_name("x" * 400 + ".xlsx")
    assert name.endswith(".xlsx") and len(name) <= 150


def test_split_upload_path_drops_traversal() -> None:
    assert ws.split_upload_path("../../etc/passwd") == ["etc", "passwd"]
    assert ws.split_upload_path("repo\\src\\..\\main.py") == ["repo", "src", "main.py"]
    assert ws.split_upload_path("C:/x/y.txt")[0] == "C_"
    assert ws.split_upload_path("") == []


def test_category_and_location_rules() -> None:
    assert ws.category_for("photo.JPG") == "images"
    assert ws.category_for("Dockerfile") == "code"
    assert ws.category_for("README") == "text"
    assert ws.category_for("notes.md") == "documents"
    assert ws.category_for("unknown.xyz") == "other"
    assert ws.location_ok("images", "images/holiday/a.png")
    assert not ws.location_ok("images", "documents/a.png")
    assert ws.location_ok("images", "projects/kyoto/a.png")
    assert not ws.location_ok("images", "projects/a.png")
    assert ws.location_ok("documents", "downloads/report.docx")
    assert ws.location_ok("other", "other/blob.bin")


@pytest.mark.parametrize(("name", "content", "allowed"), [
    ("photo.png", png_bytes(), True),
    ("photo.png", b"just text pretending", False),
    ("photo.png", pe_bytes(), False),
    ("tool.exe", b"anything", False),
    ("macro.docm", b"PK\x03\x04", False),
    ("shortcut.lnk", b"L\x00\x00\x00", False),
    ("disk.iso", b"\x00" * 64, False),
    ("program.bin", b"\x7fELF\x02\x01\x01", False),
    ("notes.txt", "Grüße aus Köln\n".encode(), True),
    ("legacy.txt", "caf\xe9 au lait".encode("cp1252"), True),
    ("utf16.txt", "hello".encode("utf-16"), True),
    ("binary.txt", b"\x00\x01\x02\x03", False),
    ("doc.pdf", pdf_bytes("Hello"), True),
    ("doc.pdf", b"not a pdf", False),
    ("empty.txt", b"", True),
    ("empty.png", b"", False),
    ("song.mp3", b"ID3\x04\x00" + b"\x00" * 32, True),
    ("clip.mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 16, True),
    ("data.unknownext", b"\x13\x37 random bytes", True),
    ("vector.svg", b"<?xml version='1.0'?><svg xmlns='http://www.w3.org/2000/svg'/>", True),
    ("text-starting-mz.txt", b"MZ Corp annual report - plain text", True),
])
def test_inspect_content_policy(name: str, content: bytes, allowed: bool) -> None:
    reason = file_ops.inspect_content(name, content[:8192], len(content), io.BytesIO(content))
    assert (reason is None) is allowed, reason


def test_zip_bomb_and_macro_documents_are_refused() -> None:
    bomb = zip_bytes({"zeros.bin": b"\x00" * (64 * 1024 * 1024)})
    assert len(bomb) < 1024 * 1024
    assert "zip-bomb" in (file_ops.inspect_content("bomb.zip", bomb[:8192], len(bomb), io.BytesIO(bomb)) or "")
    macro = zip_bytes({"[Content_Types].xml": b"<Types/>", "word/document.xml": b"<w/>", "word/vbaProject.bin": b"x"})
    assert "macros" in (file_ops.inspect_content("evil.docx", macro[:8192], len(macro), io.BytesIO(macro)) or "")
    fake = zip_bytes({"hello.txt": b"hi"})
    assert "not a valid" in (file_ops.inspect_content("fake.docx", fake[:8192], len(fake), io.BytesIO(fake)) or "")
    ok = zip_bytes({"a.txt": b"hello", "b/c.txt": b"world"})
    assert file_ops.inspect_content("archive.zip", ok[:8192], len(ok), io.BytesIO(ok)) is None
