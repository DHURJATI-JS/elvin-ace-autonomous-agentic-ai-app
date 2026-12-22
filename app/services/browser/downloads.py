"""Download pipeline: every file that reaches the workspace from the web goes through here.

1. Fetched through ``safe_http`` (SSRF-safe, redirects re-validated) - or, for downloads started inside the
   built-in browser, read from Chromium's private temp folder (that traffic already went through the SSRF proxy);
2. size cap (``LIMITS["downloads_mb"]``);
3. executables are refused by extension AND by content (PE ``MZ``, ELF, Mach-O, shebang scripts, installers);
4. ClamAV scan (fail closed: scanner unavailable -> refused; AI-initiated downloads are refused when scanning is
   disabled); infected files are never written;
5. saved to ``data/workspace/downloads/`` (unique name) and registered as a workspace file;
6. every attempt is recorded (``BrowserDownload``) and synced to all devices.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import mimetypes
import re
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from app.core.config import get_settings
from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.files import WorkspaceFile
from app.models.system import BrowserDownload
from app.services.activity import log_activity
from app.services.clamav import ClamAVError, ClamAVSizeLimitExceeded, ClamAVUnavailable, get_clamav
from app.services.realtime import emit_user, sync

logger = logging.getLogger(__name__)

EXECUTABLE_EXTS = {
    "exe", "msi", "msp", "msix", "msixbundle", "appx", "appxbundle", "bat", "cmd", "com", "scr", "pif", "cpl",
    "ps1", "psm1", "psd1", "vbs", "vbe", "js", "jse", "wsf", "wsh", "hta", "jar", "apk", "aab", "xapk", "app",
    "dmg", "pkg", "mpkg", "deb", "rpm", "sh", "bash", "zsh", "run", "bin", "elf", "dll", "sys", "drv", "ocx",
    "lnk", "url", "reg", "inf", "gadget", "msc", "application", "appref-ms", "iso", "img", "vhd", "vhdx",
    "scf", "xll", "xlam", "docm", "dotm", "xlsm", "pptm", "ppam", "action", "command", "workflow", "ipa", "out",
}
MAGIC = [
    (b"MZ", "a Windows executable (PE)"),
    (b"\x7fELF", "a Linux executable (ELF)"),
    (b"\xfe\xed\xfa\xce", "a macOS executable (Mach-O)"),
    (b"\xfe\xed\xfa\xcf", "a macOS executable (Mach-O)"),
    (b"\xce\xfa\xed\xfe", "a macOS executable (Mach-O)"),
    (b"\xcf\xfa\xed\xfe", "a macOS executable (Mach-O)"),
    (b"\xca\xfe\xba\xbe", "a universal binary / Java class"),
    (b"#!", "a script with an interpreter line"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", None),  # OLE2: only refused with a macro extension (handled by ext)
]
_FILENAME_RE = re.compile(r"""filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)"""
                          r"""|filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;]+)""")


class DownloadRefused(Exception):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def max_bytes() -> int:
    return LIMITS["downloads_mb"] * 1024 * 1024


def executable_reason(name: str, head: bytes) -> str | None:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext in EXECUTABLE_EXTS:
        return f".{ext} files can run code - executables are refused"
    for magic, what in MAGIC:
        if what and head.startswith(magic):
            return f"the file is {what} - executables are refused"
    return None


def safe_filename(name: str | None, url: str = "", content_type: str = "") -> str:
    raw = unquote(name or "") or unquote(Path(urlsplit(url).path).name) or "download"
    raw = unicodedata.normalize("NFKC", raw.replace("\\", "/").split("/")[-1])
    raw = "".join(ch for ch in raw if ch.isprintable() and ch not in '<>:"/\\|?*;\x00').strip(" .")
    if not raw:
        raw = "download"
    stem = raw.split(".")[0].lower()
    if stem in {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}:
        raw = "_" + raw
    if "." not in raw and content_type:
        ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) or ""
        raw += ext
    if len(raw) > 150:
        base, dot, ext = raw.rpartition(".")
        raw = (base[:140] + dot + ext[:9]) if dot else raw[:150]
    return raw


def filename_from_headers(headers: dict[str, str]) -> str | None:
    disposition = headers.get("content-disposition", "")
    m = _FILENAME_RE.search(disposition)
    if not m:
        return None
    return unquote((m.group(1) or m.group(2) or m.group(3) or "").strip().strip('"'))


async def virus_scan(data: bytes, *, required: bool) -> tuple[str, str]:
    """("clean"|"unscanned"|"infected"|"refused", detail). Fails closed."""
    s = get_settings()
    if not s.CLAMAV_ENABLED:
        if required:
            return "refused", "virus scanning is disabled (CLAMAV_ENABLED=false) - AI downloads are refused"
        return "unscanned", "virus scanning is disabled"
    try:
        result = await get_clamav().scan_bytes(data)
    except ClamAVSizeLimitExceeded:
        return "refused", "the file is too large for the virus scanner"
    except ClamAVUnavailable:
        if s.CLAMAV_FAIL_OPEN and not required:
            return "unscanned", "virus scanner unreachable (CLAMAV_FAIL_OPEN)"
        return "refused", "the virus scanner is unavailable - refused (fail closed)"
    except ClamAVError as exc:
        return "refused", f"virus scan failed: {exc}"[:200]
    if result.infected:
        return "infected", f"malware found: {result.signature}"
    return "clean", ""


def _unique_rel(folder: str, name: str) -> str:
    from app.services.workspace import resolve

    base, dot, ext = name.rpartition(".")
    if not dot:
        base, ext = name, ""
    candidate = f"{folder}/{name}"
    n = 1
    while resolve(candidate).exists():
        n += 1
        candidate = f"{folder}/{base} ({n}){dot}{ext}"
        if n > 999:
            raise DownloadRefused("error", "too many files with this name")
    return candidate


async def register_workspace_file(rel: str, data: bytes, *, origin: str, scan_status: str,
                                  user_id: int | None = None, meta: dict[str, Any] | None = None) -> tuple[int, str]:
    """Store ``data`` as a NEW workspace file (a free "name (2).ext" variant when the name is taken).

    Uses the file manager's journaled, versioned all-or-nothing write (``app.services.file_ops.commit_writes``)
    when it is installed - the bytes were already virus-scanned here, so its scan is not repeated - else writes the
    file and its WorkspaceFile row directly. Returns ``(file_id, path)``; raises DownloadRefused when the file
    manager's content policy refuses the file."""
    from app.services.workspace import category_for, clean_rel, resolve

    rel = clean_rel(rel)
    try:
        from app.services import file_ops
    except ImportError:  # the Files feature is optional for this module
        file_ops = None  # type: ignore[assignment]
    if file_ops is not None and hasattr(file_ops, "commit_writes") and hasattr(file_ops, "WritePlan"):
        plan = file_ops.WritePlan(data=data, rel=rel, origin=origin[:24], meta=dict(meta or {}),
                                  note="Downloaded by the built-in browser", scan_status=scan_status)
        try:
            async with get_sessionmaker()() as db:
                rows = await file_ops.commit_writes(db, [plan], done=True, author="system",
                                                    note="Downloaded by the built-in browser", scan=False,
                                                    user_id=user_id)
        except file_ops.FileOpError as exc:
            raise DownloadRefused("refused", str(exc)[:200]) from exc
        row = rows[0]
        with contextlib.suppress(Exception):
            await file_ops.queue_index([row.id], user_id=user_id)
        await sync(user_id, "file", "create", row.id, {"path": row.path, "name": row.name})
        return row.id, row.path
    folder, _, name = rel.rpartition("/")
    rel = _unique_rel(folder or "other", name)
    path = resolve(rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    async with get_sessionmaker()() as db:
        row = WorkspaceFile(path=rel, name=path.name, category=category_for(path.name), mime=mime, size=len(data),
                            sha256=hashlib.sha256(data).hexdigest(), origin=origin[:24], scan_status=scan_status,
                            meta={**(meta or {}), "mtime_ns": path.stat().st_mtime_ns})
        db.add(row)
        await db.commit()
        file_id = row.id
    await sync(user_id, "file", "create", file_id, {"path": rel, "name": path.name})
    return file_id, rel


async def _record(url: str, status: str, detail: str, file_id: int | None, user_id: int | None) -> int | None:
    try:
        async with get_sessionmaker()() as db:
            row = BrowserDownload(url=url[:800], status=status[:16], detail=detail[:300], file_id=file_id)
            db.add(row)
            await db.commit()
            row_id = row.id
    except Exception:
        logger.exception("could not record the download")
        row_id = None
    await sync(user_id, "browser_download", "create", row_id, {"status": status, "detail": detail[:200]})
    return row_id


async def save_download(data: bytes, name: str, url: str, *, by_ai: bool, user_id: int | None = None,
                        content_type: str = "", ctx: Any = None) -> dict[str, Any]:
    """Run the checks and store the file. Never raises for a refused file: the result says what happened."""
    filename = safe_filename(name, url, content_type)
    who = "AI" if by_ai else "You"

    async def finish(status: str, detail: str, file_id: int | None = None, rel: str | None = None) -> dict[str, Any]:
        row_id = await _record(url, status, detail, file_id, user_id)
        level = "ok" if status == "ok" else "warn" if status in ("refused", "error") else "error"
        message = (f"Downloaded {filename} to the workspace (virus scan: {detail or 'clean'})" if status == "ok"
                   else f"Download of {filename} {status}: {detail}")
        await log_activity(message, level=level, source="browser", job_id=getattr(ctx, "job_id", None),
                           user_id=user_id)
        await emit_user(user_id, "browser.download", {"status": status, "name": filename, "detail": detail[:200],
                                                      "file_id": file_id, "by": who})
        return {"ok": status == "ok", "status": status, "detail": detail, "name": filename, "file_id": file_id,
                "path": rel, "download_id": row_id, "size": len(data)}

    if len(data) > max_bytes():
        return await finish("refused", f"larger than {LIMITS['downloads_mb']} MB")
    if not data:
        return await finish("error", "the file is empty")
    reason = executable_reason(filename, data[:64])
    if reason:
        return await finish("refused", reason)
    await log_activity(f"Scanning {filename} with ClamAV", level="step", source="browser",
                       job_id=getattr(ctx, "job_id", None), user_id=user_id)
    scan_status, detail = await virus_scan(data, required=by_ai)
    if scan_status == "infected":
        return await finish("infected", detail)
    if scan_status == "refused":
        return await finish("refused", detail)
    try:
        file_id, stored_rel = await register_workspace_file(
            f"downloads/{filename}", data, origin="download",
            scan_status="clean" if scan_status == "clean" else "unscanned", user_id=user_id,
            meta={"source_url": url[:800], "by_ai": by_ai})
    except DownloadRefused as exc:
        return await finish(exc.status, exc.detail)
    except Exception as exc:  # disk full, database down...
        logger.exception("could not save the download")
        return await finish("error", f"could not save: {type(exc).__name__}")
    return await finish("ok", "clean" if scan_status == "clean" else detail, file_id, stored_rel)


async def download_url(url: str, *, by_ai: bool, user_id: int | None = None, ctx: Any = None) -> dict[str, Any]:
    """Fetch ``url`` with the SSRF-safe client and run the pipeline."""
    import httpx

    from app.services.safe_http import UnsafeURL, safe_get

    try:
        resp = await safe_get(url, timeout=120.0, max_bytes=max_bytes())
    except UnsafeURL as exc:
        result = {"ok": False, "status": "refused", "detail": str(exc), "name": safe_filename(None, url)}
        await _record(url, "refused", str(exc), None, user_id)
        return result
    except httpx.HTTPError as exc:
        await _record(url, "error", f"{type(exc).__name__}", None, user_id)
        return {"ok": False, "status": "error", "detail": f"download failed: {type(exc).__name__}"}
    if resp.status_code >= 400:
        await _record(url, "error", f"HTTP {resp.status_code}", None, user_id)
        return {"ok": False, "status": "error", "detail": f"the server answered HTTP {resp.status_code}"}
    name = filename_from_headers(resp.headers) or None
    return await save_download(resp.content, name or "", resp.url, by_ai=by_ai, user_id=user_id,
                               content_type=resp.headers.get("content-type", ""), ctx=ctx)


async def process_browser_download(path: str, name: str, url: str, *, by_ai: bool,
                                   user_id: int | None = None) -> dict[str, Any]:
    """A download finished inside Chromium (temp folder): check it, then move it into the workspace."""
    file = Path(path)
    try:
        size = (await asyncio.to_thread(file.stat)).st_size
        if size > max_bytes():
            await _record(url, "refused", f"larger than {LIMITS['downloads_mb']} MB", None, user_id)
            await emit_user(user_id, "browser.download", {"status": "refused", "name": name,
                                                          "detail": f"larger than {LIMITS['downloads_mb']} MB"})
            return {"ok": False, "status": "refused"}
        data = await asyncio.to_thread(file.read_bytes)
        return await save_download(data, name, url, by_ai=by_ai, user_id=user_id)
    finally:
        with contextlib.suppress(OSError):
            await asyncio.to_thread(file.unlink)
