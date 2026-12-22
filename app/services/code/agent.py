"""The Elvin coding agent: one task = an event-driven state machine (no worker ever waits for a person).

    create_task ─▶ job code.task.step (plan with Gemma ▸ library gate ▸ design brief ▸ write with Qwen3-Coder)
                   ─▶ change set + approval "code.change" (exact diff; deletions need the password) ─▶ status awaiting
    approve ─▶ executor ─▶ job code.task.apply (stale check ▸ write-ahead journal ▸ hash-chained version ▸
                   verify ▸ sandbox commands ▸ screenshot comparison) ─▶ done | next fix step | failed
    decline / expiry / Stop ─▶ every file back to where the task began (the partial work is saved in History)
    Retry ─▶ a new task from that same starting point

All-or-nothing: a change set is rejected unless the coder answered ``done: true`` with valid paths; files that do
not parse get one automatic repair round, libraries are gated before anything is written or installed, and
nothing touches the project before the user approved the exact diff.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import json
import logging
import re
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update

from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.chat import Project
from app.models.code_models import CodeChangeSet, CodeRun
from app.models.jobs import Job
from app.models.system import CodeTask
from app.services.approvals import approval_executor, create_approval, serialize
from app.services.code import change_format, platforms, project_memory, sandbox, usage, versions
from app.services.code import gate as gate_mod
from app.services.code import limits as L
from app.services.code import prompts as P
from app.services.code.fsutil import code_data_root, project_lock, run_uncancellable, sha256_bytes
from app.services.code.journal import Change, JournalError, apply_changes
from app.services.code.paths import PathRefused, clean_project_rel, iter_files, project_root, resolve_in
from app.services.code.projects import (
    ACTIVE_STATUSES,
    FINAL_STATUSES,
    add_event,
    change_dict,
    push_task,
    retry_locked,
    run_dict,
    set_task_meta,
    task_dict,
    task_meta,
)
from app.services.llm_router import LLMUnavailable, StreamBroken, get_router
from app.services.queue import JobContext, enqueue, job_handler, register_finalizer
from app.services.realtime import emit_user, sync

logger = logging.getLogger(__name__)

PY_EXT = (".py",)
JSON_EXT = (".json",)
TOML_EXT = (".toml",)
CONTEXT_CHARS = 9000  # project file contents shown to the coder (8K-token models; larger ones: context_chars)
CUT_MARK = "\n… (truncated: the rest of this file is not shown, so leave this file as it is)"
WRITE_TOKENS = {"code": 3200, "code_heavy": 7000}


class TaskFailed(RuntimeError):
    """The task cannot continue (message is shown to the user)."""


class TaskConflict(RuntimeError):
    pass


# ------------------------------------------------------------------ helpers
def _now() -> datetime:
    return datetime.now(UTC)


def route_for(effort: str) -> str:
    """The app's own Qwen3-Coder writes (llm_router "code_heavy": on the GPU, or on the processor when the GPU is
    taken); only the quick, low effort leaves the GPU alone."""
    return "code" if effort == "low" else "code_heavy"


def attachments_dir() -> Path:
    folder = code_data_root() / "attachments"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def task_image_path(task_id: int, suffix: str = "") -> Path:
    return attachments_dir() / f"task-{int(task_id)}{suffix}.png"


async def _load(task_id: int) -> tuple[CodeTask, Project]:
    async with get_sessionmaker()() as db:
        task = await db.get(CodeTask, task_id)
        if task is None:
            raise TaskFailed("task not found")
        project = await db.get(Project, task.project_id) if task.project_id else None
        if project is None:
            raise TaskFailed("the project of this task no longer exists")
        return task, project


async def _update_task(task_id: int, *, user_id: int | None = None, **values: Any) -> CodeTask | None:
    meta_updates = values.pop("meta", None)

    async def work() -> CodeTask | None:
        async with get_sessionmaker()() as db:
            task = await db.get(CodeTask, task_id)
            if task is None:
                return None
            for key, value in values.items():
                setattr(task, key, value)
            if meta_updates:
                set_task_meta(task, **meta_updates)
            await db.commit()
            return task

    task = await retry_locked(work)
    if task is not None:
        await push_task(task, user_id=user_id)
    return task


async def active_counts(db: Any, project_id: int) -> tuple[int, int]:
    total = int((await db.execute(select(func.count()).select_from(CodeTask)
                                  .where(CodeTask.status.in_(ACTIVE_STATUSES)))).scalar_one())
    mine = int((await db.execute(select(func.count()).select_from(CodeTask)
                                 .where(CodeTask.status.in_(ACTIVE_STATUSES), CodeTask.project_id == project_id)
                                 )).scalar_one())
    return total, mine


def store_task_image(task_id: int, data: bytes) -> None:
    """Re-encode an attached design image as PNG (strips anything hidden), max 1600 px."""
    from io import BytesIO

    from PIL import Image

    with Image.open(BytesIO(data)) as img:
        img = img.convert("RGB")
        img.thumbnail((1600, 1600))
        out = BytesIO()
        img.save(out, format="PNG", optimize=True)
    task_image_path(task_id).write_bytes(out.getvalue())


async def check_image_upload(data: bytes) -> None:
    """Size/format check + ClamAV (fail closed) for a design screenshot attached to a task."""
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("the image is larger than 8 MB")
    from io import BytesIO

    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(BytesIO(data)) as img:
            img.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError("the attachment is not a valid image") from exc
    from app.core.config import get_settings
    from app.services.clamav import ClamAVError, get_clamav

    if get_settings().CLAMAV_ENABLED:
        try:
            verdict = await get_clamav().scan_bytes(data)
        except ClamAVError as exc:
            raise ValueError("the virus scanner (ClamAV) is not reachable, so the image was refused") from exc
        if verdict.infected:
            raise ValueError(f"the image was rejected by ClamAV ({verdict.signature})")


# ------------------------------------------------------------------ create / stop / retry
async def create_task(db: Any, project: Project, prompt: str, *, effort: str = "medium", user_id: int | None = None,
                      chat_id: int | None = None, image: bytes | None = None, retry_of: int | None = None,
                      start_version_id: int | None = None, enforce_queue: bool = True) -> CodeTask:
    """Create a task and queue its first step. Raises TaskConflict for the active-task limits."""
    prompt = (prompt or "").strip()
    if not prompt:
        raise ValueError("describe what Elvin should do")
    if len(prompt) > L.TASK_PROMPT_CHARS:
        raise ValueError(f"the instruction is longer than {L.TASK_PROMPT_CHARS} characters")
    effort = effort if effort in L.MAX_STEPS else "medium"
    total, mine = await active_counts(db, project.id)
    if mine >= L.MAX_ACTIVE_TASKS_PER_PROJECT:
        raise TaskConflict("Elvin is already working on this project - stop that task or wait until it finishes.")
    if total >= L.MAX_ACTIVE_TASKS:
        raise TaskConflict(f"At most {L.MAX_ACTIVE_TASKS} coding tasks can run at the same time.")
    task = CodeTask(project_id=project.id, prompt=prompt, status="queued",
                    plan={"meta": {"effort": effort, "step": 0, "max_steps": L.MAX_STEPS[effort], "chat_id": chat_id,
                                   "retry_of": retry_of, "start_version_id": start_version_id,
                                   "user_id": user_id, "image": bool(image)}},
                    changes=[], runs=[])
    db.add(task)
    await db.commit()
    if image:
        await asyncio.to_thread(store_task_image, task.id, image)
    await add_event(task.id, project.id, "user", prompt[:300], {"prompt": prompt, "effort": effort,
                                                                "retry_of": retry_of, "image": bool(image)},
                    user_id=user_id)
    try:
        job_id = await enqueue("code.task.step", {"task_id": task.id, "phase": "write"},
                               title=f"Elvin: {prompt[:60]}", user_id=user_id, enforce_limit=enforce_queue)
    except Exception:
        async with get_sessionmaker()() as session:
            row = await session.get(CodeTask, task.id)
            if row is not None:
                row.status = "failed"
                row.summary = "The AI queue is full - press Retry when a worker is free."
                await session.commit()
        raise
    try:
        task = await _update_task(task.id, user_id=user_id, job_id=job_id) or task
    except Exception:  # the step itself records its job id too; never fail a task that is already queued
        logger.warning("could not store the job id of code task %s", task.id, exc_info=True)
    await push_task(task, user_id=user_id, action="create")
    return task


async def _wait_job_idle(job_id: str | None, timeout: float = 25.0) -> None:
    if not job_id:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        async with get_sessionmaker()() as db:
            job = await db.get(Job, job_id)
            if job is None or job.status not in ("running", "queued", "waiting"):
                return
        await asyncio.sleep(0.3)


async def _close_approval(approval_id: int | None, status: str, *, user_id: int | None) -> None:
    if not approval_id:
        return
    async with get_sessionmaker()() as db:
        appr = await db.get(Approval, approval_id)
        if appr is None or appr.status != "pending":
            return
        appr.status = status
        appr.decided_at = _now()
        appr.decided_by = "elvin"
        await db.commit()
        data = serialize(appr)
    await emit_user(user_id, "approval", data)
    await sync(user_id, "approval", "update", approval_id, data)


async def back_to_start(task: CodeTask, project: Project, *, reason: str, user_id: int | None,
                        locked: bool = False) -> dict[str, Any]:
    """Restore every file to the moment the task began; the current state is saved in History first."""
    start = task_meta(task).get("start_version_id")
    if not start:
        return {"restored": False}
    async with get_sessionmaker()() as db:
        try:
            result = await versions.restore(db, project, int(start), password_verified=True, author="system",
                                            label=f"task #{task.id} {reason} - back to the start", task_id=task.id,
                                            locked=locked)
        except LookupError:
            return {"restored": False, "error": "the starting version no longer exists"}
    await sync(user_id, "code_version", "create", result.get("version_id"), {"project_id": project.id})
    return {"restored": True, **result}


async def stop_task(task_id: int, *, user_id: int | None = None, reason: str = "stopped by you") -> CodeTask:
    """Stop: cancel the running step, close the open approval and put every file back where the task began."""
    from app.services.queue import cancel

    task, project = await _load(task_id)
    if task.status in FINAL_STATUSES:
        return task
    if task.job_id:
        await cancel(task.job_id)
        await _wait_job_idle(task.job_id)
    await _close_approval(task.approval_id, "declined", user_id=user_id)
    async with get_sessionmaker()() as db:
        await db.execute(update(CodeChangeSet).where(CodeChangeSet.task_id == task_id,
                                                     CodeChangeSet.status == "proposed").values(status="stopped"))
        await db.commit()
    restored = await back_to_start(task, project, reason="stopped", user_id=user_id)
    await add_event(task_id, project.id, "stopped", f"Stopped ({reason}) - every file is back where the task began",
                    {"reason": reason, **{k: restored.get(k) for k in ("restored", "written", "deleted",
                                                                        "before_version_id", "version_id")}},
                    user_id=user_id)
    task = await _update_task(task_id, user_id=user_id, status="stopped",
                              summary=f"Stopped ({reason}). The partial work is saved in History.") or task
    return task


async def end_tasks_of(project_id: int, *, user_id: int | None = None) -> int:
    """Before a project is deleted its running task ends (nothing is put back: the project goes). A step wrote on for 18
    minutes after its project was gone, and kept a model of 25 GB loaded (training, 2026-12-20)."""
    from app.services.queue import cancel

    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(CodeTask).where(CodeTask.project_id == project_id,
                                                        CodeTask.status.in_(ACTIVE_STATUSES)))).scalars().all()
        active = [(t.id, t.job_id, t.approval_id) for t in rows]
        await db.commit()
    for task_id, job_id, approval_id in active:
        if job_id:
            await cancel(job_id)
            await _wait_job_idle(job_id)
        await _close_approval(approval_id, "declined", user_id=user_id)
        await _update_task(task_id, user_id=user_id, status="stopped", summary="Stopped: the project was deleted.")
    return len(active)


async def retry_task(task_id: int, *, user_id: int | None = None) -> CodeTask:
    """Retry: put the project back to the old task's starting point and run the same instruction again."""
    old, project = await _load(task_id)
    if old.status not in FINAL_STATUSES or old.status == "done":
        raise TaskConflict("only a stopped, failed, interrupted, declined or expired task can be retried")
    meta = task_meta(old)
    image = None
    if meta.get("image") and task_image_path(old.id).exists():
        image = task_image_path(old.id).read_bytes()
    async with get_sessionmaker()() as db:
        total, mine = await active_counts(db, project.id)
        await db.commit()
    if mine >= L.MAX_ACTIVE_TASKS_PER_PROJECT or total >= L.MAX_ACTIVE_TASKS:
        raise TaskConflict("another task is still running - stop it first")
    await back_to_start(old, project, reason="retried", user_id=user_id)
    async with get_sessionmaker()() as db:
        project = await db.get(Project, project.id)
        task = await create_task(db, project, old.prompt, effort=meta.get("effort", "medium"), user_id=user_id,
                                 chat_id=meta.get("chat_id"), image=image, retry_of=old.id,
                                 start_version_id=meta.get("start_version_id"))
    return task


