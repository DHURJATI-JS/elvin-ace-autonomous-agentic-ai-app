"""Skills engine: startup sync, the validation pipeline, install/import, runtime load/unload, delete, re-trust,
the periodic integrity sweep, the approval executors and the ``skills`` terminal command.

Trust model
* **Built-in** skills (``skills/builtin/*.md``, permanent) are pinned in ``app/skills/builtin.lock.json`` (name ->
  SHA-256 of the files shipped with this app version, written by ``scripts/lock_builtin_skills.py``). A file is
  trusted automatically only when it matches the lock; an app update ships a new file and a new lock together. A
  file dropped into the folder by hand, or a built-in edited outside the app, is "tampered" (shown on the Skills
  page with a security notification, never loaded) until the user reviews it and re-trusts it: password approval,
  ClamAV scan and every check again.
* **Custom** skills (``skills/custom/<name>.md``) become valid ONLY through the app: uploaded on the Skills page,
  created by the AI (after the user approves the test report) or imported with "Verify & import". Each path runs
  the same pipeline: ClamAV scan (fail closed) -> every integrity check -> dry-run tests -> only then the checksum is
  stored and the skill can load. Files dropped into ``skills/custom`` by hand have no database record: they are
  "untrusted" and never load.
* Every load re-hashes the file; a checksum mismatch marks the skill "tampered" and it is never loaded. A background
  sweep re-hashes loaded skills every few minutes and unloads any that changed on disk.

Every skill has a README.md in its own folder (``skills/custom/<name>/README.md``, app/skills/readme.py): uploaded
with the skill, written by the AI with it, or written from the skill file. It is documentation: never loaded, never
part of the checksum, and a missing one is a warning. A second skill of the same kind is refused
(app/skills/duplicates.py); :func:`export_package` makes the standalone package of a skill (app/skills/package.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import tempfile
import weakref
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import regex
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import env, get_settings
from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.skills import Skill
from app.services import clamav as clamav_service
from app.services import vectors
from app.services.activity import log_activity
from app.services.approvals import approval_executor, create_approval
from app.services.notifications import audit, notify
from app.services.queue import JobContext, enqueue, job_handler
from app.services.realtime import sync
from app.services.startup import on_startup
from app.services.startup import spawn as spawn_service
from app.skills import duplicates, integrity, registry
from app.skills import package as packages
from app.skills import readme as readmes
from app.skills import schema as S
from app.skills.integrity import Check, Report

logger = logging.getLogger(__name__)

__all__ = ["SkillError", "check_candidate", "delete_custom", "export_package", "import_file", "install",
           "integrity_sweep", "load_skill", "propose_skill", "read_capped", "readme_info", "record_usage",
           "retrust_builtin", "runtime_skill", "skill_dict", "start_readme", "startup_sync", "terminal_command",
           "unload_skill", "untrusted_files", "verify_skill"]

SWEEP_S = env("SKILLS_SWEEP_S", 300, int)
RUNTIME_LOCK_WAIT_S = 5.0
STATUSES = ("loaded", "unloaded", "invalid", "tampered", "pending")
KEPT_CHECKS = ("provenance", "clamav", "install_rules")
_FILENAME_IMPORT = regex.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.md$")
_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


class SkillError(RuntimeError):
    """A skill operation was refused; the message is safe to show to the user."""


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = _LOCKS[loop] = asyncio.Lock()
    return lock


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime | None) -> str | None:
    """ISO 8601 with an explicit UTC offset (SQLite returns naive datetimes)."""
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


# --------------------------------------------------------------------------- paths & files
def skills_root() -> Path:
    return Path(get_settings().SKILLS_DIR)


def builtin_dir() -> Path:
    return skills_root() / "builtin"


def custom_dir() -> Path:
    return skills_root() / "custom"


def rel_path(path: Path) -> str:
    return path.resolve().relative_to(skills_root().resolve()).as_posix()


def abs_path(rel: str) -> Path:
    root = skills_root().resolve()
    path = (root / rel).resolve()
    if root not in path.parents:
        raise ValueError("path outside the skills folder")
    return path


def read_capped(path: Path) -> bytes:
    """Read at most MAX+1 bytes: an oversized file fails the size check without being loaded into memory."""
    with path.open("rb") as fh:
        return fh.read(S.MAX_FILE_BYTES + 1)


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".incoming-", suffix=".partial", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def ensure_dirs() -> None:
    for folder in (builtin_dir(), custom_dir()):
        folder.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------- README.md of a skill
def _read_readme(skill_file: Path) -> str | None:
    """The skill's README as text; None when there is none (or it is not readable text inside the skills folder)."""
    path = readmes.readme_path(skill_file)
    try:
        abs_path(path.resolve().relative_to(skills_root().resolve()).as_posix())  # never through a link to elsewhere
        with path.open("rb") as fh:
            return fh.read(readmes.max_bytes() + 1).decode("utf-8-sig")
    except (OSError, ValueError):
        return None


def _write_readme(skill_file: Path, text: str) -> bool:
    path = readmes.readme_path(skill_file)
    try:
        if path.parent.resolve().parent != skill_file.parent.resolve():
            raise OSError("the README folder is a link to another place")
        _write_atomic(path, text.encode("utf-8"))
    except OSError as exc:
        logger.warning("README of skill %s not written: %s", skill_file.stem, exc)
        return False
    return True


def _remove_readme(skill_file: Path) -> None:
    folder = readmes.readme_path(skill_file).parent
    with contextlib.suppress(OSError):
        readmes.readme_path(skill_file).unlink(missing_ok=True)
        folder.rmdir()  # only when nothing else is in it


def _readme_check(skill_file: Path, manifest: dict[str, Any]) -> Check:
    """A warning when a skill has no README, or one that breaks the rules. It never stops a skill from loading."""
    text = _read_readme(skill_file)
    if text is None:
        return Check("readme", readmes.CHECK_LABEL, False, severity="warn", extra={"by": None},
                     detail=f"{skill_file.stem}/{readmes.README_NAME} is missing")
    broken = readmes.problems(text, manifest)
    return Check("readme", readmes.CHECK_LABEL, not broken, severity="warn", detail="; ".join(broken)[:600],
                 extra={"by": readmes.generated_by(text)})


# --------------------------------------------------------------------------- serialisation
#: SHA-256 pins of the built-in skills shipped with this app version (see the module docstring).
BUILTIN_LOCK = Path(__file__).with_name("builtin.lock.json")
UNKNOWN_BUILTIN_ERROR = ("This file is not one of the built-in skills shipped with Elvin Ace (it was added or "
                         "changed outside the app). It will not load until you review it and choose 'Re-trust' "
                         "(password, virus scan and every check again).")


