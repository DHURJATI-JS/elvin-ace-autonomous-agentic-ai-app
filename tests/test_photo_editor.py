"""Photo viewer + editor: POST /api/photo-editor/save, GET /api/photo-editor/source, the limits, the page wiring.

Files have no per-user owner in Elvin Ace (one account, many devices), so "someone else's file" is covered by the
records that are not the user's active files: unknown ids, files in the recycle bin and quarantine records all
answer 404, and tampered ids / URLs are refused before anything is read.
"""

from __future__ import annotations

import io
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from tests.conftest import api_headers
from tests.test_files_support import _integrity_safety_net, png_bytes, upload  # noqa: F401 - fixture re-used

ROOT = Path(__file__).resolve().parents[1]
SAVE = "/api/photo-editor/save"
SOURCE = "/api/photo-editor/source"


def _image(fmt: str, size: tuple[int, int] = (30, 20), color: tuple[int, int, int] = (200, 60, 40), *,
           exif: bool = False, text: str | None = None) -> bytes:
    img = Image.new("RGB", size, color)
    out = io.BytesIO()
    kwargs: dict[str, Any] = {}
    if exif:
        tags = Image.Exif()
        tags[0x010F] = "SecretCamMaker"  # Make
        tags[0x0110] = "SecretCamModel"  # Model
        kwargs["exif"] = tags.tobytes()
    if text and fmt == "PNG":
        info = PngInfo()
        info.add_text("Comment", text)
        kwargs["pnginfo"] = info
    img.save(out, fmt, **kwargs)
    return out.getvalue()


def _text_info(text: str) -> PngInfo:
    info = PngInfo()
    info.add_text("Comment", text)
    return info


def _new_png(client: Any, name: str | None = None) -> dict[str, Any]:
    r = upload(client, [(name or f"photo-{uuid.uuid4().hex[:8]}.png", png_bytes(size=(24, 16)))])
    assert r.status_code == 200, r.text
    files = r.json()["files"]
    assert files, r.json()
    return client.get(f"/api/files/{files[0]['id']}").json()


def _save(client: Any, data: bytes, *, mode: str = "copy", file_id: Any = None, filename: str = "edit.png",
          headers: dict[str, str] | None = None, **form: Any) -> Any:
    fields = {"mode": mode, **{k: str(v) for k, v in form.items()}}
    if file_id is not None:
        fields["file_id"] = str(file_id)
    return client.post(SAVE, data=fields, files={"image": (filename, data, "application/octet-stream")},
                       headers=headers if headers is not None else api_headers(client))