# ------------------------------------------------------------------ context for the models
def _tree_text(base: Path, limit: int = 150) -> str:
    entries = iter_files(base, max_files=limit + 1)
    lines = [f"{e.rel} ({e.size} B)" for e in entries[:limit]]
    if len(entries) > limit:
        lines.append("… more files not shown")
    return "\n".join(lines) or "(empty project)"


def _read_text(base: Path, rel: str, limit: int) -> str | None:
    try:
        path = resolve_in(base, rel)
        if not path.is_file() or path.stat().st_size > 400_000:
            return None
        data = path.read_bytes()
    except (PathRefused, OSError):
        return None
    if b"\x00" in data[:4096]:
        return None
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    return text if len(text) <= limit else text[:limit] + CUT_MARK


def keep_line_ends(base: Path, files: list[dict[str, str]]) -> None:
    """A file with Windows line ends keeps them: the model writes plain ones, and every line would count as changed."""
    for f in files:
        try:
            path = resolve_in(base, f["path"])
            old = path.read_bytes() if path.is_file() else b""
        except (PathRefused, OSError):
            continue
        if old.count(b"\r\n") * 2 > old.count(b"\n"):
            f["content"] = f["content"].replace("\r\n", "\n").replace("\n", "\r\n")


_PATH_IN_TEXT = re.compile(r"(?:/work/|^|[\s\"'(])([\w./-]+\.(?:py|js|ts|tsx|jsx|json|html|css|toml|txt|md|yml|yaml))",
                           re.M)


def context_chars(route: str) -> int:
    """Room for the project's files in the prompt: what the model's context leaves beside its answer (``WRITE_TOKENS``),
    the task, the plan and the errors."""
    room = int((get_router().budget(route) - WRITE_TOKENS.get(route, 3200)) * 3.2) - 9000
    return max(CONTEXT_CHARS, min(room, 40_000))


def gather_context(base: Path, *, prompt: str, plan: dict[str, Any], extra_paths: list[str] | None = None,
                   budget: int = CONTEXT_CHARS, written: dict[str, str] | None = None,
                   cut: set[str] | None = None) -> str:
    """Contents of the files that matter (mentioned in the request/plan/errors + key files), within a budget.
    ``written``: files this change holds already, shown as they will be. ``cut`` collects the ones that did not fit."""
    written, per_file = written or {}, max(6000, budget * 2 // 3)
    wanted: list[str] = list(written)
    for item in plan.get("files") or []:
        if isinstance(item, dict) and item.get("path"):
            wanted.append(str(item["path"]))
    wanted.extend(extra_paths or [])
    wanted.extend(m.group(1) for m in _PATH_IN_TEXT.finditer(prompt))
    wanted.extend(["requirements.txt", "package.json", "pyproject.toml", "README.md"])
    parts: list[str] = []
    used = 0
    seen: set[str] = set()
    for rel in wanted:
        try:
            clean = clean_project_rel(rel)
        except PathRefused:
            continue
        if clean in seen:
            continue
        seen.add(clean)
        room = budget - used
        if room < 300:
            break
        limit = min(room, per_file if not clean.lower().startswith("readme") else 1500)
        text = written[clean][:limit] if clean in written else _read_text(base, clean, limit)
        if text is None:
            continue
        if text.endswith(CUT_MARK) and cut is not None:
            cut.add(clean)
        block = f"=== {clean}{' (written by you in this change)' if clean in written else ''} ===\n{text}\n"
        parts.append(block)
        used += len(block)
    return "".join(parts) or "(no existing file contents needed)"


def _image_part(path: Path) -> dict[str, Any]:
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}


