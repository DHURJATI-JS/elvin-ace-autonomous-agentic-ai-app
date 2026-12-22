"""Sandboxed file commands of the terminal (NEURONYX nyxsh parity): ``ls``, ``cd``, ``pwd``, ``cat``, ``rm``,
``trash`` and ``restore``.

Everything happens inside the workspace (``data/workspace``, shown as ``~``) through app/services/workspace.py
(``resolve`` / ``clean_rel``) and the public functions of the file service (app/services/file_ops.py): no
operating-system command is ever run and no path outside the workspace can be named (``..`` stops at ``~``; drive
letters, UNC paths and ``$VARS`` are refused with the usual "never runs operating-system commands" answer).

* ``cd`` keeps a working folder per login (session), stored encrypted in the settings store (folder names are user
  content): ``terminal.cwd`` -> ``{<session key>: {"cwd", "t"}}``.
* ``cat`` prints UTF-8 text files up to 64 KB; the text is returned to the browser only, never logged or stored.
* ``rm`` never deletes. It shows what it would move, then asks for approval (the usual dialog on every device,
  ``terminal.rm``); the approved files go to the recycle bin and ``restore <id>`` (or Files -> Recycle bin) brings them
  back. Permanent deletion stays a manual action in Files.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from app.models.files import WorkspaceFile
from app.services import file_ops
from app.services import workspace as ws
from app.services.activity import log_activity
from app.services.approvals import approval_executor, create_approval
from app.services.queue import scrub_error
from app.services.settings_store import get_setting, set_setting
from app.services.terminal_shell import ChatFallback, Shell, ShellError, _clip, ago, command, size

CWD_KEY = "terminal.cwd"
#: Logins whose working folder is remembered (oldest forgotten first).
CWD_MAX_CLIENTS = 50
#: ``cat`` prints text files up to this size, and at most this many lines.
CAT_MAX_BYTES = 64 * 1024
CAT_MAX_LINES = 400
#: ``ls`` lists at most this many entries of one folder.
LS_MAX_ENTRIES = 300
#: ``rm`` moves at most this many files in one approval.
RM_MAX_ITEMS = 200
#: Items listed in the rm preview (dialog and terminal).
RM_PREVIEW_ITEMS = 40
TRASH_LIST_MAX = 30
OFFICE_EXTS = frozenset({"docx", "xlsx", "pptx", "doc", "xls", "ppt", "odt", "ods", "odp"})
OS_HINT = ("Elvin's terminal never runs operating-system commands: ls, cd, cat and rm only work inside your "
           "workspace (~ = data/workspace).")


# --------------------------------------------------------------------------- paths
def display(rel: str) -> str:
    return f"~/{rel}" if rel else "~"


def looks_like_os_path(arg: str) -> bool:
    """A drive letter, a UNC/network path, a Windows root or an environment variable: never a workspace path."""
    a = (arg or "").strip()
    if len(a) >= 2 and a[1] == ":" and a[0].isalpha():
        return True
    if a.startswith(("\\", "//", "$", "%")):
        return True
    return ":" in a  # alternate data streams, URLs, "C:" in the middle...


def virtual_path(cwd: str, arg: str) -> str:
    """``arg`` resolved against ``cwd`` inside the workspace -> a clean workspace-relative path ("" = ``~``).

    ``~`` and ``/`` are the workspace root, ``.``/``..`` work but can never leave it."""
    raw = (arg or "").strip()
    if looks_like_os_path(raw):
        raise ShellError(f"{raw}: outside your workspace - {OS_HINT}")
    raw = raw.replace("\\", "/")
    if raw == "~" or raw.startswith("~/"):
        parts: list[str] = []
        raw = raw[1:]
    elif raw.startswith("/"):
        parts = []
    else:
        parts = [p for p in (cwd or "").split("/") if p and p != "."]
    for piece in raw.split("/"):
        if piece in ("", "."):
            continue
        if piece == "..":
            if not parts:
                raise ShellError("cannot go above ~ (the workspace root) - the terminal only sees your workspace")
            parts.pop()
            continue
        parts.append(piece)
    if not parts:
        return ""
    try:
        return ws.clean_rel("/".join(parts))
    except ws.PathRejected as exc:
        raise ShellError(f"{arg}: {exc}") from exc


def absolute(rel: str) -> Path:
    if not rel:
        return ws.root()
    try:
        return ws.resolve(rel)
    except ws.PathRejected as exc:
        raise ShellError(f"{display(rel)}: {exc}") from exc


def valid_cwd(rel: str) -> str:
    """The remembered folder if it still exists, else the root."""
    if not rel:
        return ""
    try:
        return rel if ws.resolve(ws.clean_rel(rel)).is_dir() else ""
    except (ws.PathRejected, OSError):
        return ""


def _why(exc: BaseException) -> str:
    """A reason safe to print: the file service's refusals are written for the user; an OS error is reduced to its
    plain message (no server paths); anything else is scrubbed like job errors (no SQL, parameters, enc1: values)."""
    if isinstance(exc, (file_ops.FileOpError, ws.PathRejected)):
        return str(exc)
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return scrub_error(f"{type(exc).__name__}: {exc}", 160)


def _client_key(session_digest: str | None) -> str:
    return (session_digest or "default")[:24]


async def load_cwd(db: Any, session_digest: str | None) -> str:
    data = await get_setting(db, CWD_KEY, {}) or {}
    entry = data.get(_client_key(session_digest)) if isinstance(data, dict) else None
    rel = entry.get("cwd", "") if isinstance(entry, dict) else ""
    return valid_cwd(rel if isinstance(rel, str) else "")


async def save_cwd(db: Any, session_digest: str | None, rel: str) -> None:
    data = await get_setting(db, CWD_KEY, {}) or {}
    data = dict(data) if isinstance(data, dict) else {}
    data[_client_key(session_digest)] = {"cwd": rel, "t": time.time()}
    if len(data) > CWD_MAX_CLIENTS:
        keep = sorted(data.items(), key=lambda kv: (kv[1] or {}).get("t", 0) if isinstance(kv[1], dict) else 0)
        data = dict(keep[-CWD_MAX_CLIENTS:])
    await set_setting(db, CWD_KEY, data)
    await db.commit()


def _flags(args: list[str]) -> tuple[set[str], list[str]]:
    """``-rf`` -> {"-r", "-f"}; ``--yes`` stays; everything else is a name."""
    flags: set[str] = set()
    names: list[str] = []
    for arg in args:
        if arg.startswith("--") and len(arg) > 2:
            flags.add(arg)
        elif arg.startswith("-") and len(arg) > 1:
            flags.update("-" + ch for ch in arg[1:])
        else:
            names.append(arg)
    return flags, names


# --------------------------------------------------------------------------- ls / cd / pwd
def _scan_dir(path: Path, hidden: bool) -> list[tuple[str, bool, int, float]]:
    entries: list[tuple[str, bool, int, float]] = []
    with os.scandir(path) as it:
        for entry in it:
            name = entry.name
            if ws.is_internal_name(name) or ws.is_junk_name(name) or (name.startswith(".") and not hidden):
                continue
            try:
                if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                    continue  # links could point outside the workspace: never listed
                is_dir = entry.is_dir(follow_symlinks=False)
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            entries.append((name, is_dir, 0 if is_dir else st.st_size, st.st_mtime))
    entries.sort(key=lambda e: (not e[1], e[0].casefold()))
    return entries


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%d %b %H:%M")


@command("ls", "ls [-a] [folder]", "list a folder of your workspace (~ = data/workspace)", group="Files",
         aliases=("dir", "ll"))
async def _ls(shell: Shell, args: list[str], rest: str) -> None:
    flags, names = _flags(args)
    if len(names) > 1:
        raise ChatFallback()  # "ls of the best films?" reads like a sentence
    rel = virtual_path(shell.cwd, names[0] if names else "")
    target = absolute(rel)
    if target.is_file():
        st = target.stat()
        shell.out(f"-rw-  {size(st.st_size):>9}  {_stamp(st.st_mtime)}  {display(rel)}")
        return
    if not target.is_dir():
        raise ShellError(f"ls: cannot access '{display(rel)}': no such file or folder")
    entries = await asyncio.to_thread(_scan_dir, target, bool(flags & {"-a", "--all"}))
    files = [f"{rel}/{name}" if rel else name for name, is_dir, _, _ in entries if not is_dir]
    meta: dict[str, tuple[int, str]] = {}
    if files:
        rows = (await shell.db.execute(select(WorkspaceFile.path, WorkspaceFile.version_count,
                                              WorkspaceFile.scan_status)
                                       .where(WorkspaceFile.path.in_(files[:LS_MAX_ENTRIES]),
                                              WorkspaceFile.deleted.is_(False)))).all()
        meta = {r[0]: (int(r[1] or 0), r[2] or "") for r in rows}
    dirs = sum(1 for e in entries if e[1])
    total = sum(e[2] for e in entries)
    shell.out(f"{display(rel)}: {dirs} folder(s), {len(entries) - dirs} file(s), {size(total)}")
    if not entries:
        shell.out("(empty - add files on the Files page)")
    for name, is_dir, nbytes, mtime in entries[:LS_MAX_ENTRIES]:
        if is_dir:
            shell.out(f"drwx  {'-':>9}  {_stamp(mtime)}  {name}/")
            continue
        versions, scan = meta.get(f"{rel}/{name}" if rel else name, (0, ""))
        note = "  ".join(x for x in (f"v{versions}" if versions > 1 else "", scan if scan not in ("", "clean") else "")
                         if x)
        shell.out(f"-rw-  {size(nbytes):>9}  {_stamp(mtime)}  {name}{'  ' + note if note else ''}")
    if len(entries) > LS_MAX_ENTRIES:
        shell.out(f"… {len(entries) - LS_MAX_ENTRIES} more - narrow it down (ls <folder>) or open the Files page")


@command("cd", "cd [folder]", "change folder inside ~ (cd .. · cd ~ · cd documents/drafts)", group="Files")
async def _cd(shell: Shell, args: list[str], rest: str) -> None:
    if len(args) > 1:
        raise ChatFallback()
    rel = virtual_path(shell.cwd, args[0] if args else "~")
    if not absolute(rel).is_dir():
        raise ShellError(f"cd: {display(rel)}: no such folder")
    await save_cwd(shell.db, shell.session_digest, rel)
    shell.cwd = rel
    shell.client["cwd"] = display(rel)


@command("pwd", "pwd", "print the current folder", group="Files", noargs=True)
async def _pwd(shell: Shell, args: list[str], rest: str) -> None:
    shell.out(display(shell.cwd), "(~ is data/workspace - the only folder the terminal can see)")


# --------------------------------------------------------------------------- cat
def _decode(data: bytes) -> str | None:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        with contextlib.suppress(UnicodeDecodeError):
            return data.decode("utf-16")
        return None
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


@command("cat", "cat <file>", "print a text file of your workspace (up to 64 KB)", group="Files", aliases=("type",))
async def _cat(shell: Shell, args: list[str], rest: str) -> None:
    if not args:
        raise ShellError("usage: cat <file> - e.g. `cat text/todo.txt`")
    rel = virtual_path(shell.cwd, args[0])
    path = absolute(rel)
    if path.is_dir():
        raise ShellError(f"cat: {display(rel)}: is a folder - try `ls {args[0]}`")
    if not path.is_file():
        if len(args) > 1:
            raise ChatFallback()  # "cat videos are the best" is a sentence
        raise ShellError(f"cat: {display(rel)}: no such file")
    if ws.ext_of(path.name) in OFFICE_EXTS:
        raise ShellError(f"cat: {display(rel)}: an office document - open it in the Office app (/office)")
    nbytes = path.stat().st_size
    if nbytes > CAT_MAX_BYTES:
        raise ShellError(f"cat: {display(rel)} is {size(nbytes)} - the terminal shows text files up to "
                         f"{CAT_MAX_BYTES // 1024} KB (open it on the Files page)")
    text = _decode(await asyncio.to_thread(path.read_bytes))
    if text is None:
        raise ShellError(f"cat: {display(rel)}: not a text file - open it on the Files page")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    shell.out(*(lines[:CAT_MAX_LINES] or ["(empty file)"]))
    if len(lines) > CAT_MAX_LINES:
        shell.out(f"… {len(lines) - CAT_MAX_LINES} more line(s) - open it on the Files page")


# --------------------------------------------------------------------------- rm (approval) / trash / restore
async def _targets(shell: Shell, names: list[str], recursive: bool) -> tuple[list[WorkspaceFile], list[str]]:
    """Registered files the names point at (folders expand with -r) + problems to report."""
    found: dict[int, WorkspaceFile] = {}
    problems: list[str] = []
    for name in names:
        rel = virtual_path(shell.cwd, name)
        if not rel:
            raise ShellError(f"rm: refusing to touch '{name}' (the whole workspace). {OS_HINT} Use the Files page "
                             "to empty folders.")
        path = absolute(rel)
        if path.is_dir():
            if not recursive:
                problems.append(f"rm: {display(rel)} is a folder - use `rm -r {name}` to move everything in it")
                continue
            rows = (await shell.db.execute(select(WorkspaceFile).where(
                WorkspaceFile.path.startswith(rel + "/", autoescape=True), WorkspaceFile.deleted.is_(False))
                .order_by(WorkspaceFile.path).limit(RM_MAX_ITEMS + 1))).scalars().all()
            if not rows:
                problems.append(f"rm: {display(rel)} has no files that Files knows about - nothing to move")
            for row in rows:
                found[row.id] = row
            continue
        if not path.exists():
            problems.append(f"rm: {display(rel)}: no such file")
            continue
        row = (await shell.db.execute(select(WorkspaceFile).where(WorkspaceFile.path == rel,
                                                                  WorkspaceFile.deleted.is_(False)))).scalar()
        if row is None:
            problems.append(f"rm: {display(rel)} is not registered in Files yet - open the Files page (file check) "
                            "first")
            continue
        found[row.id] = row
    return list(found.values()), problems


@command("rm", "rm [-r] [-n] <file|folder>...", "move files to the recycle bin - asks for approval, never deletes",
         group="Files", aliases=("del",))
async def _rm(shell: Shell, args: list[str], rest: str) -> None:
    for arg in args:
        if looks_like_os_path(arg):
            raise ShellError(f"rm: {arg} is outside your workspace. {OS_HINT}")
    flags, names = _flags(args)
    if flags & {"-P", "--permanent", "--shred", "-u"}:
        raise ShellError("rm: permanent deletion is not possible from the terminal (nor by the AI) - files always go "
                         "to the recycle bin; empty it by hand in Files -> Recycle bin")
    if not names:
        raise ShellError("usage: rm [-r] [-n] <file|folder>... - moves to the recycle bin after you approve")
    recursive = bool(flags & {"-r", "-R", "--recursive"})
    rows, problems = await _targets(shell, names, recursive)
    shell.out(*problems)
    if not rows:
        raise ShellError("rm: nothing to move")
    if len(rows) > RM_MAX_ITEMS:
        raise ShellError(f"rm: more than {RM_MAX_ITEMS} files at once - narrow it down or use the Files page")
    total = sum(int(r.size or 0) for r in rows)
    listing = [f"{display(r.path)} ({size(r.size)})" for r in rows]
    head = f"rm will move {len(rows)} file(s), {size(total)}, to the recycle bin (nothing is erased):"
    shell.out(head, *(f"  {line}" for line in listing[:RM_PREVIEW_ITEMS]))
    if len(listing) > RM_PREVIEW_ITEMS:
        shell.out(f"  … and {len(listing) - RM_PREVIEW_ITEMS} more")
    if flags & {"-n", "--dry-run"}:
        shell.out("dry run (-n): nothing was changed")
        return
    summary = ("The terminal asks to move these files to the **recycle bin**. Nothing is erased: `restore <id>` in the "
               "terminal or Files -> Recycle bin brings them back.\n\n"
               + "\n".join(f"- `{display(r.path)}` ({size(r.size)})" for r in rows[:RM_PREVIEW_ITEMS])
               + (f"\n- … and {len(rows) - RM_PREVIEW_ITEMS} more" if len(rows) > RM_PREVIEW_ITEMS else ""))
    appr = await create_approval(
        "terminal.rm", f"Move {len(rows)} file(s) to the recycle bin", summary,
        payload={"file_ids": [r.id for r in rows], "user_id": shell.user.id},
        preview={"items": listing[:RM_PREVIEW_ITEMS]}, risk="medium", user_id=shell.user.id, skill="terminal",
        requires_password=False, double_confirm=False)
    shell.out(f"approval #{appr.id} is waiting: approve it in the dialog (any of your devices) - nothing moves until "
              "you do")


@approval_executor("terminal.rm")
async def _exec_rm(db: Any, approval: Any) -> dict[str, Any]:
    """Runs after the user approved. Each file is moved in its own short session: a failure (a locked file, a busy
    database) is reported for that file only and never rolls back - or expires - the approving request's session."""
    from app.db.session import get_sessionmaker

    payload = approval.payload or {}
    user_id = payload.get("user_id")
    moved: list[tuple[int, str]] = []
    failed: list[str] = []
    for file_id in [int(i) for i in payload.get("file_ids") or [] if str(i).isdigit()][:RM_MAX_ITEMS]:
        async with get_sessionmaker()() as own:
            row = await own.get(WorkspaceFile, file_id)
            if row is None or row.deleted:
                failed.append(f"#{file_id}: already gone")
                continue
            original = row.path
            try:
                row = await file_ops.trash_file(own, row, user_id=user_id, by="user")
            except Exception as exc:  # noqa: BLE001 - one file's failure never stops the others; reported per file
                failed.append(f"{display(original)}: {_why(exc)}")
                continue
            moved.append((row.id, original))
    for file_id, original in moved[:20]:
        await log_activity(f"rm: {display(original)} -> recycle bin (#{file_id}) · undo: restore {file_id}",
                           level="ok", source="terminal", user_id=user_id)
    if len(moved) > 20:
        await log_activity(f"rm: … and {len(moved) - 20} more moved to the recycle bin", level="ok",
                           source="terminal", user_id=user_id)
    for problem in failed[:20]:
        await log_activity(f"rm: not moved - {problem}", level="warn", source="terminal", user_id=user_id)
    return {"ok": not failed, "moved": len(moved), "failed": len(failed)}