def shipped_builtins() -> dict[str, str]:
    """``name -> SHA-256`` of the built-in skills shipped with this app version (``builtin.lock.json``)."""
    try:
        data = json.loads(BUILTIN_LOCK.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.error("cannot read %s (%s): no built-in skill is trusted automatically", BUILTIN_LOCK.name, exc)
        return {}
    skills = data.get("skills") if isinstance(data, dict) else None
    return {str(k): str(v.get("sha256") or "") for k, v in (skills or {}).items() if isinstance(v, dict)}


def _builtin_trusted(row: Skill | None, name: str, checksum: str, lock: dict[str, str]) -> bool:
    """A built-in file may load: it is the shipped version, or the user re-trusted exactly this content."""
    if lock.get(name) == checksum:
        return True
    return row is not None and row.checksum == checksum and source_of(row) == "retrusted"


def _provenance(source: str, note: str = "") -> dict[str, Any]:
    labels = {
        "builtin": "Shipped with the app (built-in, permanent); checksum pinned in builtin.lock.json",
        "retrusted": "Built-in folder file you reviewed and re-trusted (password approval, virus scan, every check)",
        "unknown": "Found in skills/builtin but not part of the shipped built-in set - not trusted",
        "upload": "Uploaded through the Skills page and verified",
        "ai": "Created by the AI in the app; you approved its test report",
        "import": "Imported from skills/custom with 'Verify & import' (full pipeline)",
    }
    detail = labels.get(source, source) + (f" - {note}" if note else "")
    return Check("provenance", "Provenance", True, severity="info", detail=detail,
                 extra={"source": source, "at": _now().isoformat()}).to_dict()


def _merge_checks(previous: list[dict[str, Any]] | None, report: Report) -> list[dict[str, Any]]:
    kept = [c for c in (previous or []) if c.get("id") in KEPT_CHECKS]
    fresh = [c.to_dict() for c in report.checks if c.id not in KEPT_CHECKS]
    return kept + fresh


def source_of(row: Skill) -> str:
    for c in row.checks or []:
        if c.get("id") == "provenance":
            return str(c.get("source") or "unknown")
    return "builtin" if row.builtin else "unknown"


def embed_text(manifest: dict[str, Any]) -> str:
    triggers = manifest.get("triggers") or {}
    examples = "; ".join(str(e.get("prompt", "")) for e in manifest.get("examples") or [])
    return (f"{manifest.get('title', '')}. {manifest.get('summary', '')}\n{manifest.get('description', '')}\n"
            f"Keywords: {', '.join(triggers.get('keywords') or [])}\n"
            f"Intents: {', '.join(triggers.get('intents') or [])}\nExamples: {examples}")[:6000]


def skill_text(row: Skill) -> str:
    """Searchable text of a skill (from the stored, verified manifest - never the file)."""
    m = row.manifest or {}
    return embed_text(m) if m else f"{row.title} {row.name}"


def skill_dict(row: Skill, *, detail: bool = False) -> dict[str, Any]:
    m = row.manifest or {}
    checks = row.checks or []
    failed = [c for c in checks if not c.get("ok") and c.get("severity") == "error"]
    warned = [c for c in checks if not c.get("ok") and c.get("severity") == "warn"]
    handler_declared = m.get("handler")
    out: dict[str, Any] = {
        "id": row.id, "name": row.name, "version": row.version, "title": row.title, "category": row.category,
        "builtin": row.builtin, "permanent": bool(row.builtin or m.get("permanent")), "status": row.status,
        "enabled": row.enabled, "checksum": row.checksum, "checksum_short": (row.checksum or "")[:12],
        "summary": m.get("summary", ""), "risk": (m.get("safety") or {}).get("risk"),
        "network": (m.get("safety") or {}).get("network"), "tools": m.get("tools") or [],
        "usage_count": row.usage_count, "success_count": row.success_count,
        "success_rate": round(row.success_count / row.usage_count, 3) if row.usage_count else None,
        "last_used_at": _iso(row.last_used_at),
        "last_verified_at": _iso(row.last_verified_at),
        "verify_error": row.verify_error, "checks_total": len(checks), "checks_failed": len(failed),
        "checks_warned": len(warned), "source": source_of(row), "in_memory": registry.get_loaded(row.name) is not None,
        "handler": {"declared": handler_declared,
                    "registered": bool(handler_declared and registry.get_handler(row.name))},
        "disclaimer": m.get("disclaimer", ""),
        "readme": next(({"ok": bool(c.get("ok")), "by": c.get("by")} for c in checks if c.get("id") == "readme"), None),
        "updated_at": _iso(getattr(row, "updated_at", None)),
    }
    if detail:
        out["manifest"] = m
        out["checks"] = checks
        out["path"] = row.path
        out["body"] = _body_for(row)
        out["readme"] = readme_info(row)
    return out


def readme_info(row: Skill) -> dict[str, Any]:
    """The README shown on the Skills page: its Markdown, who wrote it ("author", "ai" or "template") and what is
    wrong with it, if anything."""
    path = f"{row.path.removesuffix('.md')}/{readmes.README_NAME}"
    try:
        text = _read_readme(abs_path(row.path))
    except ValueError:
        text = None
    if text is None:
        return {"exists": False, "markdown": None, "by": None, "problems": [], "path": path}
    return {"exists": True, "markdown": text, "by": readmes.generated_by(text), "path": path,
            "problems": readmes.problems(text, row.manifest or {})}


def _body_for(row: Skill) -> str | None:
    loaded = registry.get_loaded(row.name)
    if loaded is not None:
        return loaded.body
    try:
        data = read_capped(abs_path(row.path))
    except (OSError, ValueError):
        return None
    if integrity.sha256(data) != row.checksum:
        return None  # never show content that does not match the verified checksum
    try:
        return S.split_front_matter(data.decode("utf-8"))[1]
    except (UnicodeDecodeError, ValueError):
        return None


async def _get(db: AsyncSession, name: str) -> Skill | None:
    return (await db.execute(select(Skill).where(Skill.name == name))).scalar_one_or_none()


def _activate(row: Skill, report: Report) -> registry.LoadedSkill:
    skill = registry.LoadedSkill.build(manifest=report.manifest or {}, body=report.body, checksum=row.checksum,
                                       path=row.path)
    registry.register_loaded(skill)
    return skill


EMBED_TIMEOUT_S = 120.0  # background only: the embedder may need seconds per text when the GPU is handed over


async def embed_skill(name: str, checksum: str | None = None) -> bool:
    """Embed one skill's manifest text (background work: no DB session is open while the embedder runs).
    Skipped when the skill changed meanwhile (checksum differs)."""
    async with get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None or not row.manifest:
            return False
        manifest, current = row.manifest, row.checksum
    if checksum and checksum != current:
        return False
    try:
        vec = await asyncio.wait_for(vectors.embed_document(embed_text(manifest), title=name), EMBED_TIMEOUT_S)
    except TimeoutError:
        logger.info("embedding skill %s timed out - it stays searchable lexically", name)
        return False
    if vec is None:
        return False
    async with get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None or row.checksum != current:
            return False
        row.embedding = vec
        await db.commit()
    return True


def _embed_later(name: str, checksum: str | None) -> None:
    from app.services.bg import spawn as bg_spawn

    bg_spawn(embed_skill(name, checksum), f"skill-embed-{name}")


# --------------------------------------------------------------------------- verification of registered skills
async def _reverify_row(row: Skill, *, load: bool) -> Report | None:
    """Re-hash + re-check a registered skill file and set its status. Never loads a tampered/invalid file."""
    try:
        path = abs_path(row.path)
    except ValueError:
        path = None
    if path is None or not path.is_file():
        registry.unregister_loaded(row.name)
        row.status = "invalid"
        row.verify_error = "The skill file is missing."
        row.last_verified_at = _now()
        return None
    data = read_capped(path)
    checksum = integrity.sha256(data)
    if checksum != row.checksum:
        registry.unregister_loaded(row.name)
        row.status = "tampered"
        row.verify_error = ("The file no longer matches its stored SHA-256 checksum - it was changed outside the "
                            "app and will not load. " + ("Use 'Re-trust' after reviewing it." if row.builtin else
                                                          "Re-import it with 'Verify & import' to validate it again."))
        row.last_verified_at = _now()
        return None
    if row.builtin and not _builtin_trusted(row, row.name, checksum, shipped_builtins()):
        registry.unregister_loaded(row.name)
        row.status = "tampered"
        row.verify_error = UNKNOWN_BUILTIN_ERROR
        row.last_verified_at = _now()
        return None
    report = await asyncio.to_thread(integrity.verify, data, filename=path.name, builtin=row.builtin)
    if report.ok:
        report.add(_readme_check(path, report.manifest or {}))
    row.checks = _merge_checks(row.checks, report)
    row.last_verified_at = _now()
    if not report.ok:
        registry.unregister_loaded(row.name)
        row.status = "invalid"
        row.verify_error = "; ".join(f"{c.label}: {c.detail}" for c in report.errors())[:2000]
        return report
    row.manifest = report.manifest
    row.verify_error = None
    if load and row.enabled:
        _activate(row, report)
        row.status = "loaded"
    else:
        registry.unregister_loaded(row.name)
        row.status = "unloaded"
    return report


async def _sync_builtin(stats: dict[str, int], *, load: bool) -> list[str]:
    files = readmes.skill_files(builtin_dir())
    to_embed: list[str] = []
    notes: list[tuple[str, str]] = []  # (level, message) - logged after commit (one writer at a time on SQLite)
    blocked: list[str] = []  # unknown or changed built-in files: one security notification after commit
    lock = shipped_builtins()
    async with get_sessionmaker()() as db:
        rows = {r.path: r for r in (await db.execute(select(Skill).where(Skill.builtin.is_(True)))).scalars()}
        for path in files:
            data = read_capped(path)
            rel = rel_path(path)
            report = await asyncio.to_thread(integrity.verify, data, filename=path.name, builtin=True)
            manifest = report.manifest if isinstance(report.manifest, dict) else {}
            if report.ok:
                report.add(_readme_check(path, manifest))
            row = rows.pop(rel, None)
            name = path.stem[:64]
            if row is None and not _builtin_trusted(None, name, report.checksum, lock):
                if await _get(db, name) is not None:
                    notes.append(("error", f"Skill file '{path.name}' in skills/builtin ignored: the name is taken"))
                    stats["invalid"] += 1
                    continue
                # Not shipped with the app: registered so it shows up on the Skills page, but never loaded.
                db.add(Skill(name=name, version=str(manifest.get("version", "0.0.0"))[:32],
                             title=str(manifest.get("title", path.stem))[:200],
                             category=str(manifest.get("category", "meta"))[:32], builtin=True, path=rel,
                             checksum=report.checksum, status="tampered", enabled=True, manifest=manifest,
                             checks=[_provenance("unknown"), *(c.to_dict() for c in report.checks)],
                             verify_error=UNKNOWN_BUILTIN_ERROR, last_verified_at=_now()))
                stats["tampered"] += 1
                blocked.append(path.name)
                notes.append(("error", f"Skill file '{path.name}' appeared in skills/builtin but is not part of the "
                                       "shipped built-in set - not loaded"))
                continue
            if row is not None and row.checksum == report.checksum and \
                    not _builtin_trusted(row, name, report.checksum, lock):
                # Recorded earlier but not (or no longer) the shipped version, and never re-trusted by the user.
                registry.unregister_loaded(row.name)
                if row.status != "tampered":
                    blocked.append(path.name)
                    notes.append(("error", f"Built-in skill '{row.name}' does not match the shipped version - "
                                           "marked tampered"))
                row.status = "tampered"
                row.verify_error = UNKNOWN_BUILTIN_ERROR
                row.last_verified_at = _now()
                stats["tampered"] += 1
                continue
            if row is None:
                clash = await _get(db, name)
                if clash is not None:
                    logger.error("built-in skill %s clashes with a custom skill of the same name", path.stem)
                    notes.append(("error", f"Built-in skill '{path.stem}' not registered: a custom skill already uses "
                                           "that name"))
                    stats["invalid"] += 1
                    continue
                row = Skill(name=name, version=str(manifest.get("version", "0.0.0"))[:32],
                            title=str(manifest.get("title", path.stem))[:200],
                            category=str(manifest.get("category", "meta"))[:32], builtin=True, path=rel,
                            checksum=report.checksum, status="unloaded", enabled=True, manifest=manifest,
                            checks=[_provenance("builtin")])
                db.add(row)
                notes.append(("info", f"New built-in skill '{row.name}' - checksum recorded ({report.checksum[:12]}…)"))
            elif row.checksum != report.checksum:
                if report.ok and lock.get(name) == report.checksum:  # an app update: new file + new lock entry
                    old = row.version
                    row.checksum = report.checksum
                    row.checks = [_provenance("builtin", f"updated from v{old} to v{manifest['version']}")]
                    notes.append(("info", f"Built-in skill '{row.name}' updated v{old} → v{manifest['version']}"))
                    to_embed.append(row.name)
                else:
                    registry.unregister_loaded(row.name)
                    if row.status != "tampered":
                        blocked.append(path.name)
                    row.status = "tampered"
                    row.checks = _merge_checks(row.checks, report)
                    row.verify_error = ("The built-in skill file changed since its checksum was recorded and is not "
                                        "the version shipped with the app. It will not load until you review it "
                                        "and choose 'Re-trust'.")
                    row.last_verified_at = _now()
                    stats["tampered"] += 1
                    notes.append(("error", f"Built-in skill '{row.name}' was modified on disk - marked tampered"))
                    continue
            row.checks = _merge_checks(row.checks, report)
            row.last_verified_at = _now()
            stats["builtin"] += 1
            if report.ok:
                row.version = manifest["version"][:32]
                row.title = manifest["title"][:200]
                row.category = manifest["category"][:32]
                row.manifest = manifest
                row.verify_error = None
                if load and row.enabled:
                    _activate(row, report)
                    row.status = "loaded"
                    stats["loaded"] += 1
                else:
                    registry.unregister_loaded(row.name)
                    row.status = "unloaded"
            else:
                registry.unregister_loaded(row.name)
                row.status = "invalid"
                row.verify_error = "; ".join(f"{c.label}: {c.detail}" for c in report.errors())[:2000]
                stats["invalid"] += 1
        for row in rows.values():  # built-in rows whose file disappeared
            registry.unregister_loaded(row.name)
            row.status = "invalid"
            row.verify_error = "The built-in skill file is missing."
            stats["invalid"] += 1
        await db.commit()
    for level, message in notes:
        await log_activity(message, level=level, source="skills")
    if blocked:
        await notify("Skill file blocked", f"{', '.join(blocked[:5])}{'…' if len(blocked) > 5 else ''} in "
                     "skills/builtin is not part of the built-in skills shipped with Elvin Ace, so it was not "
                     "loaded. Review it on the Skills page.", level="warn", kind="security", link="/skills")
    return to_embed


async def _verify_custom(stats: dict[str, int], *, load: bool) -> None:
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(Skill).where(Skill.builtin.is_(False)))).scalars().all()
        for row in rows:
            if row.status == "pending":
                continue
            file = custom_dir() / f"{row.name}.md"
            if row.status != "invalid" and row.manifest and file.is_file() and not readmes.readme_path(file).exists():
                _write_readme(file, readmes.render(row.manifest))  # skills made before every skill had a README
            await _reverify_row(row, load=load)
            stats["custom"] += 1
            if row.status == "loaded":
                stats["loaded"] += 1
            elif row.status == "tampered":
                stats["tampered"] += 1
            elif row.status == "invalid":
                stats["invalid"] += 1
        await db.commit()