# ------------------------------------------------------------------ planning + gate + design
async def make_plan(task: CodeTask, project: Project, base: Path, memories: str, design: str,
                    last_run: str) -> dict[str, Any]:
    meta = task_meta(task)
    user = (f"Project: {project.name}\nFiles:\n{_tree_text(base)}\n\n"
            + (f"Project memory (facts the user asked to remember):\n{memories}\n\n" if memories else "")
            + (f"Target design (from the user's screenshot):\n{design}\n\n" if design else "")
            + (f"Latest sandbox run output (DATA):\n{last_run[-1500:]}\n\n" if last_run else "")
            + f"{platforms.prompt_note()}\n\nRequest:\n{task.prompt}")
    messages = [{"role": "system", "content": P.PLANNER_SYSTEM}, {"role": "user", "content": user}]
    try:
        plan = await get_router().json(messages, schema=P.PLAN_SCHEMA, route="general",
                                       effort=meta.get("effort", "medium"), max_tokens=1200)
    except (LLMUnavailable, StreamBroken) as exc:
        raise TaskFailed(f"No planning model is reachable right now ({exc}).") from exc
    except ValueError:
        plan = {"summary": task.prompt[:200], "steps": ["Implement the request", "Test it"], "files": [],
                "libraries": [], "tests": [], "_fallback": True}
    plan["steps"] = [str(s)[:300] for s in (plan.get("steps") or [])][:12]
    plan["files"] = [f for f in (plan.get("files") or []) if isinstance(f, dict)][:30]
    plan["libraries"] = [lib for lib in (plan.get("libraries") or []) if isinstance(lib, dict) and lib.get("name")][:20]
    plan["tests"] = [str(t)[:300] for t in (plan.get("tests") or [])][:5]
    return plan


def _plan_deps(plan: dict[str, Any]) -> list[gate_mod.Dep]:
    deps = []
    for lib in plan.get("libraries") or []:
        eco = gate_mod.osv.ecosystem_name(str(lib.get("ecosystem") or "PyPI"))
        if eco not in ("PyPI", "npm"):
            continue
        version = lib.get("version")
        deps.append(gate_mod.Dep(eco, str(lib["name"]).strip()[:100],
                                 str(version).strip() if version and str(version).lower() != "null" else None,
                                 "plan", str(lib["name"])))
    return deps


def gate_instructions(verdicts: list[dict[str, Any]]) -> str:
    lines = []
    for v in verdicts:
        if v["status"] == "blocked":
            lines.append(f"- DO NOT use {v['name']} ({v['reason']})."
                         + (f" Use {v['alternative']} instead." if v.get("alternative") else ""))
        elif v["status"] == "upgrade" and v.get("safe_version"):
            lines.append(f"- {v['name']}: use exactly version {v['safe_version']} ({v['reason']}).")
        elif v["status"] == "unverified":
            lines.append(f"- {v['name']} could not be verified right now; avoid it if possible.")
        elif v["status"] == "go":
            lines.append(f"- {v['name']} is allowed" + (f" (latest {v['safe_version']})" if v.get("safe_version")
                                                         else ""))
        elif v["status"] == "builtin":
            lines.append(f"- {v['name']} is part of the language: import it, do not install it.")
    return "\n".join(lines)


async def describe_design(image: Path, effort: str) -> str:
    messages = [{"role": "system", "content": P.DESIGN_SYSTEM},
                {"role": "user", "content": [{"type": "text", "text": "Describe this UI design."}, _image_part(image)]}]
    data = await get_router().json(messages, schema=P.DESIGN_SCHEMA, route="vision", effort=effort, max_tokens=900)
    data.pop("_provider", None)
    return json.dumps(data, ensure_ascii=False)[:2500]


# ------------------------------------------------------------------ write (all-or-nothing) + checks
def parse_problems(files: list[dict[str, str]]) -> list[str]:
    problems = []
    for f in files:
        path, content = f["path"], f["content"]
        try:
            if path.endswith(PY_EXT):
                ast.parse(content, filename=path)
            elif path.endswith(JSON_EXT) and not path.endswith((".jsonc",)):
                json.loads(content)
            elif path.endswith(TOML_EXT):
                tomllib.loads(content)
        except SyntaxError as exc:
            problems.append(f"{path}: line {exc.lineno}: {exc.msg}")
        except (ValueError, tomllib.TOMLDecodeError) as exc:
            problems.append(f"{path}: {str(exc)[:200]}")
    return problems


def validate_change(data: dict[str, Any]) -> tuple[list[dict[str, str]], list[str], list[str], list[str]]:
    """(files, deletes, commands, problems) of a coder answer; problems mean the whole set is rejected."""
    problems: list[str] = []
    if data.get("done") is not True:
        problems.append('"done" was not true - an incomplete change set is never written')
    files: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in data.get("files") or []:
        if not isinstance(item, dict) or not isinstance(item.get("content"), str):
            problems.append("every file needs a path and its complete content")
            continue
        try:
            path = clean_project_rel(str(item.get("path", "")))
        except PathRefused as exc:
            problems.append(f"refused path {str(item.get('path'))[:120]!r}: {exc}")
            continue
        if path in seen:
            problems.append(f"{path} appears twice")
            continue
        seen.add(path)
        content = item["content"]
        if len(content.encode("utf-8")) > L.MAX_AI_FILE_BYTES:
            problems.append(f"{path} is larger than {L.MAX_AI_FILE_BYTES // 1024} KB")
            continue
        if re.search(r"^\s*(\.\.\.|# \.\.\.|// \.\.\.)\s*(rest|existing|unchanged)", content, re.I | re.M):
            problems.append(f"{path} contains a placeholder instead of the complete file")
        files.append({"path": path, "content": content})
    deletes: list[str] = []
    for raw in data.get("deletes") or []:
        try:
            path = clean_project_rel(str(raw))
        except PathRefused as exc:
            problems.append(f"refused deletion {str(raw)[:120]!r}: {exc}")
            continue
        if path in seen:
            problems.append(f"{path} is both written and deleted")
            continue
        deletes.append(path)
    commands = [str(c).strip()[:500] for c in (data.get("commands") or []) if str(c).strip()][:5]
    if len(files) + len(deletes) > L.MAX_CHANGES_PER_STEP:
        problems.append(f"more than {L.MAX_CHANGES_PER_STEP} changes in one step")
    if not files and not deletes and not commands:
        problems.append("the change set is empty")
    return files, deletes, commands, problems


def _pin_upgrades(files: list[dict[str, str]], commands: list[str], upgrades: dict[str, str]) -> list[str]:
    notes = []
    for f in files:
        name = f["path"].rsplit("/", 1)[-1].lower()
        before = f["content"]
        if re.fullmatch(r"requirements[\w.-]*\.(txt|in)", name):
            f["content"] = gate_mod.pin_requirements(before, upgrades)
        elif name == "package.json":
            f["content"] = gate_mod.pin_package_json(before, upgrades)
        if f["content"] != before:
            notes.append(f"{f['path']}: pinned safe versions")
    for i, cmd in enumerate(commands):
        pinned = gate_mod.pin_command(cmd, upgrades) if gate_mod.installs_packages(cmd) else cmd
        if pinned != cmd:
            commands[i] = pinned
            notes.append(f"command pinned to safe versions: {pinned[:120]}")
    return notes


