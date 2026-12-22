"""Timestamped, hash-chained, verified project versions.

* **Blobs**: every file's bytes are stored once, content-addressed by SHA-256 and encrypted at rest
  (``data/code/blobs/<project>/<aa>/<sha256>``); a blob that no longer decrypts or hashes to its name is tampered.
* **Manifest**: ``{path: [sha256, size]}`` recorded in the database (``code_versions``) AND as a local JSON copy
  (``data/code/manifests/<project>/v<n>.json``) - tampering with either one is detected.
* **Chain**: ``chain_hash = sha256(prev_chain_hash | version_no | stamp | manifest_hash | label | author)``; every
  version points at the previous one, so removing, editing or re-ordering history breaks verification.

Restoring a version goes through the write-ahead journal; a restore that would remove files needs the password
(checked by the caller) and the current state is always saved as a version first, so nothing is ever lost.

**History switch (per project, on by default):** turned off, the routine versions after saves, uploads, renames
and Elvin's steps are no longer recorded. Safety copies (``essential=True``: the start of every Elvin task, the
state before a restore, files before you delete them) are still saved, so Stop, Retry and undo keep working, and
explicit save points stay possible. Turning history off never deletes the existing versions; only
:func:`delete_all_versions` does (an explicit second choice that needs the password).
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import CryptoError, decrypt_bytes, encrypt_bytes
from app.models.chat import Project
from app.models.code_models import CodeVersion
from app.services.code import limits as L
from app.services.code.fsutil import (
    atomic_write,
    code_data_root,
    is_text_bytes,
    project_lock,
    run_uncancellable,
    sha256_bytes,
)
from app.services.code.journal import Change, apply_changes
from app.services.code.paths import iter_files, project_root

logger = logging.getLogger(__name__)

GENESIS = "0" * 64
BLOB_PURPOSE = "code.blob"
#: app_settings row of a project's history switch ({"enabled": bool, "changed_at": iso}); no row = on
HISTORY_KEY = "code.history.{}"


class BlobCorrupt(RuntimeError):
    pass


class PasswordRequired(PermissionError):
    """The operation would remove files: the caller must verify the account password first."""


# ------------------------------------------------------------------ storage
def blobs_dir(project_id: int) -> Path:
    return code_data_root() / "blobs" / str(int(project_id))


def manifests_dir(project_id: int) -> Path:
    return code_data_root() / "manifests" / str(int(project_id))


def blob_path(project_id: int, sha: str) -> Path:
    if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise BlobCorrupt(f"invalid blob name {sha[:16]}")
    return blobs_dir(project_id) / sha[:2] / sha


def store_blob(project_id: int, data: bytes, sha: str | None = None) -> str:
    sha = sha or sha256_bytes(data)
    path = blob_path(project_id, sha)
    if not path.exists():
        atomic_write(path, encrypt_bytes(data, BLOB_PURPOSE))
    return sha


def read_blob(project_id: int, sha: str) -> bytes:
    path = blob_path(project_id, sha)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise BlobCorrupt(f"blob {sha[:12]} is missing") from exc
    try:
        data = decrypt_bytes(raw, BLOB_PURPOSE)
    except CryptoError as exc:
        raise BlobCorrupt(f"blob {sha[:12]} was modified (decryption failed)") from exc
    if sha256_bytes(data) != sha:
        raise BlobCorrupt(f"blob {sha[:12]} does not match its hash")
    return data


def manifest_hash(manifest: dict[str, Any]) -> str:
    canonical = json.dumps({k: [v[0], int(v[1])] for k, v in sorted(manifest.items())}, separators=(",", ":"),
                           ensure_ascii=False)
    return sha256_bytes(canonical.encode("utf-8"))


def chain_hash(prev_hash: str, version_no: int, stamp: str, m_hash: str, label: str, author: str) -> str:
    return sha256_bytes(f"{prev_hash}|{version_no}|{stamp}|{m_hash}|{label}|{author}".encode())


def _local_copy_path(project_id: int, version_no: int) -> Path:
    return manifests_dir(project_id) / f"v{int(version_no)}.json"


def _write_local_copy(v: CodeVersion) -> None:
    data = {"project_id": v.project_id, "version_no": v.version_no, "label": v.label, "author": v.author,
            "task_id": v.task_id, "stamp": v.stamp, "manifest": v.manifest, "skipped": v.skipped,
            "manifest_hash": v.manifest_hash, "prev_hash": v.prev_hash, "chain_hash": v.chain_hash}
    atomic_write(_local_copy_path(v.project_id, v.version_no),
                 json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True).encode("utf-8"))


# ------------------------------------------------------------------ scanning
@dataclass
class TreeScan:
    manifest: dict[str, list[Any]] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    total: int = 0


def scan_tree(project_id: int, base: Path, *, store: bool = True) -> TreeScan:
    """Hash every project file (blocking). ``store`` also saves each file's bytes as a blob."""
    scan = TreeScan()
    if not base.exists():
        return scan
    for entry in iter_files(base, max_files=L.SNAPSHOT_MAX_FILES + 1):
        if len(scan.manifest) >= L.SNAPSHOT_MAX_FILES:
            scan.skipped.append(entry.rel)
            continue
        if entry.size > L.SNAPSHOT_MAX_FILE_BYTES or scan.total + entry.size > L.SNAPSHOT_MAX_TOTAL_BYTES:
            scan.skipped.append(entry.rel)
            continue
        try:
            data = entry.path.read_bytes()
        except OSError:
            scan.skipped.append(entry.rel)
            continue
        sha = sha256_bytes(data)
        if store:
            store_blob(project_id, data, sha)
        scan.manifest[entry.rel] = [sha, len(data)]
        scan.total += len(data)
    return scan