async def _embed_missing(force: list[str] | None = None) -> int:
    async with get_sessionmaker()() as db:
        valid = [(n, c) for n, c in (await db.execute(
            select(Skill.name, Skill.checksum).where(Skill.status.in_(("loaded", "unloaded"))))).all()]
        missing = set((await db.execute(select(Skill.name).where(Skill.embedding.is_(None)))).scalars())
    n = 0
    for name, checksum in valid:
        if name in missing or (force and name in force):
            n += 1 if await embed_skill(name, checksum) else 0
    return n


async def startup_sync(*, load: bool = True) -> dict[str, int]:
    """Sync built-in files, verify custom skills, load enabled ones (app startup; also callable from tests)."""
    ensure_dirs()
    stats = {"builtin": 0, "custom": 0, "loaded": 0, "invalid": 0, "tampered": 0, "untrusted": 0}
    async with _lock():
        to_embed = await _sync_builtin(stats, load=load)
        await _verify_custom(stats, load=load)
    with contextlib.suppress(Exception):
        await _embed_missing(force=to_embed)
    stats["untrusted"] = len(await untrusted_files())
    await sync(None, "skill", "bulk", None, stats)
    return stats


async def verify_skill(name: str) -> dict[str, Any]:
    """Re-run every check on a registered skill (keeps it loaded if it still passes)."""
    async with _lock(), get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None:
            raise LookupError(f"no skill named {name}")
        was_loaded = registry.get_loaded(name) is not None or row.status == "loaded"
        # A tampered file stays tampered unless its bytes were restored to the verified checksum.
        report = await _reverify_row(row, load=was_loaded)
        await db.commit()
        data = skill_dict(row, detail=True)
    await sync(None, "skill", "update", name, skill_dict_light(data))
    return {"skill": data, "ok": data["status"] in ("loaded", "unloaded"),
            "report": report.to_dict() if report else None}