@command("trash", "trash [ls]", "what is in the recycle bin (restore <id> puts an item back)", group="Files")
async def _trash(shell: Shell, args: list[str], rest: str) -> None:
    if args and args[0].lower() not in ("ls", "list"):
        raise ChatFallback()
    where = (WorkspaceFile.deleted.is_(True), WorkspaceFile.scan_status != "quarantined")
    total = int((await shell.db.execute(select(func.count()).select_from(WorkspaceFile).where(*where))).scalar_one())
    rows = (await shell.db.execute(select(WorkspaceFile).where(*where).order_by(WorkspaceFile.deleted_at.desc())
                                   .limit(TRASH_LIST_MAX))).scalars().all()
    if not rows:
        shell.out("the recycle bin is empty")
        return
    shell.out(f"recycle bin: {total} item(s)" + (f" - the {TRASH_LIST_MAX} newest:" if total > len(rows) else ":"))
    for r in rows:
        original = str((r.meta or {}).get("original_path") or r.name)
        shell.out(f"#{r.id:<5} {_clip(display(original), 60):<60} {size(r.size):>9}  deleted {ago(r.deleted_at)}")
    shell.out("restore <id> puts an item back · emptying the bin is manual-only: Files -> Recycle bin")


@command("restore", "restore <id>", "put a recycle-bin item back where it was", group="Files")
async def _restore(shell: Shell, args: list[str], rest: str) -> None:
    if not args:
        raise ShellError("usage: restore <id> - see `trash` for the ids")
    if len(args) > 1 or not args[0].lstrip("#").isdigit():
        raise ChatFallback()
    file_id = int(args[0].lstrip("#"))
    row = await shell.db.get(WorkspaceFile, file_id)
    if row is None or not row.deleted or row.scan_status == "quarantined":
        raise ShellError(f"restore: #{file_id} is not in the recycle bin (see `trash`)")
    try:
        row = await file_ops.restore_from_trash(shell.db, row, user_id=shell.user.id)
    except (file_ops.FileOpError, ws.PathRejected, OSError) as exc:
        with contextlib.suppress(Exception):
            await shell.db.rollback()
        raise ShellError(f"restore: {_why(exc)}") from exc
    shell.out(f"✓ restored #{row.id} -> {display(row.path)}")