# ------------------------------------------------------------------ versions
async def latest_version(db: AsyncSession, project_id: int) -> CodeVersion | None:
    return (await db.execute(select(CodeVersion).where(CodeVersion.project_id == project_id)
                             .order_by(CodeVersion.version_no.desc()).limit(1))).scalar_one_or_none()


def _identity(project: Project) -> str:
    """Folder name + creation stamp: binds the history switch to THIS project (SQLite reuses the id of a deleted
    project, and its timestamps only have whole seconds)."""
    created = project.created_at
    born = (created if created.tzinfo else created.replace(tzinfo=UTC)).isoformat() if created else ""
    return f"{project.slug}|{born}"


async def _history_row(db: AsyncSession, project: Project) -> dict[str, Any]:
    from app.services.settings_store import get_setting

    value = await get_setting(db, HISTORY_KEY.format(int(project.id)))
    if not isinstance(value, dict) or value.get("project") != _identity(project):
        return {}  # no switch yet, or one left behind by a deleted project with the same id
    return value


async def history_enabled(db: AsyncSession, project: Project) -> bool:
    """Is version history on for this project? (an app_settings row; no row = on)"""
    return (await _history_row(db, project)).get("enabled") is not False


async def _history_on_now(project: Project) -> bool:
    """history_enabled() in its own short session: the caller's transaction is not started before the file scan
    (on SQLite a read transaction kept open that long loses against a concurrent commit when it writes)."""
    from app.db.session import get_sessionmaker

    async with get_sessionmaker()() as session:
        return await history_enabled(session, project)


async def history_setting(db: AsyncSession, project: Project) -> dict[str, Any]:
    value = await _history_row(db, project)
    count = int((await db.execute(select(func.count()).select_from(CodeVersion)
                                  .where(CodeVersion.project_id == project.id))).scalar_one())
    return {"enabled": value.get("enabled") is not False, "changed_at": value.get("changed_at"), "versions": count}