def skill_dict_light(data: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in data.items() if k not in ("manifest", "checks", "body")}
    if "markdown" in (out.get("readme") or {}):  # events carry the README's state, not its text
        out["readme"] = {"ok": out["readme"]["exists"] and not out["readme"]["problems"], "by": out["readme"]["by"]}
    return out


# --------------------------------------------------------------------------- the validation pipeline (custom skills)
async def _scan(data: bytes) -> Check:
    label = "ClamAV virus scan"
    try:
        result = await clamav_service.get_clamav().scan_bytes(data)
    except clamav_service.ClamAVUnavailable as exc:
        return Check("clamav", label, False, detail=f"scanner unreachable - refused (fail closed): {exc}"[:300])
    except clamav_service.ClamAVError as exc:
        return Check("clamav", label, False, detail=f"scan error - refused: {exc}"[:300])
    except OSError as exc:
        return Check("clamav", label, False, detail=f"scanner unreachable - refused (fail closed): {exc}"[:300])
    if result.infected:
        return Check("clamav", label, False, detail=f"infected: {result.signature}")
    return Check("clamav", label, True, detail="clean", extra={"at": _now().isoformat()})


async def check_candidate(data: bytes, *, filename: str) -> Report:
    """ClamAV scan + every integrity check + dry-run tests. Writes nothing."""
    scan = await _scan(data)
    report = await asyncio.to_thread(integrity.verify, data, filename=filename, builtin=False)
    report.checks.insert(0, scan)
    if report.ok:
        report.add(_feature_check(report.manifest or {}))
    return report


def _feature_check(manifest: dict[str, Any]) -> Check:
    """A warning that names what this Elvin Ace lacks for the skill (an optional model that is not installed...)."""
    from app.services.model_manager import get_manager
    from app.skills.tools import available

    status = get_manager().feature_status()
    lacking = {f: status[f]["reason"] for f in manifest["compatibility"]["requires_features"]
               if f in status and not status[f]["available"]}
    missing = [f"{feature} ({why or 'not installed'})" for feature, why in lacking.items()]
    for tool in manifest["tools"]:
        ok, why = available(tool)
        if not ok and not any(why == w for w in lacking.values()):
            missing.append(f"{tool} ({why})")
    return Check("features", "Everything the skill needs is set up here", not missing, severity="warn",
                 detail="not available in this Elvin Ace: " + "; ".join(missing)[:500] + " - the skill installs, but "
                        "those steps report that they are unavailable until it is set up" if missing else "")


async def _purpose_vector(report: Report) -> list[float] | None:
    """The new skill's embedding for the duplicate check (None: the embedder did not answer in time, the words decide).
    Call it before a database session is open: the embedder may need a few seconds."""
    if not report.ok or not report.manifest:
        return None
    return await vectors.embed_document_bounded(embed_text(report.manifest), title=report.name)


async def _duplicate_check(db: AsyncSession, report: Report, existing: Skill | None,
                           vec: list[float] | None) -> Check:
    """Refuses a second skill of the same kind (same name or alias, or the same purpose) and names the first one.
    ``existing``: the row that has the new skill's name. A built-in one always refuses it, whatever its state."""
    manifest = report.manifest or {}
    if existing is not None and existing.builtin:
        found = duplicates.Match(existing.name, existing.title, existing.version, True, "name")
    else:
        rows = [r for r in (await db.execute(select(Skill).order_by(Skill.builtin.desc(), Skill.name))).scalars()
                if r.manifest and source_of(r) != "unknown" and r.name != manifest.get("name")]
        near = {r.name: score for r, score in await vectors.nearest(db, Skill, vec, k=500)} if vec is not None else {}
        found = await asyncio.to_thread(duplicates.find, manifest, [r.manifest for r in rows],
                                        [near.get(r.name) for r in rows])
    label = "Not a second skill of the same kind"
    if found is None:
        return Check("duplicate", label, True)
    if found.builtin:
        detail = (f"Elvin Ace already has this kind of skill: the built-in “{found.title}” ({found.name}) - "
                  f"{found.reason()}. Built-in skills cannot be replaced or added twice: use that one, or give your "
                  "skill a different job.")
    else:
        detail = (f"You already have this kind of skill: “{found.title}” ({found.name} v{found.version}) - "
                  f"{found.reason()}. Update that skill instead of adding a second one.")
    return Check("duplicate", label, False, detail=detail, extra={
        "duplicate_of": found.name, "duplicate_title": found.title, "duplicate_version": found.version,
        "duplicate_builtin": found.builtin})


def _duplicate_of(report: Report) -> Check | None:
    return next((c for c in report.checks if c.id == "duplicate" and not c.ok), None)