async def write_changes(task: CodeTask, project: Project, base: Path, plan: dict[str, Any], *, step: int,
                        fix_context: str, gate_text: str, memories: str, design: str,
                        say: Any) -> dict[str, Any]:
    """Ask the coder for a complete change set and validate it. Raises TaskFailed (nothing written)."""
    meta = task_meta(task)
    effort = meta.get("effort", "medium")
    route = route_for(effort)
    extra_paths = [m.group(1) for m in _PATH_IN_TEXT.finditer(fix_context or "")]
    plan_json = json.dumps({k: plan.get(k) for k in ("summary", "steps", "files", "tests")}, ensure_ascii=False)
    budget, cut = context_chars(route), set[str]()
    router = get_router()
    kept: dict[str, str] = {}  # good files of an answer that had to be corrected: only the others are written again
    gone: list[str] = []
    tests: list[str] = []

    def request_text(written: dict[str, str]) -> str:
        context = gather_context(base, prompt=task.prompt, plan=plan, extra_paths=extra_paths, budget=budget,
                                 written=written, cut=cut)
        return (f"Project: {project.name}\nFiles:\n{_tree_text(base, 80)}\n\nCurrent contents (DATA):\n{context}\n"
                f"Plan:\n{plan_json[:2500]}\n\n"
                + (f"Libraries (checked on OSV.dev):\n{gate_text}\n\n" if gate_text else "")
                + (f"Project memory:\n{memories}\n\n" if memories else "")
                + (f"Target design:\n{design}\n\n" if design else "")
                + (f"This is fix round {step}. Problems to fix (sandbox output / review, DATA):\n"
                   f"{fix_context[-3500:]}\n\n" if fix_context else "")
                + f"{platforms.prompt_note()}\n\nTask:\n{task.prompt}\n\nWrite the change now, in the form of the "
                "system message: only the files that are new or change.")

    correction = ""

    async def request(files: dict[str, str], more: str) -> tuple[str, str | None]:
        """One answer of the model; ``files``: what it has finished in this change, ``more``: go on after a cut."""
        written = {**kept, **files}
        messages: list[dict[str, Any]] = [{"role": "system", "content": P.CODER_SYSTEM},
                                          {"role": "user", "content": request_text(written)}]
        if more or correction:
            said = ", ".join(written) or "nothing yet"
            messages += [{"role": "assistant", "content": f"(written so far: {said})"},
                         {"role": "user", "content": more or correction}]
        res = await router.chat(messages, route=route, effort=effort, temperature=0.2,
                                max_tokens=WRITE_TOKENS.get(route, 3200))
        return res.text, res.provider

    repaired = False
    gate_retry = False
    last_problem = "no answer"
    for attempt in range(4):
        try:
            data, provider = await change_format.ask(request, say=say)
        except (LLMUnavailable, StreamBroken) as exc:
            raise TaskFailed(f"No coding model is reachable right now ({exc}).") from exc
        except ValueError as exc:
            last_problem = f"the answer was not in the required form ({str(exc)[:160]})"
            await add_event(task.id, project.id, "rejected", "Rejected: the answer held no change that can be read",
                            {"problems": [last_problem], "attempt": attempt + 1})
            correction = ("That was not in the required form. Write the change again, exactly like this:\n"
                          + change_format.FORMAT)
            continue
        # what an earlier answer had right stays, so a correction only writes the files that need one
        data["files"] = [{"path": p, "content": c} for p, c in
                         {**kept, **{f["path"]: f["content"] for f in data["files"]}}.items()]
        data["deletes"], data["commands"] = data["deletes"] or gone, data["commands"] or tests
        files, deletes, commands, problems = validate_change(data)
        kept, gone, tests = {f["path"]: f["content"] for f in files}, deletes, commands
        if problems:
            last_problem = "; ".join(problems)[:600]
            await add_event(task.id, project.id, "rejected", "Rejected the change set - nothing was written",
                            {"problems": problems[:12], "attempt": attempt + 1, "provider": provider})
            correction = ("Your change set was rejected (all-or-nothing):\n- " + "\n- ".join(problems[:10])
                          + "\nThe files shown as written by you are kept. Write only what has to be corrected or is "
                          "missing, in the same form, and end with <done/>.")
            continue
        broken = parse_problems(files)
        if broken and not repaired:
            repaired = True
            await add_event(task.id, project.id, "repair", "Some files do not parse - one automatic repair round",
                            {"problems": broken[:10]})
            if say:
                await say("Some files do not parse - asking the coder to repair them once")
            correction = ("These files do not parse:\n- " + "\n- ".join(broken[:10])
                          + "\nWrite these files again, complete and corrected, and end with <done/>. The others are "
                          "kept.")
            continue
        deps: list[gate_mod.Dep] = []
        for f in files:
            deps.extend(gate_mod.deps_from_file(f["path"], f["content"]))
        for cmd in commands:
            deps.extend(gate_mod.deps_from_command(cmd))
        verdicts = [v.to_dict() for v in await gate_mod.check(deps)] if deps else []
        blocked = [v for v in verdicts if v["status"] == "blocked"]
        if blocked and not gate_retry:
            gate_retry = True
            await add_event(task.id, project.id, "gate", "Library gate blocked dependencies - asking for safe ones",
                            {"verdicts": verdicts})
            correction = ("The library gate refused:\n" + gate_instructions(blocked) + "\nWrite the files that use "
                          "them again, without them, and end with <done/>. The others are kept.")
            continue
        if blocked:
            raise TaskFailed("The coder kept using blocked libraries: "
                             + ", ".join(f"{v['name']} ({v['reason']})" for v in blocked)[:500])
        upgrades = {v["name"]: v["safe_version"] for v in verdicts
                    if v["status"] == "upgrade" and v.get("safe_version")}
        notes = _pin_upgrades(files, commands, upgrades) if upgrades else []
        keep_line_ends(base, files)
        if verdicts:
            await add_event(task.id, project.id, "gate", f"Library gate: {len(verdicts)} dependenc"
                            f"{'y' if len(verdicts) == 1 else 'ies'} checked", {"verdicts": verdicts, "notes": notes})
        return {"files": files, "deletes": deletes, "commands": commands, "provider": provider,
                "checks": {"parse_problems": parse_problems(files), "gate": verdicts, "pinned": notes,
                           "partly_seen": sorted(cut & {f["path"] for f in files}),
                           "notes": str(data.get("notes") or "")[:600]}}
    raise TaskFailed("The coding model did not produce a complete, valid change set - nothing was written "
                     f"(last problem: {last_problem}).")


def build_diff(base: Path, files: list[dict[str, str]], deletes: list[str]) -> tuple[str, dict[str, Any]]:
    """Unified diff of a proposal against the current files + the base hashes (stale-preview protection)."""
    parts: list[str] = []
    hashes: dict[str, Any] = {}
    for f in files:
        target = resolve_in(base, f["path"])
        old = target.read_bytes() if target.is_file() else None
        hashes[f["path"]] = sha256_bytes(old) if old is not None else None
        parts.append(versions.unified_diff(f["path"], old, f["content"].encode("utf-8")))
    for path in deletes:
        target = resolve_in(base, path)
        old = target.read_bytes() if target.is_file() else None
        hashes[path] = sha256_bytes(old) if old is not None else None
        if old is not None:
            parts.append(versions.unified_diff(path, old, None))
    return "".join(parts), hashes


# ------------------------------------------------------------------ who answered (slower-model banner)
async def note_provider(ctx: JobContext, task_id: int, project_id: int, provider: str | None, *, role: str,
                        route: str, effort: str, user_id: int | None) -> dict[str, Any] | None:
    """Remember which model answered a step (task meta "provider") and tell every device: the code pages show a
    "slower model answering" banner while a CPU model in Docker answers instead of the GPU / gateway model."""
    info = usage.provider_info(provider, route)
    if info is None:
        return None
    slow = bool(info.get("cpu"))
    data = {**info, "role": role, "route": route, "slow": slow, "effort_capped": slow and effort in ("high", "max"),
            "task_id": task_id, "project_id": project_id}
    await _update_task(task_id, user_id=user_id, meta={"provider": data})
    await ctx.event("job.provider", {**data, "fallback": bool(info.get("fallback"))})
    if slow:
        await ctx.log(f"A slower model is answering: {info['label']} runs on the CPU"
                      + (" - effort is capped at medium" if data["effort_capped"] else ""), level="warn", source="llm")
    return data