async def set_history_enabled(db: AsyncSession, project: Project, enabled: bool) -> None:
    """Switch version history on/off for a project. Never deletes a version."""
    from app.services.settings_store import set_setting

    await set_setting(db, HISTORY_KEY.format(int(project.id)),
                      {"enabled": bool(enabled), "changed_at": datetime.now(UTC).isoformat(),
                       "project": _identity(project)})
    await db.commit()


async def delete_all_versions(db: AsyncSession, project: Project) -> int:
    """Delete EVERY version of a project: rows, local manifest copies and blobs (the project files themselves are
    untouched). Only for the explicit "delete the existing versions" choice; the caller verified the password."""
    from sqlalchemy import delete

    async with project_lock(project.id):
        count = int((await db.execute(select(func.count()).select_from(CodeVersion)
                                      .where(CodeVersion.project_id == project.id))).scalar_one())
        await db.execute(delete(CodeVersion).where(CodeVersion.project_id == project.id))
        await db.commit()
        await asyncio.to_thread(remove_project_data, project.id)
    return count


async def snapshot_unlocked(db: AsyncSession, project: Project, *, label: str, author: str = "user",
                            task_id: int | None = None, force: bool = False,
                            essential: bool = False) -> tuple[CodeVersion | None, bool]:
    """Save the project as a new version (caller holds ``project_lock``). Returns (version, created).
    When nothing changed since the last version that version is returned with ``created=False``. With history
    switched off only ``essential`` safety copies and explicit (``force``) save points are recorded: otherwise
    ``(None, False)``."""
    if not force and not essential and not await _history_on_now(project):
        return None, False
    base = project_root(project.slug)
    scan = await asyncio.to_thread(scan_tree, project.id, base, store=True)
    prev = await latest_version(db, project.id)
    m_hash = manifest_hash(scan.manifest)
    if prev is not None and prev.manifest_hash == m_hash and not force:
        return prev, False
    stamp = datetime.now(UTC).isoformat(timespec="microseconds")
    version_no = (prev.version_no + 1) if prev else 1
    prev_hash = prev.chain_hash if prev else GENESIS
    label = label[:200]
    version = CodeVersion(project_id=project.id, version_no=version_no, label=label, author=author[:16],
                          task_id=task_id, manifest=scan.manifest, skipped=scan.skipped[:2000],
                          manifest_hash=m_hash, prev_hash=prev_hash,
                          chain_hash=chain_hash(prev_hash, version_no, stamp, m_hash, label, author[:16]),
                          stamp=stamp, file_count=len(scan.manifest), total_bytes=scan.total)
    db.add(version)
    await db.flush()
    await asyncio.to_thread(_write_local_copy, version)
    await prune(db, project.id)
    await db.commit()
    return version, True


async def snapshot(db: AsyncSession, project: Project, *, label: str, author: str = "user",
                   task_id: int | None = None, force: bool = False,
                   essential: bool = False) -> tuple[CodeVersion | None, bool]:
    async with project_lock(project.id):
        return await snapshot_unlocked(db, project, label=label, author=author, task_id=task_id, force=force,
                                       essential=essential)


async def prune(db: AsyncSession, project_id: int) -> int:
    """Keep the newest VERSIONS_PER_PROJECT versions; drop older ones and blobs nobody references any more."""
    count = int((await db.execute(select(func.count()).select_from(CodeVersion)
                                  .where(CodeVersion.project_id == project_id))).scalar_one())
    extra = count - L.VERSIONS_PER_PROJECT
    if extra <= 0:
        return 0
    old = (await db.execute(select(CodeVersion).where(CodeVersion.project_id == project_id)
                            .order_by(CodeVersion.version_no).limit(extra))).scalars().all()
    for v in old:
        await db.delete(v)
        _local_copy_path(project_id, v.version_no).unlink(missing_ok=True)
    await db.flush()
    keep: set[str] = set()
    for (manifest,) in (await db.execute(select(CodeVersion.manifest)
                                         .where(CodeVersion.project_id == project_id))).all():
        keep.update(item[0] for item in (manifest or {}).values())
    await asyncio.to_thread(_gc_blobs, project_id, keep)
    return len(old)