def as_update(data: bytes, row: Skill) -> tuple[bytes, str]:
    """``(skill file, file name)`` of the same skill as the next version of an installed custom skill: that skill's
    name, and a version above its current one."""
    try:
        json_text, body = S.split_front_matter(data.decode("utf-8"))
        manifest = integrity.strict_json(json_text)
        manifest["name"] = row.name
        if not S.version_greater(str(manifest.get("version")), row.version):
            manifest["version"] = S.next_version(row.version)
    except (ValueError, TypeError) as exc:
        raise SkillError(f"the skill file cannot be read: {exc}"[:300]) from exc
    return S.render_skill_markdown(manifest, body).encode("utf-8"), f"{row.name}.md"


async def _choose_readme(report: Report, given: bytes | None, *, source: str) -> tuple[str, list[Check]]:
    """The README a new skill gets and its checks: the one that came with it (scanned, and it must follow the rules),
    else the author's one already on disk if it still fits, else one written from the skill file."""
    manifest = report.manifest or {}
    if given is None:
        old = _read_readme(custom_dir() / f"{manifest['name']}.md")
        if old is not None and readmes.generated_by(old) == "author":
            kept = readmes.sync_version(old, manifest["version"])
            broken = readmes.problems(kept, manifest)
            if not broken:
                return kept, [Check("readme", readmes.CHECK_LABEL, True, severity="warn", extra={"by": "author"})]
            if source == "import":  # the only copy may be this file: the owner decides, it is never overwritten
                return "", [Check("readme", readmes.CHECK_LABEL, False, extra={"by": "author"}, detail=(
                    f"skills/custom/{manifest['name']}/{readmes.README_NAME}: {'; '.join(broken)[:500]} - fix it, or "
                    "delete it and one is written for you"))]
        return readmes.render(manifest, report=report), [Check(
            "readme", readmes.CHECK_LABEL, True, severity="warn", extra={"by": "template"},
            detail="none came with the skill: written from the skill file")]
    scan = await _scan(given)
    scan.id, scan.label = "readme_clamav", "ClamAV virus scan of README.md"
    broken = readmes.problems(given, manifest)
    if broken and source == "ai":
        return readmes.render(manifest, report=report), [scan, Check(
            "readme", readmes.CHECK_LABEL, True, severity="warn", extra={"by": "template"},
            detail="the AI's text broke a rule: written from the skill file")]
    text = given.decode("utf-8-sig", "replace").replace("\r\n", "\n")
    return text, [scan, Check("readme", readmes.CHECK_LABEL, not broken, detail="; ".join(broken)[:900],
                              extra={"by": readmes.generated_by(text)})]


async def _install_rules(db: AsyncSession, report: Report, *, source: str,
                         vec: list[float] | None) -> Skill | None:
    """Name/version/count rules for installing a custom skill, and no second skill of the same kind. Returns the
    existing row (if replacing)."""
    name = report.name
    if not name:
        return None
    existing = await _get(db, name)
    problems = []
    if readmes.is_readme(f"{name}.md"):
        problems.append(f"'{name}' is reserved for documentation")
    if existing is not None and not existing.builtin and source != "import" and existing.status != "tampered":
        new_version = str((report.manifest or {}).get("version", ""))
        if not S.version_greater(new_version, existing.version):
            problems.append(f"a skill named '{name}' (v{existing.version}) is already installed - raise the version "
                            "to update it")
    if existing is None:
        count = int((await db.execute(select(func.count()).select_from(Skill)
                                      .where(Skill.builtin.is_(False)))).scalar_one())
        if count >= LIMITS["custom_skills"]:
            problems.append(f"limit reached: at most {LIMITS['custom_skills']} custom skills")
    report.add(Check("install_rules", "Name, version and count rules", not problems, detail="; ".join(problems)))
    if report.ok:
        report.add(await _duplicate_check(db, report, existing, vec))
    return existing


async def install(data: bytes, *, filename: str, source: str, load: bool = True, actor: str = "user",
                  readme: bytes | None = None, checks: Sequence[Check] = (),
                  update_of: str = "") -> tuple[Report, Skill | None]:
    """Run the full pipeline and, only if everything passes, store the file + checksum and (optionally) load it.
    ``readme``: the README.md that came with the skill (without one it is written from the skill file). ``checks``:
    results of earlier checks for the report (the package's SHA-256). ``update_of``: install it as the next version of
    this custom skill instead of as a new one."""
    if source not in ("upload", "ai", "import"):
        raise ValueError("source must be upload, ai or import")
    ensure_dirs()
    async with _lock():
        if update_of:
            async with get_sessionmaker()() as db:
                old = await _get(db, update_of)
            if old is None or old.builtin:
                raise SkillError(f"'{update_of}' is not a custom skill you can update")
            data, filename = as_update(data, old)
        report = await check_candidate(data, filename=filename)
        report.checks[1:1] = checks
        readme_text = ""
        if report.ok:
            if readme is not None and update_of:
                version = str((report.manifest or {})["version"])
                readme = readmes.sync_version(readme.decode("utf-8-sig", "replace"), version).encode("utf-8")
            readme_text, readme_checks = await _choose_readme(report, readme, source=source)
            report.checks += readme_checks
        vec = await _purpose_vector(report)
        async with get_sessionmaker()() as db:
            existing = await _install_rules(db, report, source=source, vec=vec)
            refused = not report.ok
        if refused:
            await log_activity(f"Skill '{report.name or filename}' refused: "
                               + "; ".join(c.label for c in report.errors())[:300], level="warn", source="skills")
            return report, None
        async with get_sessionmaker()() as db:
            if existing is not None:
                existing = await _get(db, existing.name)
            manifest = report.manifest or {}
            name = manifest["name"]
            target = custom_dir() / f"{name}.md"
            current = read_capped(target) if target.is_file() else None
            if current != data:
                await asyncio.to_thread(_write_atomic, target, data)
            if integrity.sha256(read_capped(target)) != report.checksum:  # TOCTOU guard: disk must hold verified bytes
                report.add(Check("write", "Stored file matches the verified bytes", False,
                                 detail="the file changed while it was being installed"))
                return report, None
            created = existing is None
            row = existing or Skill(name=name, builtin=False)
            if created:
                db.add(row)
            row.version = manifest["version"][:32]
            row.title = manifest["title"][:200]
            row.category = manifest["category"][:32]
            row.builtin = False
            row.path = rel_path(target)
            row.checksum = report.checksum
            row.manifest = manifest
            row.checks = [_provenance(source)] + [c.to_dict() for c in report.checks]
            row.verify_error = None
            row.last_verified_at = _now()
            row.enabled = load
            row.status = "unloaded"
            row.embedding = None  # re-embedded in the background (never on the request path)
            if load:
                _activate(row, report)
                row.status = "loaded"
            else:
                registry.unregister_loaded(name)
            await db.commit()
            data_out = skill_dict(row)
        _write_readme(target, readme_text)
    await _write_standalone(name)
    await sync(None, "skill", "create" if created else "update", name, data_out)
    _embed_later(name, report.checksum)
    await log_activity(f"Skill '{name}' v{manifest['version']} installed ({source}) - "
                       f"{'loaded' if load else 'not loaded'}", level="ok", source="skills")
    await audit("skill.install", name, {"source": source, "version": manifest["version"],
                                        "checksum": report.checksum}, actor=actor)
    return report, row


