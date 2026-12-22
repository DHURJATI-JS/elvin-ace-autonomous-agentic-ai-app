"""Safe ``.zip`` import into a project: everything is checked BEFORE a single byte is written.

Refused (the whole archive): zip-slip (absolute paths, ``..``, drive letters, anything the project boundary
refuses), symlink entries, encrypted entries, more than ZIP_MAX_FILES entries, an entry or total size over the
limits, a compression ratio over ZIP_MAX_RATIO (zip bombs - also enforced while decompressing, so lying headers
do not help), and any file ClamAV reports (or every file when ClamAV is unreachable: fail closed). Accepted
archives are written through the write-ahead journal (all-or-nothing) and saved as a new version.
"""

from __future__ import annotations

import asyncio
import io
import stat
import zipfile
from pathlib import PurePosixPath
from typing import Any

from app.core.config import get_settings
from app.models.chat import Project
from app.services.code import limits as L
from app.services.code import versions
from app.services.code.fsutil import project_lock, run_uncancellable
from app.services.code.journal import Change, apply_changes
from app.services.code.paths import PathRefused, clean_project_rel, project_root

JUNK = ("__MACOSX/", ".DS_Store", "Thumbs.db", "desktop.ini")


class ArchiveRefused(ValueError):
    """The archive was refused; nothing was written (message is safe to show)."""


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return bool(mode) and stat.S_ISLNK(mode)


def _entry_name(raw: str) -> str:
    name = raw.replace("\\", "/")
    if name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        raise ArchiveRefused(f"zip-slip: absolute path in the archive ({raw[:120]})")
    if ".." in PurePosixPath(name).parts:
        raise ArchiveRefused(f"zip-slip: '..' in the archive ({raw[:120]})")
    return name


def inspect_zip(data: bytes, dest: str = "") -> list[tuple[zipfile.ZipInfo, str]]:
    """Validate every entry; returns (info, project-relative target) for the files to extract."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ArchiveRefused("this is not a valid .zip file") from exc
    infos = zf.infolist()
    if len(infos) > L.ZIP_MAX_FILES:
        raise ArchiveRefused(f"the archive has {len(infos)} entries (at most {L.ZIP_MAX_FILES})")
    total = 0
    out: list[tuple[zipfile.ZipInfo, str]] = []
    for info in infos:
        name = _entry_name(info.filename)
        if info.flag_bits & 0x1:
            raise ArchiveRefused(f"encrypted entries are refused ({info.filename[:120]})")
        if _is_symlink(info):
            raise ArchiveRefused(f"symlinks are refused ({info.filename[:120]})")
        if info.is_dir() or any(name.startswith(j) or name.endswith("/" + j) or name == j for j in JUNK):
            continue
        if info.file_size > L.ZIP_MAX_ENTRY_BYTES:
            raise ArchiveRefused(f"{name} is larger than {L.ZIP_MAX_ENTRY_BYTES // (1024 * 1024)} MB")
        if info.file_size > 1024 * 1024 and info.file_size / max(info.compress_size, 1) > L.ZIP_MAX_RATIO:
            raise ArchiveRefused(f"zip bomb: {name} expands more than {L.ZIP_MAX_RATIO}x")
        total += info.file_size
        if total > L.ZIP_MAX_TOTAL_BYTES:
            raise ArchiveRefused(f"the archive expands to more than {L.ZIP_MAX_TOTAL_BYTES // (1024 * 1024)} MB")
        try:
            target = clean_project_rel(f"{dest}/{name}" if dest else name)
        except PathRefused as exc:
            raise ArchiveRefused(f"refused path in the archive: {exc}") from exc
        out.append((info, target))
    if total > 1024 * 1024 and total / max(len(data), 1) > L.ZIP_MAX_RATIO:
        raise ArchiveRefused(f"zip bomb: the archive expands more than {L.ZIP_MAX_RATIO}x")
    return out


def read_entries(data: bytes, entries: list[tuple[zipfile.ZipInfo, str]]) -> list[tuple[str, bytes]]:
    """Decompress with a hard byte budget per entry (headers can lie about sizes)."""
    zf = zipfile.ZipFile(io.BytesIO(data))
    files: list[tuple[str, bytes]] = []
    for info, target in entries:
        limit = min(info.file_size, L.ZIP_MAX_ENTRY_BYTES)
        with zf.open(info) as fh:
            chunk = fh.read(limit + 1)
        if len(chunk) > limit:
            raise ArchiveRefused(f"zip bomb: {info.filename[:120]} is bigger than its header says")
        files.append((target, chunk))
    return files


async def scan_files(files: list[tuple[str, bytes]]) -> list[dict[str, str]]:
    """ClamAV every file (fail closed). Returns infected files; raises ArchiveRefused when unreachable."""
    if not get_settings().CLAMAV_ENABLED:
        return []
    from app.services.clamav import ClamAVError, get_clamav

    client = get_clamav()
    sem = asyncio.Semaphore(6)
    infected: list[dict[str, str]] = []

    async def one(path: str, data: bytes) -> None:
        async with sem:
            result = await client.scan_bytes(data)
        if result.infected:
            infected.append({"path": path, "signature": result.signature or "unknown"})

    try:
        await asyncio.gather(*(one(p, d) for p, d in files))
    except ClamAVError as exc:
        raise ArchiveRefused(f"the virus scanner (ClamAV) is not reachable, so nothing was imported ({exc})") from exc
    return infected


def default_folder(filename: str) -> str:
    stem = (filename or "upload.zip").replace("\\", "/").rsplit("/", 1)[-1]
    stem = stem[:-4] if stem.lower().endswith(".zip") else stem
    try:
        return clean_project_rel(stem or "upload")
    except PathRefused:
        return "upload"


async def import_zip(db: Any, project: Project, data: bytes, *, dest: str, user_id: int | None = None
                     ) -> dict[str, Any]:
    """Validate, scan and unpack ``data`` into ``dest`` of the project (all-or-nothing, versioned)."""
    dest = clean_project_rel(dest) if dest else ""
    entries = await asyncio.to_thread(inspect_zip, data, dest)
    if not entries:
        raise ArchiveRefused("the archive contains no files")
    files = await asyncio.to_thread(read_entries, data, entries)
    infected = await scan_files(files)
    if infected:
        raise ArchiveRefused("ClamAV found malware, nothing was imported: "
                             + ", ".join(f"{i['path']} ({i['signature']})" for i in infected[:10]))
    async with project_lock(project.id):
        base = project_root(project.slug)
        result = await run_uncancellable(apply_changes, project.id, base, [Change(p, d) for p, d in files],
                                         label=f"unzip into {dest or '/'}")
        version, _ = await versions.snapshot_unlocked(db, project, label=f"unzipped {len(files)} file(s) into "
                                                      f"{dest or 'the project'}", author="user")
    return {"ok": True, "folder": dest, "files": len(files), "written": len(result["written"]),
            "version_id": version.id if version else None}