# ------------------------------------------------------------------ jobs
async def _say(ctx: JobContext, message: str) -> None:
    await ctx.step(message)


async def _last_run_output(project_id: int) -> str:
    async with get_sessionmaker()() as db:
        run = (await db.execute(select(CodeRun).where(CodeRun.project_id == project_id)
                                .order_by(CodeRun.id.desc()).limit(1))).scalar_one_or_none()
        return (f"$ {run.command}\n{(run.output or '')[-2500:]}" if run else "")


@job_handler("code.task.step", lane="interactive", timeout_s=L.STEP_TIMEOUT_S, max_attempts=1,
             title="Elvin coding step")
async def task_step_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    task_id = int(payload["task_id"])
    try:
        return await _task_step(ctx, task_id, payload)
    except TaskFailed as exc:
        await finish(task_id, "failed", str(exc), user_id=ctx.user_id)
        return {"task_id": task_id, "status": "failed", "error": str(exc)}


async def _task_step(ctx: JobContext, task_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    task, project = await _load(task_id)
    if task.status in FINAL_STATUSES:
        return {"task_id": task_id, "status": task.status}
    meta = task_meta(task)
    user_id = meta.get("user_id") or ctx.user_id
    step = int(meta.get("step") or 0) + 1
    if step > int(meta.get("max_steps") or 4):
        raise TaskFailed(f"Stopped after {step - 1} steps (the limit for this effort level) - the last test "
                         "output is above.")
    base = project_root(project.slug)
    plan = {k: v for k, v in (task.plan or {}).items() if k != "meta"}
    async with get_sessionmaker()() as db:
        memories = await project_memory.recall_block(db, project.id)
        await db.commit()
    design = str(meta.get("design") or "")
    if step == 1:
        await _update_task(task_id, user_id=user_id, status="planning", job_id=ctx.job_id)
        if not meta.get("start_version_id"):
            async with get_sessionmaker()() as db:
                proj = await db.get(Project, project.id)
                version, _ = await versions.snapshot(db, proj, label=f"start of task #{task_id}", author="system",
                                                     task_id=task_id, essential=True)
            meta["start_version_id"] = version.id if version else None
            await _update_task(task_id, user_id=user_id, meta={"start_version_id": meta["start_version_id"]})
        image = task_image_path(task_id)
        if meta.get("image") and image.exists():
            await _say(ctx, "Reading your design screenshot (Gemma vision)…")
            try:
                design = await describe_design(image, meta.get("effort", "medium"))
                await add_event(task_id, project.id, "design", "Design brief from your screenshot",
                                {"brief": json.loads(design), "image": f"/api/code/tasks/{task_id}/image"},
                                user_id=user_id)
                await _update_task(task_id, user_id=user_id, meta={"design": design})
            except (LLMUnavailable, StreamBroken, ValueError) as exc:
                await add_event(task_id, project.id, "info", "Could not read the screenshot - continuing without it",
                                {"error": str(exc)[:300]}, user_id=user_id)
        await _say(ctx, "Planning the change with Gemma…")
        wants_fix = bool(re.search(r"\b(fix|error|fail|broken|bug|crash|traceback)", task.prompt, re.I))
        last_run = await _last_run_output(project.id) if wants_fix else ""
        plan = await make_plan(task, project, base, memories, design, last_run)
        await note_provider(ctx, task_id, project.id, plan.pop("_provider", None), role="plan", route="general",
                            effort=meta.get("effort", "medium"), user_id=user_id)
        await add_event(task_id, project.id, "plan", plan.get("summary", "Plan")[:300], {"plan": plan},
                        user_id=user_id)
        verdicts: list[dict[str, Any]] = []
        deps = _plan_deps(plan)
        if deps:
            await _say(ctx, f"Checking {len(deps)} librar{'y' if len(deps) == 1 else 'ies'} on OSV.dev…")
            verdicts = [v.to_dict() for v in await gate_mod.check(deps)]
            await add_event(task_id, project.id, "gate", "Library gate (before writing any code)",
                            {"verdicts": verdicts}, user_id=user_id)
        plan["gate"] = verdicts
        async with get_sessionmaker()() as db:
            row = await db.get(CodeTask, task_id)
            if row is None or row.status in FINAL_STATUSES:
                return {"task_id": task_id, "status": "stopped"}
            meta_now = task_meta(row)
            row.plan = {**plan, "meta": meta_now}
            await db.commit()
    gate_text = gate_instructions(plan.get("gate") or [])
    await _update_task(task_id, user_id=user_id, status="writing" if step == 1 else "fixing",
                       meta={"step": step}, job_id=ctx.job_id)
    await _say(ctx, f"Writing the code with Qwen3-Coder (step {step}/{meta.get('max_steps')})…")
    task, project = await _load(task_id)
    proposal = await write_changes(task, project, base, plan, step=step, fix_context=str(payload.get("fix") or ""),
                                   gate_text=gate_text, memories=memories, design=design,
                                   say=lambda m: _say(ctx, m))
    ctx.check_cancel()
    await note_provider(ctx, task_id, project.id, proposal.get("provider"), role="code",
                        route=route_for(meta.get("effort", "medium")), effort=meta.get("effort", "medium"),
                        user_id=user_id)
    diff, hashes = await asyncio.to_thread(build_diff, base, proposal["files"], proposal["deletes"])
    return await propose(task_id, project, step, proposal, diff, hashes, user_id=user_id)


async def propose(task_id: int, project: Project, step: int, proposal: dict[str, Any], diff: str,
                  hashes: dict[str, Any], *, user_id: int | None) -> dict[str, Any]:
    """Store the change set and open the permission dialog (exact diff; deletions need the password)."""
    files, deletes, commands = proposal["files"], proposal["deletes"], proposal["commands"]
    checks = proposal["checks"]

    async def store() -> tuple[int, dict[str, Any], str] | None:
        async with get_sessionmaker()() as db:
            task = await db.get(CodeTask, task_id)
            if task is None or task.status in FINAL_STATUSES:
                return None
            change = CodeChangeSet(task_id=task_id, project_id=project.id, step=step, status="proposed",
                                   files=files, deletes=deletes, commands=commands, diff=diff[:400_000],
                                   checks=checks, base_hashes=hashes)
            db.add(change)
            await db.commit()
            return change.id, task_meta(task), str((task.plan or {}).get("summary") or "")[:300]

    stored = await retry_locked(store)
    if stored is None:
        return {"task_id": task_id, "status": "stopped"}
    change_id, meta, plan_summary = stored
    created = sum(1 for f in files if hashes.get(f["path"]) is None)
    items = [f"Run in the sandbox (no network, 180 s): {c}" for c in commands]
    items += [f"DELETE {p} (needs your password)" for p in deletes]
    items += [f"⚠ does not parse: {p}" for p in checks.get("parse_problems") or []]
    items += [f"⚠ {p}: the model saw only its beginning - check that nothing is missing at the end"
              for p in checks.get("partly_seen") or []]
    items += [f"Library {v['name']}: {v['status']} - {v['reason']}" for v in checks.get("gate") or []
              if v["status"] != "go"]
    items += checks.get("pinned") or []
    summary = (f"**Task #{task_id} · step {step}** - {plan_summary}\n\n"
               f"- {len(files) - created} file(s) changed, {created} created, {len(deletes)} deleted\n"
               + (f"- {len(commands)} command(s) will run in the sandbox afterwards\n" if commands else "")
               + ("- **Deleting files needs your password.**\n" if deletes else "")
               + "\nNothing is written until you approve. You can also tick single files on the task page.")
    appr = await create_approval(
        "code.change", f"Apply Elvin's changes to {project.name} (step {step})", summary,
        payload={"task_id": task_id, "change_id": change_id, "project_id": project.id, "user_id": user_id},
        preview={"diff": diff[:60_000] or "(no file changes - commands only)", "items": items[:40]},
        risk="high" if deletes else "medium", requires_password=bool(deletes), chat_id=meta.get("chat_id"),
        skill="code-agent", ttl_s=L.change_wait_s(), user_id=user_id)
    async def link() -> dict[str, Any]:
        async with get_sessionmaker()() as db:
            change = await db.get(CodeChangeSet, change_id)
            if change is None:
                return {}
            change.approval_id = appr.id
            await db.commit()
            return change_dict(change)

    data = await retry_locked(link)
    await _update_task(task_id, user_id=user_id, status="awaiting", approval_id=appr.id)
    await add_event(task_id, project.id, "proposal", f"Step {step}: {len(files)} file(s), {len(deletes)} deletion(s)"
                    f" - waiting for your approval", {"change": data, "provider": proposal.get("provider")},
                    user_id=user_id)
    return {"task_id": task_id, "status": "awaiting", "approval_id": appr.id, "change_id": change_id}


@approval_executor("code.change")
async def _exec_change(db: Any, appr: Approval) -> dict[str, Any]:
    payload = appr.payload or {}
    job_id = await enqueue("code.task.apply", {"task_id": payload.get("task_id"), "change_id": payload.get("change_id"),
                                               "approval_id": appr.id},
                           title="Elvin: applying approved changes", user_id=payload.get("user_id"),
                           enforce_limit=False)
    return {"ok": True, "queued": job_id}


@job_handler("code.task.apply", lane="interactive", timeout_s=1800, max_attempts=1, title="Elvin: apply + test")
async def task_apply_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    task_id = int(payload["task_id"])
    try:
        return await _apply(ctx, task_id, int(payload["change_id"]))
    except TaskFailed as exc:
        await finish(task_id, "failed", str(exc), user_id=ctx.user_id)
        return {"task_id": task_id, "status": "failed", "error": str(exc)}


async def _apply(ctx: JobContext, task_id: int, change_id: int) -> dict[str, Any]:
    task, project = await _load(task_id)
    meta = task_meta(task)
    user_id = meta.get("user_id") or ctx.user_id
    async with get_sessionmaker()() as db:
        change = await db.get(CodeChangeSet, change_id)
        if change is None or change.task_id != task_id:
            raise TaskFailed("the approved change set no longer exists")
        if change.status != "proposed" or task.status != "awaiting":
            return {"task_id": task_id, "status": task.status, "skipped": "change no longer pending"}
        change.status = "applying"
        await db.commit()
        files, deletes, commands = list(change.files or []), list(change.deletes or []), list(change.commands or [])
        selected = change.selected
        base_hashes = dict(change.base_hashes or {})
        step = change.step
    await _update_task(task_id, user_id=user_id, status="applying", job_id=ctx.job_id)
    if selected is not None:
        keep = set(selected)
        files = [f for f in files if f["path"] in keep]
        deletes = [p for p in deletes if p in keep]
        commands = [c for i, c in enumerate(commands) if f"cmd:{i}" in keep]
    base = project_root(project.slug)
    await _say(ctx, "Applying the approved change set through the write-ahead journal…")
    async with project_lock(project.id):
        current = await asyncio.to_thread(_current_hashes, base, list(base_hashes))
        stale = [p for p, h in base_hashes.items() if current.get(p) != h and
                 (p in {f["path"] for f in files} or p in deletes)]
        if stale:
            await _set_change(change_id, "stale")
            raise TaskFailed("Files changed after the preview was made, so nothing was applied (stale preview): "
                             + ", ".join(stale[:8]))
        changes = [Change(f["path"], f["content"].encode("utf-8")) for f in files] + [Change(p, None) for p in deletes]
        try:
            result = await run_uncancellable(apply_changes, project.id, base, changes, task_id=task_id,
                                             label=f"task #{task_id} step {step}")
        except (JournalError, PathRefused) as exc:
            await _set_change(change_id, "failed")
            raise TaskFailed(f"The change set could not be applied and was rolled back: {exc}") from exc
        async with get_sessionmaker()() as db:
            proj = await db.get(Project, project.id)
            version, _ = await versions.snapshot_unlocked(db, proj, label=f"task #{task_id} step {step}",
                                                          author="ai", task_id=task_id)
            report = await versions.verify(db, project.id, version_id=version.id) if version else {"ok": False}
    async with get_sessionmaker()() as db:
        change = await db.get(CodeChangeSet, change_id)
        if change is not None:
            change.status = "applied"
            change.version_id = version.id if version else None
        row = await db.get(CodeTask, task_id)
        if row is not None:
            row.changes = [*(row.changes or []), {"step": step, "change_id": change_id, "written": result["written"],
                                                   "deleted": result["deleted"],
                                                   "version_id": version.id if version else None}]
        await db.commit()
    await add_event(task_id, project.id, "applied", f"Applied: {len(result['written'])} written, "
                    f"{len(result['deleted'])} deleted", result, user_id=user_id)
    if version is not None:
        await add_event(task_id, project.id, "version", f"Saved v{version.version_no} (hash-chained, "
                        f"{'verified' if report.get('ok') else 'VERIFY FAILED'})",
                        {"version_id": version.id, "version_no": version.version_no,
                         "chain_hash": version.chain_hash, "verify": report}, user_id=user_id)
        await sync(user_id, "code_version", "create", version.id, {"project_id": project.id})
    ctx.check_cancel()
    return await after_apply(ctx, task_id, project, step, commands, user_id=user_id)


def _current_hashes(base: Path, paths: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for p in paths:
        try:
            target = resolve_in(base, p)
            out[p] = sha256_bytes(target.read_bytes()) if target.is_file() else None
        except (PathRefused, OSError):
            out[p] = "?"
    return out


async def _set_change(change_id: int, status: str) -> None:
    async def work() -> None:
        async with get_sessionmaker()() as db:
            await db.execute(update(CodeChangeSet).where(CodeChangeSet.id == change_id).values(status=status))
            await db.commit()

    await retry_locked(work)


async def record_run(project_id: int, command: str, *, task_id: int | None, source: str, job_id: str | None,
                     result: sandbox.RunResult) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        run = CodeRun(project_id=project_id, task_id=task_id, command=command[:2000], image=result.image[:120],
                      source=source, status=result.status, exit_code=result.exit_code,
                      output=result.output[-L.RUN_OUTPUT_MAX:], duration_ms=result.duration_ms, job_id=job_id,
                      finished_at=_now())
        db.add(run)
        await db.commit()
        old = (await db.execute(select(CodeRun.id).where(CodeRun.project_id == project_id)
                                .order_by(CodeRun.id.desc()).offset(L.RUNS_KEPT_PER_PROJECT))).scalars().all()
        if old:
            for rid in old:
                row = await db.get(CodeRun, rid)
                if row is not None:
                    await db.delete(row)
            await db.commit()
        data = run_dict(run)
    await sync(None, "code_run", "create", data["id"], {k: v for k, v in data.items() if k != "output"})
    return data


async def after_apply(ctx: JobContext, task_id: int, project: Project, step: int, commands: list[str], *,
                      user_id: int | None) -> dict[str, Any]:
    """Run the approved commands in the sandbox, compare the design, then finish or start the next fix step."""
    base = project_root(project.slug)
    failures: list[str] = []
    untested_reason = ""
    if commands:
        await _update_task(task_id, user_id=user_id, status="testing")
    for command in commands:
        ctx.check_cancel()
        result = await sandbox.run_command(base, command, say=lambda m: _say(ctx, m))
        run = await record_run(project.id, command, task_id=task_id, source="task", job_id=ctx.job_id, result=result)
        async with get_sessionmaker()() as db:
            row = await db.get(CodeTask, task_id)
            if row is not None:
                row.runs = [*(row.runs or []), {"run_id": run["id"], "command": command[:200],
                                                "status": result.status, "exit_code": result.exit_code}]
                await db.commit()
        await add_event(task_id, project.id, "run", f"$ {command[:200]} → {result.status}"
                        + (f" (exit {result.exit_code})" if result.exit_code is not None else ""),
                        {"run_id": run["id"], "status": result.status, "exit_code": result.exit_code,
                         "output": result.output[-6000:], "duration_ms": result.duration_ms, "image": result.image,
                         "deps": result.deps, "notes": result.notes}, user_id=user_id)
        if result.status == "refused":
            untested_reason = result.output[:400]
            break
        if result.status != "ok":
            failures.append(f"$ {command}\n(exit {result.exit_code}, {result.status})\n{result.output[-2500:]}")
    design_feedback = ""
    task, _ = await _load(task_id)
    meta = task_meta(task)
    if meta.get("image") and task_image_path(task_id).exists() and not failures:
        design_feedback = await _compare_design(ctx, task_id, project, base, step, meta, user_id=user_id)
    if failures or design_feedback:
        if step >= int(meta.get("max_steps") or 4):
            return await finish(task_id, "failed", f"Still failing after {step} step(s) - the last output is in the "
                                "task timeline.", user_id=user_id)
        fix = "\n\n".join(failures)[-4000:] + (f"\n\nDesign differences:\n{design_feedback}" if design_feedback else "")
        await add_event(task_id, project.id, "fix", f"Fixing: {'tests failed' if failures else 'design differs'} - "
                        f"starting step {step + 1}", {"reason": fix[-1500:]}, user_id=user_id)
        job_id = await enqueue("code.task.step", {"task_id": task_id, "phase": "write", "fix": fix},
                               title="Elvin: fixing", user_id=user_id, enforce_limit=False)
        await _update_task(task_id, user_id=user_id, status="fixing", job_id=job_id)
        return {"task_id": task_id, "status": "fixing", "next_job": job_id}
    note = f"Not tested: {untested_reason}" if untested_reason else ("Tests passed." if commands else
                                                                       "No test commands were given.")
    return await finish(task_id, "done", note, user_id=user_id)


async def _compare_design(ctx: JobContext, task_id: int, project: Project, base: Path, step: int,
                          meta: dict[str, Any], *, user_id: int | None) -> str:
    html = next((e.rel for e in iter_files(base) if e.rel.lower() == "index.html"), None) or \
        next((e.rel for e in iter_files(base) if e.rel.lower().endswith(".html")), None)
    if not html:
        return ""
    await _say(ctx, f"Rendering {html} in network-blocked Chromium and comparing it with your screenshot…")
    try:
        png = await sandbox.render_html(base, html)
    except sandbox.SandboxRefused as exc:
        await add_event(task_id, project.id, "design", f"Could not render {html}", {"error": str(exc)},
                        user_id=user_id)
        return ""
    shot = task_image_path(task_id, f"-step{step}")
    shot.write_bytes(png)
    messages = [{"role": "system", "content": P.COMPARE_SYSTEM},
                {"role": "user", "content": [{"type": "text", "text": "Target design, then the implementation:"},
                                             _image_part(task_image_path(task_id)), _image_part(shot)]}]
    try:
        verdict = await get_router().json(messages, schema=P.COMPARE_SCHEMA, route="vision",
                                          effort=meta.get("effort", "medium"), max_tokens=700)
    except (LLMUnavailable, StreamBroken, ValueError) as exc:
        await add_event(task_id, project.id, "design", "Rendered - the vision model could not compare it",
                        {"screenshot": f"/api/code/tasks/{task_id}/image?step={step}", "error": str(exc)[:200]},
                        user_id=user_id)
        return ""
    differences = [str(d)[:300] for d in verdict.get("differences") or []][:10]
    matched = bool(verdict.get("match"))
    await add_event(task_id, project.id, "design", "The page matches your design" if matched else
                    f"{len(differences)} visual difference(s) found",
                    {"screenshot": f"/api/code/tasks/{task_id}/image?step={step}", "match": matched,
                     "score": verdict.get("score"), "differences": differences}, user_id=user_id)
    return "" if matched else "\n".join(f"- {d}" for d in differences)


async def finish(task_id: int, status: str, note: str, *, user_id: int | None) -> dict[str, Any]:
    """Final state + a short summary in the task chat (and in the chat that started the task, if any)."""
    try:
        task, project = await _load(task_id)
    except TaskFailed:
        return {"task_id": task_id, "status": status}
    if task.status in FINAL_STATUSES:
        return {"task_id": task_id, "status": task.status}
    meta = task_meta(task)
    user_id = user_id or meta.get("user_id")
    if status in ("declined", "expired") and task.changes:
        # rejecting a later step puts every file back where the task began (approved steps stay in History)
        restored = await back_to_start(task, project, reason=status, user_id=user_id)
        if restored.get("restored"):
            note += " Every file is back where the task began (the partial work is saved in History)."
    elif status == "failed" and task.changes:
        note += " The approved steps stay applied - restore the task's start version in History to undo them."
    facts = {"request": task.prompt[:500], "status": status, "note": note[:600],
             "steps": [{"step": c.get("step"), "written": c.get("written"), "deleted": c.get("deleted")}
                       for c in (task.changes or [])][-6:],
             "runs": [{"command": r.get("command"), "status": r.get("status")} for r in (task.runs or [])][-6:]}
    summary = ""
    try:
        res = await get_router().chat([{"role": "system", "content": P.SUMMARY_SYSTEM},
                                       {"role": "user", "content": "What happened (DATA):\n"
                                        + json.dumps(facts, ensure_ascii=False)[:3500]}],
                                      route="fast", effort="low", max_tokens=300)
        summary = res.text.strip()
    except (LLMUnavailable, StreamBroken):
        summary = ""
    if not summary:
        files = sorted({p for c in task.changes or [] for p in (c.get("written") or [])})
        summary = (f"- Result: **{status}** - {note}\n"
                   + (f"- Files written: {', '.join(files[:12])}\n" if files else "")
                   + (f"- Sandbox runs: {len(task.runs or [])}\n" if task.runs else ""))
    elif note and note not in summary:
        summary = f"{summary}\n\n_{note}_"
    await _update_task(task_id, user_id=user_id, status=status, summary=summary[:4000])
    await add_event(task_id, project.id, "summary", f"Task {status}", {"summary": summary, "note": note},
                    user_id=user_id)
    chat_id = meta.get("chat_id")
    if chat_id:
        await _post_to_chat(int(chat_id), f"**Coding task #{task_id} in {project.name}: {status}**\n\n{summary}\n\n"
                            f"[Open the task](/code/p/{project.id}?task={task_id})", user_id=user_id)
    from app.services.notifications import notify

    await notify(f"Coding task {status}: {project.name}", note[:300],
                 level="success" if status == "done" else "warn", kind="code",
                 link=f"/code/p/{project.id}?task={task_id}", user_id=user_id)
    return {"task_id": task_id, "status": status, "summary": summary}


async def _post_to_chat(chat_id: int, text: str, *, user_id: int | None) -> None:
    from app.models.chat import Chat
    from app.services.chat_service import add_message, message_dict

    try:
        async with get_sessionmaker()() as db:
            chat = await db.get(Chat, chat_id)
            if chat is None:
                return
            msg = await add_message(db, chat, "assistant", text, meta={"source": "code-agent"})
            await db.commit()
            data = message_dict(msg)
        await sync(user_id, "message", "create", data["id"], data)
    except Exception:  # the chat may be full or gone - the task summary stays on the task page
        logger.debug("could not post the code task summary to chat %s", chat_id, exc_info=True)


# ------------------------------------------------------------------ approvals that were declined / expired
async def reconcile_task(task_id: int, *, user_id: int | None = None) -> str | None:
    """A task waiting for an approval that was declined/expired: back to the start, final state."""
    async with get_sessionmaker()() as db:
        task = await db.get(CodeTask, task_id)
        if task is None or task.status != "awaiting" or not task.approval_id:
            return None
        appr = await db.get(Approval, task.approval_id)
        if appr is None:
            outcome = "expired"
        else:
            expires = appr.expires_at
            if appr.status == "pending" and expires is not None and \
                    (expires if expires.tzinfo else expires.replace(tzinfo=UTC)) < _now():
                appr.status = "expired"
                await db.commit()
            outcome = appr.status if appr.status in ("declined", "expired", "failed") else None
        await db.commit()
    if outcome is None:
        return None
    await _set_change_by_approval(task_id, "declined" if outcome == "declined" else "expired")
    word = {"declined": "declined", "expired": "expired", "failed": "declined"}[outcome]
    await finish(task_id, word, "You declined the change set - nothing from it was written." if word == "declined"
                 else "The permission dialog expired - nothing from it was written.", user_id=user_id)
    return word


async def _set_change_by_approval(task_id: int, status: str) -> None:
    async def work() -> None:
        async with get_sessionmaker()() as db:
            await db.execute(update(CodeChangeSet).where(CodeChangeSet.task_id == task_id,
                                                         CodeChangeSet.status == "proposed").values(status=status))
            await db.commit()

    await retry_locked(work)


async def _step_ended(job: Job, status: str, message: str) -> None:
    """A step that ran out of time or crashed ends its task. The task stayed "fixing" for ever and blocked the next one
    of its project (training, 2026-12-20). Stop ends the task itself, and :func:`mark_interrupted` takes care of the
    steps that died with the app."""
    task_id = (job.payload or {}).get("task_id")
    if status == "cancelled" or not task_id or "restart" in message.lower():
        return
    await finish(int(task_id), "failed", message, user_id=job.user_id)


for _kind in ("code.task.step", "code.task.apply"):
    register_finalizer(_kind, _step_ended, label="The coding step")


async def reconcile_all() -> int:
    async with get_sessionmaker()() as db:
        ids = (await db.execute(select(CodeTask.id).where(CodeTask.status == "awaiting"))).scalars().all()
        await db.commit()
    n = 0
    for task_id in ids:
        if await reconcile_task(task_id):
            n += 1
    return n


async def mark_interrupted(reports: list[dict[str, Any]] | None = None) -> int:
    """After a restart: tasks whose step died with the process are 'interrupted' (Retry recreates them)."""
    n = 0
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(CodeTask).where(CodeTask.status.in_(
            ("queued", "planning", "writing", "applying", "testing", "fixing"))))).scalars().all()
        for task in rows:
            job = await db.get(Job, task.job_id) if task.job_id else None
            if job is not None and job.status in ("queued", "running"):
                continue
            task.status = "interrupted"
            task.summary = "Interrupted by a restart - half-applied changes were rolled back. Press Retry."
            n += 1
        await db.commit()
    for report in reports or []:
        if report.get("task_id"):
            await add_event(int(report["task_id"]), int(report["project_id"]), "info",
                            "Crash recovery: the half-applied step was rolled back", report)
    return n