async def import_file(filename: str, *, load: bool = True) -> tuple[Report, Skill | None]:
    """'Verify & import' a file that sits in skills/custom (untrusted, or a tampered registered skill)."""
    if not _FILENAME_IMPORT.match(filename or ""):
        raise SkillError("invalid file name")
    folder = custom_dir().resolve()
    path = (folder / filename).resolve()
    if readmes.is_readme(filename):
        raise SkillError("README.md is documentation, not a skill")
    if path.parent != folder or not path.is_file():
        raise SkillError("no such file in skills/custom")
    data = read_capped(path)
    return await install(data, filename=filename, source="import", load=load)


async def untrusted_files() -> list[dict[str, Any]]:
    """Markdown files in skills/custom without a database record (never loaded)."""
    folder = custom_dir()
    if not folder.is_dir():
        return []
    async with get_sessionmaker()() as db:
        registered = set((await db.execute(select(Skill.path).where(Skill.builtin.is_(False)))).scalars())
    out = []
    for path in readmes.skill_files(folder):
        try:
            rel = rel_path(path)
            st = path.stat()
        except (OSError, ValueError):
            continue
        if rel in registered:
            continue
        out.append({"filename": path.name, "size": st.st_size, "status": "untrusted",
                    "modified": datetime.fromtimestamp(st.st_mtime, UTC).isoformat()})
    return out


async def propose_skill(markdown: str, *, chat_id: int | None = None, pattern_id: int | None = None,
                        origin: str = "chat", user_id: int | None = None,
                        say: Callable[[str], Awaitable[None]] | None = None) -> dict[str, Any]:
    """AI-created skill: run the pipeline WITHOUT installing; if it passes, write its README.md from the skill and the
    test results and ask the user (approval dialog showing the report, the README and the file). The executor below
    installs both only after approval. A draft that is the same kind as an installed custom skill is proposed as an
    update of that skill; the same kind as a built-in is refused ("duplicate_of")."""
    data = markdown.encode("utf-8")
    name = "skill"
    with contextlib.suppress(ValueError, UnicodeDecodeError, TypeError, KeyError):
        meta = json.loads(S.split_front_matter(markdown)[0])
        if isinstance(meta, dict) and isinstance(meta.get("name"), str):
            name = meta["name"]
    filename = f"{name}.md"
    report = await check_candidate(data, filename=filename)
    old: Skill | None = None
    vec = await _purpose_vector(report)
    async with get_sessionmaker()() as db:
        await _install_rules(db, report, source="ai", vec=vec)
        twin = _duplicate_of(report)
        if twin is not None and not twin.extra["duplicate_builtin"]:
            old = await _get(db, twin.extra["duplicate_of"])
    if old is not None:
        data, filename = as_update(data, old)
        markdown, name = data.decode("utf-8"), old.name
        report = await check_candidate(data, filename=filename)
        async with get_sessionmaker()() as db:
            await _install_rules(db, report, source="ai", vec=vec)
    if not report.ok:
        out = {"ok": False, "name": name, "report": report.to_dict(),
               "errors": [f"{c.label}: {c.detail}" for c in report.errors()]}
        twin = _duplicate_of(report)
        return out if twin is None else {**out, "duplicate_of": twin.extra["duplicate_of"], "error": twin.detail}
    manifest = report.manifest or {}
    if say:
        await say("Writing the README from the skill and its test results…")
    document = await readmes.compose(manifest, report)
    risk = manifest["safety"]["risk"]
    intro, title = "The AI drafted a new skill and it passed every test. Activate it?", "Activate new skill"
    if old is not None:
        intro = (f"You already have this kind of skill (“{old.title}” v{old.version}), so the AI drafted an **update** "
                 "of it instead of a second one. It passed every test. "
                 f"Replace v{old.version} with v{manifest['version']}?")
        title = "Update your skill"
    summary = (f"{intro}\n\n{report.summary_markdown()}\n\n"
               f"**What it does:** {manifest['description'][:800]}\n\n**Tools:** {', '.join(manifest['tools'])}\n\n"
               f"_{manifest['disclaimer']}_")
    appr = await create_approval(
        "skill.install", f"{title} “{manifest['title']}”", summary,
        payload={"markdown": markdown, "filename": filename, "readme": document, "pattern_id": pattern_id,
                 "origin": origin, "chat_id": chat_id},
        preview={"text": f"{document.rstrip()}\n\n----- {filename} -----\n{markdown}"[:10000]},
        risk="high" if risk in ("high", "critical") else "medium",
        chat_id=chat_id, skill="skill-builder", ttl_s=7 * 24 * 3600, user_id=user_id)
    return {"ok": True, "pending_approval": True, "approval_id": appr.id, "name": name, "title": manifest["title"],
            "report": report.to_dict(), **({"updates": old.name} if old is not None else {})}


# --------------------------------------------------------------------------- README: write again, export a package
async def start_readme(name: str, *, overwrite: bool = False, user_id: int | None = None) -> str:
    """Queue "Regenerate README" for a custom skill: the AI writes it from the skill file and a fresh test run, the
    template is the fallback. A README written by a person is only replaced with ``overwrite``."""
    async with get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None:
            raise LookupError(f"no skill named {name}")
        if row.builtin:
            raise SkillError("the README of a built-in skill is part of the app and is not rewritten")
        if row.status not in ("loaded", "unloaded"):
            raise SkillError(f"'{name}' is {row.status}: verify it first")
        current = _read_readme(abs_path(row.path))
    if current is not None and readmes.generated_by(current) == "author" and not overwrite:
        raise SkillError("this README was written by a person: confirm that it may be replaced")
    return await enqueue("skills.readme", {"name": name}, title=f"Write the README of {name}", lane="background",
                         user_id=user_id)


@job_handler("skills.readme", lane="background", timeout_s=300, max_attempts=1, title="Write a skill's README")
async def _readme_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload["name"])
    async with get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None or row.builtin:
            raise SkillError(f"no custom skill named {name}")
        path, checksum = abs_path(row.path), row.checksum
    data = read_capped(path)
    if integrity.sha256(data) != checksum:
        raise SkillError("the skill file changed on disk: verify it first")
    await ctx.step("Testing the skill…")
    report = await asyncio.to_thread(integrity.verify, data, filename=path.name, builtin=False)
    if not report.ok:
        raise SkillError("the skill no longer passes its checks: verify it first")
    await ctx.step("Writing the README from the skill and its test results…")
    text = await readmes.compose(report.manifest or {}, report)
    async with _lock(), get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None or row.checksum != checksum:
            raise SkillError("the skill changed while its README was written: try again")
        if not _write_readme(path, text):
            raise SkillError("the README file could not be written")
        row.checks = [c for c in row.checks or [] if c.get("id") != "readme"] + [
            _readme_check(path, row.manifest or {}).to_dict()]
        await db.commit()
        light = skill_dict(row)
    by = readmes.generated_by(text)
    await sync(None, "skill", "readme", name, light)
    how = "by the AI" if by == "ai" else "from the skill file (no AI model was available, or its text broke a rule)"
    await log_activity(f"README of skill '{name}' written {how}", level="ok", source="skills")
    return {"ok": True, "name": name, "by": by}


