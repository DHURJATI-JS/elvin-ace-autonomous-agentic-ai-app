"""Write-ahead journal: every change set is applied all-or-nothing and survives crashes.

Order of operations for one transaction (``data/code/journals/<project_id>/tx-<id>/``):

1. every target path is validated against the project boundary (nothing is touched if one is refused);
2. the pre-image of every touched file is copied into the journal and fsynced;
3. ``journal.json`` (status ``pending``) is written atomically and fsynced - from now on a crash is recoverable;
4. files are written atomically (temp file + fsync + rename) and deletions performed;
5. ``journal.json`` is rewritten with status ``committed`` - the journal is committed LAST - and removed.

An error during step 4 rolls the transaction back at once. If the process dies (power cut, crash, kill) the
journal stays ``pending``; :func:`recover_all` (app start) and :func:`recover_project` (before every apply) put
every pre-image back and delete files the transaction created, so a half-applied step never survives.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.services.code.fsutil import atomic_write, code_data_root, fsync_dir, sha256_bytes
from app.services.code.paths import PathRefused, clean_project_rel, resolve_in

logger = logging.getLogger(__name__)

JOURNAL_NAME = "journal.json"


class JournalError(RuntimeError):
    """The change set could not be applied (it was rolled back; message is safe to show)."""


@dataclass(frozen=True)
class Change:
    path: str  # project-relative
    content: bytes | None  # None = delete

    @property
    def is_delete(self) -> bool:
        return self.content is None


def journals_root() -> Path:
    root = code_data_root() / "journals"
    root.mkdir(parents=True, exist_ok=True)
    return root


def journal_dir(project_id: int) -> Path:
    return journals_root() / str(int(project_id))


def _write_json(path: Path, data: dict[str, Any]) -> None:
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))


def _missing_parents(base: Path, target: Path) -> list[Path]:
    """Folders between ``base`` and ``target`` that do not exist yet (outermost first)."""
    missing: list[Path] = []
    parent = target.parent
    root = base.resolve()
    while parent != root and root in parent.parents and not parent.exists():
        missing.append(parent)
        parent = parent.parent
    return list(reversed(missing))


def apply_changes(project_id: int, base: Path, changes: Sequence[Change], *, task_id: int | None = None,
                  label: str = "") -> dict[str, Any]:
    """Apply ``changes`` inside ``base`` atomically (blocking: run it in a thread). Raises PathRefused or
    JournalError - in both cases nothing was changed."""
    recover_project(project_id)
    base = base.resolve()
    if not changes:
        return {"written": [], "deleted": [], "unchanged": []}
    # 1. validate every path before touching anything; last change for a path wins
    ordered: dict[str, Change] = {}
    for change in changes:
        clean = clean_project_rel(change.path)
        ordered[clean] = Change(clean, change.content)
    targets: list[tuple[Change, Path]] = []
    for clean, change in ordered.items():
        target = resolve_in(base, clean)
        if target.exists() and not target.is_file():
            raise JournalError(f"{clean} is a folder, not a file")
        if change.content is not None:
            for parent in target.parents:
                if parent == base:
                    break
                if parent.exists() and not parent.is_dir():
                    raise JournalError(f"cannot create {clean}: {parent.name} is a file")
        targets.append((change, target))

    tx = journal_dir(project_id) / f"tx-{time.time_ns()}-{secrets.token_hex(3)}"
    tx.mkdir(parents=True, exist_ok=False)
    entries: list[dict[str, Any]] = []
    created_dirs: list[str] = []
    try:
        # 2. pre-images, fsynced
        for i, (change, target) in enumerate(targets):
            pre: dict[str, Any] | None = None
            if target.exists():
                data = target.read_bytes()
                name = f"pre-{i}.bin"
                atomic_write(tx / name, data)
                pre = {"blob": name, "sha256": sha256_bytes(data), "size": len(data)}
            elif change.content is None:
                pass  # deleting a file that does not exist: nothing to remember
            entries.append({"path": change.path, "action": "delete" if change.is_delete else "write", "pre": pre,
                            "new_sha256": None if change.is_delete else sha256_bytes(change.content or b"")})
            if change.content is not None:
                for folder in _missing_parents(base, target):
                    rel = folder.relative_to(base).as_posix()
                    if rel not in created_dirs:
                        created_dirs.append(rel)
        journal = {"version": 1, "status": "pending", "project_id": int(project_id), "base": str(base),
                   "task_id": task_id, "label": label[:200], "created": datetime.now(UTC).isoformat(),
                   "entries": entries, "created_dirs": created_dirs}
        # 3. the journal itself (pending) - durable before the first file is touched
        _write_json(tx / JOURNAL_NAME, journal)
        fsync_dir(tx)
    except BaseException:
        shutil.rmtree(tx, ignore_errors=True)
        raise

    written: list[str] = []
    deleted: list[str] = []
    unchanged: list[str] = []
    try:
        # 4. apply
        for (change, target), entry in zip(targets, entries, strict=True):
            if change.is_delete:
                if target.exists():
                    os.unlink(target)
                    fsync_dir(target.parent)
                    deleted.append(change.path)
                continue
            if entry["pre"] and entry["pre"]["sha256"] == entry["new_sha256"]:
                unchanged.append(change.path)
                continue
            atomic_write(target, change.content or b"")
            written.append(change.path)
        # 5. commit record last, then forget the transaction
        journal["status"] = "committed"
        journal["committed"] = datetime.now(UTC).isoformat()
        _write_json(tx / JOURNAL_NAME, journal)
    except Exception as exc:
        # a normal error (disk full, file locked...): undo right now
        problems = _rollback(tx, base, journal)
        shutil.rmtree(tx, ignore_errors=True)
        logger.warning("journal apply failed for project %s, rolled back: %s", project_id, exc)
        detail = f" (rollback problems: {'; '.join(problems)})" if problems else ""
        raise JournalError(f"could not apply the change set, nothing was kept: {exc}{detail}") from exc
    shutil.rmtree(tx, ignore_errors=True)
    return {"written": written, "deleted": deleted, "unchanged": unchanged}


def _rollback(tx: Path, base: Path, journal: dict[str, Any]) -> list[str]:
    """Put every pre-image back, delete files the transaction created, remove folders it created."""
    problems: list[str] = []
    for entry in reversed(journal.get("entries") or []):
        rel = entry.get("path", "")
        try:
            target = resolve_in(base, rel)
        except PathRefused as exc:
            problems.append(f"{rel}: {exc}")
            continue
        pre = entry.get("pre")
        try:
            if pre:
                data = (tx / pre["blob"]).read_bytes()
                if sha256_bytes(data) != pre.get("sha256"):
                    problems.append(f"{rel}: pre-image damaged")
                    continue
                if not target.exists() or target.read_bytes() != data:
                    atomic_write(target, data)
            elif target.exists() and target.is_file():
                os.unlink(target)
        except OSError as exc:
            problems.append(f"{rel}: {exc}")
    for rel in sorted(journal.get("created_dirs") or [], key=lambda r: r.count("/"), reverse=True):
        folder = base / rel
        try:
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
        except OSError:
            pass
    return problems


def recover_project(project_id: int, *, on_recovered: Callable[[dict[str, Any]], None] | None = None
                    ) -> list[dict[str, Any]]:
    """Roll back every unfinished transaction of one project (idempotent; safe to call any time)."""
    folder = journal_dir(project_id)
    reports: list[dict[str, Any]] = []
    if not folder.exists():
        return reports
    for tx in sorted(p for p in folder.iterdir() if p.is_dir() and p.name.startswith("tx-")):
        path = tx / JOURNAL_NAME
        try:
            journal = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # the journal itself was never completed: no file had been touched yet
            shutil.rmtree(tx, ignore_errors=True)
            continue
        if journal.get("status") == "committed":
            shutil.rmtree(tx, ignore_errors=True)
            continue
        base = Path(journal.get("base", ""))
        report = {"project_id": project_id, "task_id": journal.get("task_id"), "label": journal.get("label", ""),
                  "entries": len(journal.get("entries") or []), "problems": []}
        if not base.is_dir():
            report["problems"].append("project folder no longer exists")
        else:
            report["problems"] = _rollback(tx, base, journal)
        logger.warning("journal: rolled back an unfinished change set of project %s (%s)", project_id,
                       journal.get("label", ""))
        shutil.rmtree(tx, ignore_errors=True)
        reports.append(report)
        if on_recovered:
            on_recovered(report)
    return reports


def recover_all() -> list[dict[str, Any]]:
    """App start: roll back every half-applied change set of every project."""
    reports: list[dict[str, Any]] = []
    root = journals_root()
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        if folder.name.isdigit():
            reports.extend(recover_project(int(folder.name)))
    return reports


def pending_transactions(project_id: int) -> int:
    folder = journal_dir(project_id)
    return sum(1 for p in folder.iterdir() if p.is_dir()) if folder.exists() else 0