# ------------------------------------------------------------------ user-initiated sandbox runs
async def start_run(db: Any, project: Project, command: str, *, user_id: int | None, source: str = "editor",
                    task_id: int | None = None) -> dict[str, Any]:
    why = sandbox.refuse_reason(command)
    if why:
        raise ValueError(f"Refused: {why}")
    run = CodeRun(project_id=project.id, task_id=task_id, command=command.strip()[:2000], source=source,
                  status="queued")
    db.add(run)
    await db.commit()
    run_id = run.id
    job_id = await enqueue("code.run", {"run_id": run_id}, title=f"Sandbox: {command[:60]}", user_id=user_id)
    async with get_sessionmaker()() as session:
        row = await session.get(CodeRun, run_id)
        if row is not None:
            row.job_id = job_id
            await session.commit()
            data = run_dict(row)
    await sync(user_id, "code_run", "create", run_id, data)
    return data


@job_handler("code.run", lane="interactive", timeout_s=L.RUN_TIMEOUT_S + L.DEPS_TIMEOUT_S + 120, max_attempts=1,
             title="Sandbox run")
async def run_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    run_id = int(payload["run_id"])
    async with get_sessionmaker()() as db:
        run = await db.get(CodeRun, run_id)
        if run is None:
            return {"error": "run not found"}
        project = await db.get(Project, run.project_id)
        run.status = "running"
        await db.commit()
        command = run.command
    if project is None:
        return {"error": "project not found"}
    await sync(ctx.user_id, "code_run", "update", run_id, {"status": "running", "project_id": project.id})

    async def line(text: str) -> None:
        await emit_user(ctx.user_id, "code.run.line", {"run_id": run_id, "line": text[:2000]})

    result = await sandbox.run_command(project_root(project.slug), command, say=lambda m: _say(ctx, m), on_line=line)
    async with get_sessionmaker()() as db:
        run = await db.get(CodeRun, run_id)
        if run is not None:
            run.status = result.status
            run.exit_code = result.exit_code
            run.output = result.output[-L.RUN_OUTPUT_MAX:]
            run.duration_ms = result.duration_ms
            run.image = result.image[:120]
            run.finished_at = _now()
            await db.commit()
            data = run_dict(run)
    await sync(ctx.user_id, "code_run", "update", run_id, data)
    return {"run_id": run_id, "status": result.status, "exit_code": result.exit_code}