def standalone_dir(name: str) -> Path:
    """skills/custom/_standalone/<name>: a custom skill as a folder that works on its own, ready to publish."""
    return custom_dir() / packages.CUSTOM_STANDALONE / name


async def _write_standalone(name: str) -> None:
    """Every new skill gets its standalone folder too (the user, 2026-12-22). Never undoes an install."""
    try:
        pkg = await export_package(name)
        await asyncio.to_thread(packages.write_folder, pkg, standalone_dir(name))
    except Exception as exc:  # noqa: BLE001 - the skill is installed; only its ready-to-publish copy is missing
        logger.warning("the standalone folder of skill %s was not written: %s", name, exc)


async def export_package(name: str) -> packages.Package:
    """The standalone package (skill file, README.md, skill.json) of a registered skill whose file still matches its
    checksum."""
    async with get_sessionmaker()() as db:
        row = await _get(db, name)
    if row is None:
        raise LookupError(f"no skill named {name}")
    if row.status not in ("loaded", "unloaded"):
        raise SkillError(f"'{name}' is {row.status} and cannot be exported: verify it first")
    path = abs_path(row.path)
    data = read_capped(path) if path.is_file() else b""
    if integrity.sha256(data) != row.checksum:
        raise SkillError(f"the file of '{name}' changed on disk: verify it first")
    text = _read_readme(path) or readmes.render(row.manifest)
    try:
        return await asyncio.to_thread(packages.build, data, text)
    except packages.PackageError as exc:
        raise SkillError(str(exc)) from exc


# --------------------------------------------------------------------------- runtime load / unload
async def load_skill(name: str, *, actor: str = "user") -> dict[str, Any]:
    async with _lock(), get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None:
            raise LookupError(f"no skill named {name}")
        if row.status == "tampered":
            raise SkillError(f"'{name}' was tampered with and cannot load - "
                             + ("re-trust it first." if row.builtin else "re-import it with 'Verify & import'."))
        if actor == "ai" and not row.enabled:  # turned off by the user: the AI may not switch it back on alone
            raise SkillError(f"'{name}' is turned off. Only you can load it again (Skills page, or approve the "
                             "AI's request in the dialog).")
        row.enabled = True
        await _reverify_row(row, load=True)
        await db.commit()
        data = skill_dict(row)
    await sync(None, "skill", "update", name, data)
    await audit("skill.load", name, {"status": data["status"]}, actor=actor)
    await log_activity(f"Skill '{name}' {'loaded' if data['status'] == 'loaded' else 'could not load'} ({actor})",
                       level="ok" if data["status"] == "loaded" else "warn", source="skills")
    if data["status"] != "loaded":
        raise SkillError(f"'{name}' did not pass its checks: {data.get('verify_error') or data['status']}")
    return data


async def unload_skill(name: str, *, actor: str = "user") -> dict[str, Any]:
    async with _lock(), get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None:
            raise LookupError(f"no skill named {name}")
        registry.unregister_loaded(name)
        if actor != "ai":  # ``enabled`` is the USER's wish; an AI unload is temporary and never turns it off
            row.enabled = False
        if row.status == "loaded":
            row.status = "unloaded"
        await db.commit()
        data = skill_dict(row)
    await sync(None, "skill", "update", name, data)
    await audit("skill.unload", name, actor=actor)
    await log_activity(f"Skill '{name}' unloaded ({actor})", source="skills")
    return data


async def runtime_skill(name: str) -> registry.LoadedSkill | None:
    """The loaded skill (verifies + loads it lazily when another process loaded it)."""
    skill = registry.get_loaded(name)
    if skill is not None:
        return skill
    lock = _lock()
    try:  # the startup sync (a background task) may hold the lock for a few seconds
        await asyncio.wait_for(lock.acquire(), timeout=RUNTIME_LOCK_WAIT_S)
    except TimeoutError:
        return None
    try:
        skill = registry.get_loaded(name)
        if skill is not None:
            return skill
        async with get_sessionmaker()() as db:
            row = await _get(db, name)
            if row is None or row.status != "loaded" or not row.enabled:
                return None
            await _reverify_row(row, load=True)
            await db.commit()
        return registry.get_loaded(name)
    finally:
        lock.release()


async def loaded_names_db() -> set[str]:
    async with get_sessionmaker()() as db:
        return set((await db.execute(select(Skill.name).where(Skill.status == "loaded"))).scalars())


async def record_usage(name: str, *, success: bool) -> None:
    async with get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None:
            return
        row.usage_count += 1
        row.success_count += 1 if success else 0
        row.last_used_at = _now()
        await db.commit()
        data = {"usage_count": row.usage_count, "success_count": row.success_count,
                "last_used_at": _iso(row.last_used_at)}
    await sync(None, "skill", "usage", name, data)


async def delete_custom(name: str, *, actor: str = "user") -> dict[str, Any]:
    async with _lock(), get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None:
            raise LookupError(f"no skill named {name}")
        if row.builtin or (row.manifest or {}).get("permanent"):
            raise SkillError("built-in skills are permanent: they can be unloaded but not deleted")
        registry.unregister_loaded(name)
        with contextlib.suppress(ValueError, OSError):
            path = abs_path(row.path)
            if path.is_file():
                path.unlink()
            _remove_readme(path)
        with contextlib.suppress(OSError):
            shutil.rmtree(standalone_dir(name))
        await db.delete(row)
        await db.commit()
    await sync(None, "skill", "delete", name)
    await log_activity(f"Skill '{name}' deleted ({actor})", level="warn", source="skills")
    await audit("skill.delete", name, {}, actor=actor)
    return {"ok": True, "deleted": name}


async def retrust_builtin(name: str, *, actor: str = "user") -> dict[str, Any]:
    """Accept the current content of a changed built-in file after the user reviewed it (password approval)."""
    async with _lock(), get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None or not row.builtin:
            raise SkillError("only built-in skills can be re-trusted (custom skills use 'Verify & import')")
        path = abs_path(row.path)
        if not path.is_file():
            raise SkillError("the built-in skill file is missing")
        data = read_capped(path)
        scan = await _scan(data)  # fail closed: an unreachable scanner refuses the re-trust
        if not scan.ok:
            raise SkillError(f"virus scan: {scan.detail}")
        report = await asyncio.to_thread(integrity.verify, data, filename=path.name, builtin=True)
        if not report.ok:
            raise SkillError("the file does not pass its checks: "
                             + "; ".join(f"{c.label}: {c.detail}" for c in report.errors())[:600])
        manifest = report.manifest or {}
        shipped = shipped_builtins().get(row.name) == report.checksum
        row.checksum = report.checksum
        row.version = manifest["version"][:32]
        row.title = manifest["title"][:200]
        row.category = manifest["category"][:32]
        row.manifest = manifest
        row.checks = [_provenance("builtin" if shipped else "retrusted",
                                  f"re-trusted by you on {_now():%Y-%m-%d %H:%M} UTC"),
                      scan.to_dict()] + [c.to_dict() for c in report.checks]
        row.verify_error = None
        row.last_verified_at = _now()
        if row.enabled:
            _activate(row, report)
            row.status = "loaded"
        else:
            row.status = "unloaded"
        row.embedding = None
        await db.commit()
        out = skill_dict(row)
    _embed_later(name, out["checksum"])
    await sync(None, "skill", "update", name, out)
    await audit("skill.retrust", name, {"checksum": out["checksum"]}, actor=actor)
    return out