@pytest.fixture
def synced(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    from app.routers import photo_editor

    calls: list[tuple[Any, ...]] = []

    async def record(*args: Any, **kwargs: Any) -> None:
        calls.append(args)

    monkeypatch.setattr(photo_editor, "sync", record)
    return calls


# ------------------------------------------------------------------------------------------------ auth / csrf / idem
def test_anonymous_requests_are_refused(client):
    assert client.get(f"{SOURCE}?url=/files/1/preview", headers={"accept": "application/json"}).status_code == 401
    r = client.post(SAVE, data={"mode": "copy"}, files={"image": ("a.png", _image("PNG"), "image/png")},
                    headers={"Origin": "http://testserver", "Accept": "application/json"})
    assert r.status_code in (401, 403)


def test_csrf_token_is_required(auth_client):
    r = _save(auth_client, _image("PNG"), headers={"Origin": "http://testserver", "Accept": "application/json"})
    assert r.status_code == 403


def test_double_submit_is_refused(auth_client, synced):
    key = f"photo-{uuid.uuid4().hex}"
    first = _save(auth_client, _image("PNG"), headers=api_headers(auth_client, idem=key))
    assert first.status_code == 200, first.text
    again = _save(auth_client, _image("PNG"), headers=api_headers(auth_client, idem=key))
    assert again.status_code == 409


# ------------------------------------------------------------------------------------------------ validation
@pytest.mark.parametrize("payload", [
    pytest.param(lambda: _image("GIF"), id="gif"),
    pytest.param(lambda: _image("BMP"), id="bmp"),
    pytest.param(lambda: b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", id="svg"),
    pytest.param(lambda: b"\x89PNG\r\n\x1a\n" + b"not really a png" * 20, id="fake-png"),
    pytest.param(lambda: _image("PNG")[:60], id="truncated-png"),
    pytest.param(lambda: b"MZ\x90\x00" + b"\x00" * 200, id="exe"),
])
def test_only_real_png_jpeg_webp_is_accepted(auth_client, payload):
    r = _save(auth_client, payload(), filename="edit.png")
    assert r.status_code == 415, r.text


def test_mode_and_ids_are_validated(auth_client):
    assert _save(auth_client, _image("PNG"), mode="overwrite").status_code == 400
    for bad in ("1 OR 1=1", "-3", "0", "abc", "9" * 20, "../1"):
        r = _save(auth_client, _image("PNG"), mode="version", file_id=bad)
        assert r.status_code == 400, (bad, r.text)
    assert _save(auth_client, _image("PNG"), mode="version").status_code == 400  # version needs a file
    assert _save(auth_client, _image("PNG"), mode="version", file_id=1,
                 base_sha256="zz").status_code == 400
    r = auth_client.post(SAVE, data={"mode": "copy"}, headers=api_headers(auth_client))
    assert r.status_code == 400  # no picture


def test_too_large_pictures_are_refused(auth_client, monkeypatch):
    from app.core.limits import LIMITS

    monkeypatch.setitem(LIMITS, "photo_edit_max_side_px", 100)
    r = _save(auth_client, _image("PNG", size=(150, 20)))
    assert r.status_code == 413 and "too large" in r.json()["detail"]
    monkeypatch.setitem(LIMITS, "photo_edit_max_side_px", 12000)
    monkeypatch.setitem(LIMITS, "photo_edit_max_megapixels", 0)
    assert _save(auth_client, _image("PNG")).status_code == 413
    monkeypatch.setitem(LIMITS, "photo_edit_max_megapixels", 50)
    monkeypatch.setitem(LIMITS, "photo_edit_mb", 0)
    r = _save(auth_client, _image("PNG"))
    assert r.status_code == 413 and "MB" in r.json()["detail"]


def test_limits_are_env_settings():
    from app.core import limits as L

    for name in ("photo_edit_mb", "photo_edit_max_side_px", "photo_edit_max_megapixels"):
        assert name in L.DEFAULTS
        assert f"LIMIT_{name.upper()}=" in (ROOT / ".env.example").read_text(encoding="utf-8")


def test_limit_override_from_env(monkeypatch):
    from app.core.limits import LIMITS, get_limits

    monkeypatch.setenv("LIMIT_PHOTO_EDIT_MB", "3")
    try:
        get_limits().reload()
        assert LIMITS["photo_edit_mb"] == 3
    finally:
        monkeypatch.delenv("LIMIT_PHOTO_EDIT_MB")
        get_limits().reload()
    assert LIMITS["photo_edit_mb"] == 20


# ------------------------------------------------------------------------------------------------ saving
def test_save_as_new_version_keeps_the_file_type_and_strips_metadata(auth_client, synced):
    f = _new_png(auth_client)
    edited = _image("JPEG", size=(30, 20), exif=True)
    assert b"SecretCamMaker" in edited
    r = _save(auth_client, edited, mode="version", file_id=f["id"], base_sha256=f["sha256"], filename="x.jpg")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "version" and body["id"] == f["id"] and body["name"] == f["name"]
    assert body["version_count"] == 2 and body["sha256"] != f["sha256"]
    stored = auth_client.get(f"/files/{f['id']}/download").content
    assert stored.startswith(b"\x89PNG\r\n\x1a\n")  # still a PNG: an edit never changes a file's type
    assert b"SecretCamMaker" not in stored
    with Image.open(io.BytesIO(stored)) as img:
        assert img.size == (30, 20)
    versions = auth_client.get(f"/api/files/{f['id']}/versions").json()["items"]
    assert versions[0]["note"] == "Edited in the photo editor" and versions[0]["author"] == "user"
    assert ("file", "update", f["id"]) in [(c[1], c[2], c[3]) for c in synced]


def test_version_conflict_is_reported(auth_client):
    f = _new_png(auth_client)
    r = _save(auth_client, _image("PNG"), mode="version", file_id=f["id"], base_sha256="0" * 64)
    assert r.status_code == 409
    assert auth_client.get(f"/api/files/{f['id']}").json()["version_count"] == 1


def test_save_as_copy_goes_to_edited_images(auth_client, synced):
    stem = f"holiday-{uuid.uuid4().hex[:6]}"
    f = _new_png(auth_client, name=f"{stem}.png")
    r = _save(auth_client, _image("JPEG", exif=True), mode="copy", file_id=f["id"], filename="x.png")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "copy" and body["id"] != f["id"]
    assert body["folder"] == "images/Edited images"
    assert body["name"] == f"{stem} (edited).jpg"  # named after the source; the decoded type picks the extension
    named = _save(auth_client, _image("PNG"), mode="copy", file_id=f["id"], name="Sunset crop.jpg")
    assert named.status_code == 200 and named.json()["name"] == "Sunset crop.png"
    stored = auth_client.get(f"/files/{body['id']}/download").content
    assert stored.startswith(b"\xff\xd8") and b"SecretCamMaker" not in stored
    with Image.open(io.BytesIO(stored)) as img:
        assert len(img.getexif()) == 0
    assert auth_client.get(f"/api/files/{f['id']}").json()["version_count"] == 1  # the original is untouched
    assert ("file", "create", body["id"]) in [(c[1], c[2], c[3]) for c in synced]


def test_copy_without_a_source_file_and_png_text_is_dropped(auth_client):
    data = _image("PNG", text="secret-note-123")
    with Image.open(io.BytesIO(data)) as img:  # also an embedded colour profile (iCCP chunk)
        out = io.BytesIO()
        img.save(out, "PNG", pnginfo=_text_info("secret-note-123"), icc_profile=b"ICC-PROFILE-BYTES" * 8)
        data = out.getvalue()
    assert b"iCCP" in data
    r = _save(auth_client, data, mode="copy", filename="blob")
    assert r.status_code == 200, r.text
    body = r.json()
    assert re.fullmatch(r"picture \(edited\)( \(\d+\))?\.png", body["name"]), body["name"]  # "(2)" when taken
    stored = auth_client.get(f"/files/{body['id']}/download").content
    assert b"secret-note-123" not in stored and b"iCCP" not in stored


def test_webp_is_accepted(auth_client):
    r = _save(auth_client, _image("WEBP"), mode="copy", filename="w.webp")
    assert r.status_code == 200, r.text
    assert r.json()["name"].endswith(".webp")


def test_unknown_trashed_and_non_picture_files(auth_client):
    assert _save(auth_client, _image("PNG"), mode="version", file_id=987654321).status_code == 404
    assert _save(auth_client, _image("PNG"), mode="copy", file_id=987654321).status_code == 404
    f = _new_png(auth_client)
    assert auth_client.delete(f"/api/files/{f['id']}", headers=api_headers(auth_client)).status_code == 200
    assert _save(auth_client, _image("PNG"), mode="version", file_id=f["id"]).status_code == 404
    assert auth_client.get(f"{SOURCE}?url=/files/{f['id']}/preview").status_code == 404
    text = upload(auth_client, [(f"notes-{uuid.uuid4().hex[:6]}.txt", b"hello")]).json()["files"][0]
    assert _save(auth_client, _image("PNG"), mode="version", file_id=text["id"]).status_code == 415
    assert auth_client.get(f"{SOURCE}?url=/files/{text['id']}/preview").status_code == 404


def test_infected_or_unscannable_pictures_are_not_saved(auth_client, monkeypatch):
    from app.core.config import get_settings
    from app.services import file_ops
    from app.services.clamav import ScanResult

    class Infected:
        async def scan_bytes(self, data: bytes) -> Any:
            return ScanResult(clean=False, signature="Elvin.Test.Malware", raw="stream: FOUND")

        async def scan_stream(self, chunks: Any) -> Any:
            return ScanResult(clean=False, signature="Elvin.Test.Malware", raw="stream: FOUND")

    monkeypatch.setattr(get_settings(), "CLAMAV_ENABLED", True)
    monkeypatch.setattr(get_settings(), "CLAMAV_FAIL_OPEN", False)
    monkeypatch.setattr(file_ops, "get_clamav", lambda: Infected())
    before = auth_client.get("/api/files/usage").json()
    r = _save(auth_client, _image("PNG"), mode="copy")
    assert r.status_code == 422 and "Malware" in r.json()["detail"]
    assert auth_client.get("/api/files/usage").json().get("files") == before.get("files")


def test_workspace_block_and_full_workspace(auth_client, monkeypatch):
    from app.core.access import INTEGRITY
    from app.core.limits import LIMITS

    monkeypatch.setitem(INTEGRITY, "blocked", True)
    assert _save(auth_client, _image("PNG")).status_code == 423
    monkeypatch.setitem(INTEGRITY, "blocked", False)
    monkeypatch.setitem(LIMITS, "workspace_files", 0)
    r = _save(auth_client, _image("PNG"))
    assert r.status_code == 409 and "full" in r.json()["detail"]


# ------------------------------------------------------------------------------------------------ source lookup
def test_source_lookup_finds_the_file_behind_a_picture(auth_client):
    f = _new_png(auth_client)
    for url in (f"/files/{f['id']}/preview", f"/files/{f['id']}/download", f"/api/files/{f['id']}/thumb?size=320&v=1",
                f"/api/files/{f['id']}/versions/1/download"):
        r = auth_client.get(SOURCE, params={"url": url})
        assert r.status_code == 200, (url, r.text)
        data = r.json()
        assert data["file_id"] == f["id"] and data["name"] == f["name"] and data["versionable"] is True
        assert data["format"] == "PNG" and data["download"] == f"/files/{f['id']}/download"


@pytest.mark.parametrize("url", [
    "https://evil.example/files/1/preview", "//evil.example/files/1/preview", "/files/../etc/passwd",
    "/files/1/preview/../../x", "/static/img/favicon.svg", "javascript:alert(1)", "data:image/png;base64,AAAA",
    "/api/media/items/987654321/file", "/files/987654321/preview", "", "/files/" + "9" * 30 + "/preview",
])
def test_source_lookup_refuses_other_urls(auth_client, url):
    assert auth_client.get(SOURCE, params={"url": url}).status_code == 404


# ------------------------------------------------------------------------------------------------ page wiring
def test_base_template_loads_the_viewer_for_signed_in_users(auth_client):
    page = auth_client.get("/files", headers={"accept": "text/html"}).text
    assert re.search(r'<script type="module" src="[^"]*js/core/photo-viewer\.js[^"]*" nonce="[^"]+"></script>', page)


def test_login_page_does_not_load_the_viewer(client):
    page = client.get("/auth/login", headers={"accept": "text/html"}).text
    assert "photo-viewer.js" not in page


def test_viewer_module_and_css():
    js = (ROOT / "app/static/js/core/photo-viewer.js").read_text(encoding="utf-8")
    for marker in ("/api/photo-editor/save", "/api/photo-editor/source", "data-no-viewer", 'role: "dialog"',
                   '"aria-modal": "true"', "export function isContentImage", "export function openPhotoViewer",
                   "getImageData", "toBlob", "Save as new version", "Save as a copy", "MIN_PX = 48"):
        assert marker in js, marker
    assert "innerHTML" not in js
    assert not re.search(r"(?<![\w.])(alert|confirm|prompt)\(", js)
    src = (ROOT / "app/static/src/tailwind.css").read_text(encoding="utf-8")
    assert "/* ===== photo viewer (Part 1) =====" in src
    built = (ROOT / "app/static/css/tailwind.css").read_text(encoding="utf-8")
    for cls in (".pv-root", ".pv-panel", ".pv-canvas", ".pv-chip"):
        assert cls in built, cls


def test_csp_still_strict_for_pictures(auth_client):
    csp = auth_client.get("/files", headers={"accept": "text/html"}).headers["content-security-policy"]
    img_src = re.search(r"img-src ([^;]+)", csp).group(1)
    assert "'self'" in img_src and "*" not in img_src.split()