def _gc_blobs(project_id: int, keep: set[str]) -> int:
    removed = 0
    root = blobs_dir(project_id)
    if not root.exists():
        return 0
    for sub in root.iterdir():
        if not sub.is_dir():
            continue
        for blob in sub.iterdir():
            if blob.name not in keep:
                blob.unlink(missing_ok=True)
                removed += 1
    return removed


# ------------------------------------------------------------------ verify
def _verify_one(v: CodeVersion, prev: CodeVersion | None, deep: bool) -> list[str]:
    problems: list[str] = []
    tag = f"v{v.version_no}"
    m_hash = manifest_hash(v.manifest or {})
    if m_hash != v.manifest_hash:
        problems.append(f"{tag}: the manifest in the database was changed")
    if chain_hash(v.prev_hash, v.version_no, v.stamp, v.manifest_hash, v.label, v.author) != v.chain_hash:
        problems.append(f"{tag}: chain hash does not match (record edited)")
    if prev is not None and v.prev_hash != prev.chain_hash:
        problems.append(f"{tag}: chain broken (does not follow v{prev.version_no})")
    if prev is None and v.version_no == 1 and v.prev_hash != GENESIS:
        problems.append(f"{tag}: first version does not start the chain")
    local = _local_copy_path(v.project_id, v.version_no)
    try:
        copy = json.loads(local.read_text(encoding="utf-8"))
        if (copy.get("manifest_hash") != v.manifest_hash or copy.get("chain_hash") != v.chain_hash
                or manifest_hash(copy.get("manifest") or {}) != v.manifest_hash or copy.get("stamp") != v.stamp):
            problems.append(f"{tag}: local manifest copy differs from the database (tampered)")
    except (OSError, ValueError):
        problems.append(f"{tag}: local manifest copy is missing or unreadable")
    if deep:
        by_sha: dict[str, list[str]] = {}
        for path, item in (v.manifest or {}).items():
            by_sha.setdefault(item[0], []).append(path)
        for sha, paths in by_sha.items():
            try:
                read_blob(v.project_id, sha)
            except BlobCorrupt as exc:
                problems.append(f"{tag}: {exc} ({', '.join(paths[:3])})")
    return problems


async def verify(db: AsyncSession, project_id: int, *, version_id: int | None = None,
                 deep: bool = True) -> dict[str, Any]:
    """Check hashes, chain links, the local JSON copies and (deep) every blob. Records the result per version."""
    rows = list((await db.execute(select(CodeVersion).where(CodeVersion.project_id == project_id)
                                  .order_by(CodeVersion.version_no))).scalars().all())
    problems: list[str] = []
    checked = 0
    now = datetime.now(UTC)
    prev: CodeVersion | None = None
    for v in rows:
        if version_id is None or v.id == version_id:
            mine = await asyncio.to_thread(_verify_one, v, prev, deep)
            v.verify_ok = not mine
            v.verified_at = now
            problems.extend(mine)
            checked += 1
        prev = v
    await db.commit()
    return {"ok": not problems, "checked": checked, "problems": problems[:200],
            "versions": len(rows), "verified_at": now.isoformat()}


# ------------------------------------------------------------------ diff
def _unified(path: str, a: bytes | None, b: bytes | None) -> str:
    if (a is not None and not is_text_bytes(a)) or (b is not None and not is_text_bytes(b)):
        return f"Binary file {path} {'added' if a is None else 'removed' if b is None else 'changed'}\n"
    a_lines = (a or b"").decode("utf-8").splitlines(keepends=True)
    b_lines = (b or b"").decode("utf-8").splitlines(keepends=True)
    out = "".join(difflib.unified_diff(a_lines, b_lines, fromfile="/dev/null" if a is None else f"a/{path}",
                                       tofile="/dev/null" if b is None else f"b/{path}", n=3))
    if out and not out.endswith("\n"):
        out += "\n"
    return out


