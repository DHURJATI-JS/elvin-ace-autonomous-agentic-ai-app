"""File-system helpers shared by the coding agent: atomic writes with fsync, hashing, per-project locks and
"finish this blocking step even if the task is cancelled" (so a Stop can never leave a half-written file)."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import os
import secrets
import time
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from app.core.config import get_settings

T = TypeVar("T")


def code_data_root() -> Path:
    """data/code - blobs, manifests, journals, sandbox caches, load-test runs (outside the workspace)."""
    root = (get_settings().DATA_DIR / "code").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(chunk):
            h.update(block)
    return h.hexdigest()


def fsync_dir(path: Path) -> None:
    """Make a rename/creation in ``path`` durable (POSIX only; Windows has no directory handles for this)."""
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _replace(src: Path, dst: Path) -> None:
    # Windows: an editor, indexer or virus scanner may hold the target for a moment.
    for attempt in range(6):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.05 * (attempt + 1))


def atomic_write(path: Path, data: bytes) -> None:
    """Write ``data`` to a temp file next to ``path``, fsync it, then atomically replace ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".~elvin-{secrets.token_hex(6)}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _replace(tmp, path)
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()
    fsync_dir(path.parent)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write(path, text.encode("utf-8"))


# ------------------------------------------------------------------ locks
_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Any, asyncio.Lock]] = weakref.WeakKeyDictionary()


def project_lock(project_id: int) -> asyncio.Lock:
    """One lock per project and event loop: applying, restoring and stopping never interleave."""
    loop = asyncio.get_running_loop()
    locks = _LOCKS.setdefault(loop, {})
    lock = locks.get(project_id)
    if lock is None:
        lock = locks[project_id] = asyncio.Lock()
    return lock


async def run_uncancellable(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run blocking ``fn`` in a thread and wait for it even if the caller is cancelled meanwhile.

    The cancellation is re-raised only after the thread finished, so a journal apply or restore always
    completes (or rolls back) before a Stop proceeds."""
    task = asyncio.ensure_future(asyncio.to_thread(functools.partial(fn, *args, **kwargs)))
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})  # unlike wait_for, never cancels the thread's task
        except asyncio.CancelledError:
            cancelled = True  # remember, keep waiting for the thread
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError()
    return result


def is_text_bytes(data: bytes) -> bool:
    """UTF-8 text without NUL bytes (binary files are never shown in diffs or the editor)."""
    if b"\x00" in data[:8192]:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True