async def integrity_sweep() -> int:
    """Re-hash every loaded skill; unload and flag any whose file changed on disk."""
    flagged = 0
    for skill in list(registry.LOADED.values()):
        try:
            data: bytes | None = read_capped(abs_path(skill.path))
        except (OSError, ValueError):
            data = None
        if data is not None and integrity.sha256(data) == skill.checksum:
            continue
        registry.unregister_loaded(skill.name)
        flagged += 1
        async with get_sessionmaker()() as db:
            row = await _get(db, skill.name)
            if row is not None:
                row.status = "invalid" if data is None else "tampered"
                row.verify_error = ("The skill file disappeared while loaded." if data is None else
                                    "The file changed on disk while loaded - it was unloaded and will not load "
                                    "again until it is re-verified.")
                row.last_verified_at = _now()
                await db.commit()
        await notify("Skill unloaded: integrity check failed",
                     f"'{skill.name}' changed on disk and was unloaded for safety.", level="warn", kind="skills",
                     link="/skills")
        await log_activity(f"Skill '{skill.name}' failed the integrity sweep - unloaded", level="error",
                           source="skills")
        await sync(None, "skill", "update", skill.name, {"status": "tampered"})
    return flagged


async def _sweep_loop() -> None:
    while True:
        await asyncio.sleep(max(30, SWEEP_S))
        try:
            await integrity_sweep()
        except Exception:
            logger.exception("skills integrity sweep failed")


@on_startup
async def _skills_startup(settings: Any) -> None:
    stats = await startup_sync()
    await log_activity(f"Skills ready: {stats['loaded']} loaded · {stats['invalid']} invalid · "
                       f"{stats['tampered']} tampered · {stats['untrusted']} untrusted file(s)",
                       level="ok" if not (stats["invalid"] or stats["tampered"]) else "warn", source="skills")
    spawn_service(_sweep_loop(), "skills-integrity-sweep")


# --------------------------------------------------------------------------- approval executors
@approval_executor("skill.install")
async def _approve_install(db: AsyncSession, approval: Any) -> dict[str, Any]:
    payload = approval.payload or {}
    markdown = str(payload.get("markdown") or "")
    filename = str(payload.get("filename") or "skill.md")
    readme = payload.get("readme")
    report, row = await install(markdown.encode("utf-8"), filename=filename, source="ai", load=True, actor="user",
                                readme=readme.encode("utf-8") if isinstance(readme, str) and readme else None)
    if row is None:
        raise SkillError("the skill no longer passes validation: "
                         + "; ".join(f"{c.label}: {c.detail}" for c in report.errors())[:600])
    pattern_id = payload.get("pattern_id")
    if pattern_id:
        from app.services import task_patterns

        await task_patterns.mark_skill(int(pattern_id), row.name)
    return {"ok": True, "skill": row.name, "status": row.status, "checksum": row.checksum}


@approval_executor("skill.delete")
async def _approve_delete(db: AsyncSession, approval: Any) -> dict[str, Any]:
    return await delete_custom(str((approval.payload or {}).get("name", "")), actor="user (approved)")


@approval_executor("skill.retrust")
async def _approve_retrust(db: AsyncSession, approval: Any) -> dict[str, Any]:
    out = await retrust_builtin(str((approval.payload or {}).get("name", "")), actor="user (approved)")
    return {"ok": True, "skill": out["name"], "status": out["status"]}


async def request_delete(name: str, *, user_id: int | None = None) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None:
            raise LookupError(f"no skill named {name}")
        if row.builtin:
            raise SkillError("built-in skills are permanent: they can be unloaded but not deleted")
        title = row.title
    appr = await create_approval("skill.delete", f"Delete skill “{title}”",
                                 f"The custom skill `{name}` and its file will be deleted. This cannot be undone.",
                                 payload={"name": name}, risk="high", user_id=user_id, skill=name)
    return {"ok": True, "pending_approval": True, "approval_id": appr.id}


async def request_retrust(name: str, *, user_id: int | None = None) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        row = await _get(db, name)
        if row is None or not row.builtin:
            raise SkillError("only built-in skills can be re-trusted")
        title = row.title
    appr = await create_approval("skill.retrust", f"Re-trust built-in skill “{title}”",
                                 f"The file `skills/{name}.md` changed after its checksum was recorded. Approve only "
                                 "if you made or reviewed this change: all checks run again before it is accepted.",
                                 payload={"name": name}, risk="high", requires_password=True, user_id=user_id,
                                 skill=name)
    return {"ok": True, "pending_approval": True, "approval_id": appr.id}


# --------------------------------------------------------------------------- terminal: `skills ...`
async def terminal_command(argv: list[str]) -> dict[str, Any]:
    """``skills [list] | load <name> | unload <name> | verify <name> | info <name> | untrusted``."""
    cmd = (argv[0] if argv else "list").lower()
    arg = argv[1] if len(argv) > 1 else ""
    try:
        if cmd in ("list", "ls"):
            async with get_sessionmaker()() as db:
                rows = (await db.execute(select(Skill).order_by(Skill.builtin.desc(), Skill.name))).scalars().all()
            lines = [f"{r.name:<24} {r.status:<9} v{r.version:<8} {'built-in' if r.builtin else 'custom'}"
                     for r in rows] or ["no skills registered"]
            return {"ok": True, "lines": lines}
        if cmd in ("load", "unload", "verify", "info") and not arg:
            return {"ok": False, "lines": [f"usage: skills {cmd} <name>"]}
        if cmd == "load":
            data = await load_skill(arg, actor="terminal")
            return {"ok": True, "lines": [f"loaded {arg} v{data['version']} (checksum {data['checksum_short']})"]}
        if cmd == "unload":
            await unload_skill(arg, actor="terminal")
            return {"ok": True, "lines": [f"unloaded {arg}"]}
        if cmd == "verify":
            out = await verify_skill(arg)
            skill = out["skill"]
            failed = [f"  ✗ {c.get('label')}" for c in skill.get("checks", []) if not c.get("ok")][:20]
            return {"ok": out["ok"], "lines": [f"{arg}: {skill['status']}", *failed]}
        if cmd == "info":
            async with get_sessionmaker()() as db:
                row = await _get(db, arg)
                if row is None:
                    return {"ok": False, "lines": [f"no skill named {arg}"]}
                d = skill_dict(row)
            return {"ok": True, "lines": [f"{d['title']} ({d['name']} v{d['version']}) - {d['status']}",
                                          f"checksum {d['checksum']}", f"tools: {', '.join(d['tools'])}",
                                          f"used {d['usage_count']}x, source: {d['source']}"]}
        if cmd == "untrusted":
            files = await untrusted_files()
            return {"ok": True, "lines": [f"{f['filename']} ({f['size']} bytes) - untrusted, never loaded"
                                          for f in files] or ["no untrusted files"]}
    except (LookupError, SkillError) as exc:
        return {"ok": False, "lines": [str(exc)]}
    return {"ok": False, "lines": ["usage: skills [list|load <name>|unload <name>|verify <name>|info <name>|"
                                   "untrusted]"]}