def unified_diff(path: str, old: bytes | None, new: bytes | None) -> str:
    """Unified diff of one file (None = the file does not exist on that side)."""
    return _unified(path, old, new)


async def manifest_of(db: AsyncSession, project: Project, version_id: int | None) -> dict[str, Any]:
    if version_id is None:
        scan = await asyncio.to_thread(scan_tree, project.id, project_root(project.slug), store=False)
        return scan.manifest
    v = await db.get(CodeVersion, version_id)
    if v is None or v.project_id != project.id:
        raise LookupError("version not found")
    return v.manifest or {}


async def diff(db: AsyncSession, project: Project, a_id: int | None, b_id: int | None = None, *,
               max_chars: int = 400_000) -> dict[str, Any]:
    """Diff two versions (``b_id=None`` = the current files)."""
    a = await manifest_of(db, project, a_id)
    b = await manifest_of(db, project, b_id)
    base = project_root(project.slug)

    def content(side: dict[str, Any], path: str, current: bool) -> bytes | None:
        if path not in side:
            return None
        if current:
            try:
                return (base / path).read_bytes()
            except OSError:
                return None
        return read_blob(project.id, side[path][0])

    def build() -> dict[str, Any]:
        added = sorted(set(b) - set(a))
        removed = sorted(set(a) - set(b))
        changed = sorted(p for p in set(a) & set(b) if a[p][0] != b[p][0])
        parts: list[str] = []
        size = 0
        truncated = False
        for path in [*changed, *added, *removed]:
            try:
                text = _unified(path, content(a, path, False), content(b, path, b_id is None))
            except BlobCorrupt as exc:
                text = f"!! {path}: {exc}\n"
            if size + len(text) > max_chars:
                truncated = True
                break
            parts.append(text)
            size += len(text)
        return {"added": added, "removed": removed, "changed": changed, "diff": "".join(parts),
                "truncated": truncated}

    return await asyncio.to_thread(build)


# ------------------------------------------------------------------ restore
async def restore_plan(db: AsyncSession, project: Project, version_id: int) -> dict[str, Any]:
    v = await db.get(CodeVersion, version_id)
    if v is None or v.project_id != project.id:
        raise LookupError("version not found")
    current = await manifest_of(db, project, None)
    target = v.manifest or {}
    protected = set(v.skipped or [])
    writes = sorted(p for p, item in target.items() if current.get(p, [None])[0] != item[0])
    deletes = sorted(p for p in current if p not in target and p not in protected)
    return {"version_id": v.id, "version_no": v.version_no, "writes": writes, "deletes": deletes,
            "needs_password": bool(deletes)}


async def restore(db: AsyncSession, project: Project, version_id: int, *, password_verified: bool,
                  author: str = "user", label: str | None = None, task_id: int | None = None,
                  only_paths: set[str] | None = None, allow_deletes: bool = True,
                  locked: bool = False) -> dict[str, Any]:
    """Make the project files equal to version ``version_id``. The current state is saved as a version first.
    ``allow_deletes=False`` only restores changed/missing files (keeps files the version does not know)."""
    if locked:
        return await _restore(db, project, version_id, password_verified=password_verified, author=author,
                              label=label, task_id=task_id, only_paths=only_paths, allow_deletes=allow_deletes)
    async with project_lock(project.id):
        return await _restore(db, project, version_id, password_verified=password_verified, author=author,
                              label=label, task_id=task_id, only_paths=only_paths, allow_deletes=allow_deletes)