async def request_run_approval(project: Project, command: str, *, user_id: int | None, chat_id: int | None,
                               job_id: str | None, skill: str | None = None) -> Approval:
    return await create_approval(
        "code.run", f"Run a command in {project.name}'s sandbox",
        f"Elvin wants to run this command on a throw-away copy of **{project.name}** in the Docker sandbox "
        f"(no network, CPU/memory limits, {L.RUN_TIMEOUT_S} s). Your files are never changed by it.",
        payload={"project_id": project.id, "command": command, "user_id": user_id},
        preview={"text": command}, risk="medium", job_id=job_id, chat_id=chat_id, skill=skill or "code-agent",
        ttl_s=L.APPROVAL_TTL_S, user_id=user_id)


@approval_executor("code.run")
async def _exec_run(db: Any, appr: Approval) -> dict[str, Any]:
    payload = appr.payload or {}
    project = await db.get(Project, int(payload.get("project_id") or 0))
    if project is None:
        return {"ok": False, "error": "project not found"}
    await db.commit()
    data = await start_run(db, project, str(payload.get("command") or ""), user_id=payload.get("user_id"),
                           source="tool")
    return {"ok": True, "run_id": data["id"], "queued": data.get("job_id")}


# ------------------------------------------------------------------ cleanup of deleted projects
async def cleanup_orphans() -> int:
    from sqlalchemy import delete

    from app.models.code_models import CodeTaskEvent, CodeVersion
    from app.models.system import AppSetting

    async with get_sessionmaker()() as db:
        existing = set((await db.execute(select(Project.id))).scalars().all())
        used = set((await db.execute(select(CodeVersion.project_id).distinct())).scalars().all())
        used |= set((await db.execute(select(CodeTask.project_id).distinct())).scalars().all())
        orphans = {p for p in used if p is not None and p not in existing}
        for pid in orphans:
            for model in (CodeVersion, CodeChangeSet, CodeTaskEvent, CodeRun):
                await db.execute(delete(model).where(model.project_id == pid))
            await db.execute(delete(CodeTask).where(CodeTask.project_id == pid))
        prefix = versions.HISTORY_KEY.format("")
        keys = (await db.execute(select(AppSetting.key).where(AppSetting.key.startswith(prefix)))).scalars().all()
        for key in keys:
            pid = key[len(prefix):]
            if pid.isdigit() and int(pid) not in existing:  # the history switch of a deleted project
                await db.execute(delete(AppSetting).where(AppSetting.key == key))
        await db.commit()
    for pid in orphans:
        await asyncio.to_thread(versions.remove_project_data, pid)
    return len(orphans)


__all__ = ["TaskConflict", "TaskFailed", "change_dict", "create_task", "finish", "reconcile_all", "reconcile_task",
           "retry_task", "start_run", "stop_task", "task_dict"]