async def _restore(db: AsyncSession, project: Project, version_id: int, *, password_verified: bool, author: str,
                   label: str | None, task_id: int | None, only_paths: set[str] | None,
                   allow_deletes: bool) -> dict[str, Any]:
    plan = await restore_plan(db, project, version_id)
    deletes = plan["deletes"] if allow_deletes else []
    writes = plan["writes"]
    if only_paths is not None:
        writes = [p for p in writes if p in only_paths]
        deletes = [p for p in deletes if p in only_paths]
    if deletes and not password_verified:
        raise PasswordRequired(f"Restoring v{plan['version_no']} would remove {len(deletes)} file(s): "
                               "your password is required.")
    v = await db.get(CodeVersion, version_id)
    assert v is not None
    before, _ = await snapshot_unlocked(db, project, label=f"before restoring v{v.version_no}", author="system",
                                        task_id=task_id, essential=True)
    # never delete a file the safety snapshot could not keep (too big / unreadable): it would be lost for good
    unsaved = set(before.skipped or []) if before else set()
    deletes = [p for p in deletes if p not in unsaved]
    changes: list[Change] = []
    for path in writes:
        changes.append(Change(path, await asyncio.to_thread(read_blob, project.id, v.manifest[path][0])))
    changes.extend(Change(path, None) for path in deletes)
    result = await run_uncancellable(apply_changes, project.id, project_root(project.slug), changes,
                                     task_id=task_id, label=f"restore v{v.version_no}")
    after, _ = await snapshot_unlocked(db, project, label=label or f"restored v{v.version_no}", author=author,
                                       task_id=task_id)
    return {"ok": True, "restored_version": v.version_no, "written": result["written"],
            "deleted": result["deleted"], "before_version_id": before.id if before else None,
            "version_id": after.id if after else None}


# ------------------------------------------------------------------ integrity (changes made outside Elvin)
async def integrity(db: AsyncSession, project: Project) -> dict[str, Any]:
    latest = await latest_version(db, project.id)
    folder = project_root(project.slug, create=False)
    if latest is None:
        return {"status": "no_versions", "changed": [], "deleted": [], "added": []}
    if not folder.exists():
        return {"status": "folder_missing", "version_no": latest.version_no, "can_rebuild": True,
                "changed": [], "deleted": sorted(latest.manifest or {}), "added": []}
    if not await history_enabled(db, project):
        # without routine versions the newest one is no longer the project's index: nothing to compare with
        return {"status": "history_off", "version_no": latest.version_no, "changed": [], "deleted": [], "added": []}
    current = await manifest_of(db, project, None)
    known = latest.manifest or {}
    protected = set(latest.skipped or [])
    changed = sorted(p for p in set(known) & set(current) if known[p][0] != current[p][0])
    deleted = sorted(p for p in known if p not in current)
    added = sorted(p for p in current if p not in known and p not in protected)
    status = "ok" if not (changed or deleted or added) else "changed"
    return {"status": status, "version_no": latest.version_no, "version_id": latest.id, "changed": changed,
            "deleted": deleted, "added": added}


async def rebuild_folder(db: AsyncSession, project: Project) -> dict[str, Any]:
    """The project folder was deleted outside the app: rebuild it from the newest version."""
    latest = await latest_version(db, project.id)
    if latest is None:
        raise LookupError("no version to rebuild from")
    async with project_lock(project.id):
        base = project_root(project.slug)  # recreates the (empty) folder
        changes = [Change(p, await asyncio.to_thread(read_blob, project.id, item[0]))
                   for p, item in (latest.manifest or {}).items()]
        result = await run_uncancellable(apply_changes, project.id, base, changes, label="rebuild folder")
    return {"ok": True, "version_no": latest.version_no, "written": len(result["written"])}


def remove_project_data(project_id: int) -> None:
    """Delete every blob/manifest/journal of a project that no longer exists (startup cleanup)."""
    for folder in (blobs_dir(project_id), manifests_dir(project_id)):
        shutil.rmtree(folder, ignore_errors=True)
