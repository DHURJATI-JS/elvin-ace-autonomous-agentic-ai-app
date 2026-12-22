"""Videos and images on the Docs page (/help), kept in ``docs/media``.

Convention, in README.md and docs/*.md: ``![Title](media/demo.webm)`` (relative to docs/) or
``![Title](docs/media/demo.webm)`` (relative to the project root, as GitHub shows README.md), optionally with a
leading ``./``. :func:`rewrite` turns each such embed - outside fenced code, inline code and headings - into the
plain link ``[Title](/help/media/demo.webm?embed=1)``: core/md.js renders it like any link (it still opens the file
without JavaScript) and app/static/js/pages/help-media.js swaps it for a muted ``<video controls>`` (.webm/.mp4) or a
lazy ``<img>`` (.gif/.webp/.png/.jpg/.jpeg). Anything else (other extensions, ``..``, URLs) is left untouched.

``GET /help/media/<name>`` (app/routers/help_docs.py) serves a file only when :func:`resolve` accepts the name:
1-3 plain path segments, a known extension, a real file inside docs/media (no traversal, no symlink out of the
folder), at most :data:`MAX_BYTES`, and leading bytes that match the extension.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.services import docs_index

MEDIA_TYPES: dict[str, str] = {
    ".webm": "video/webm", ".mp4": "video/mp4", ".gif": "image/gif", ".webp": "image/webp",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
}
MAX_BYTES = 512 * 1024 * 1024
MAX_SEGMENTS = 3
URL_PREFIX = "/help/media/"

_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}")
# Windows device names ("nul.webm" is the NUL device on older Windows builds): never a media file.
_DEVICE = re.compile(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?")
# The same fence rule as core/md.js and help-reflow.js: a line starting with 3+ backticks opens a block that runs
# to a line of at least as many backticks (or to the end).
_FENCE = re.compile(r"^(`{3,})")
_HEADING = re.compile(r"^#{1,4}\s")
# Code spans may run over soft-wrapped lines (help-reflow.js joins them before md.js pairs the backticks).
_CODE_SPAN = re.compile(r"`[^`]+`")
_EMBED = re.compile(r"!\[([^\]\n]{0,200})\]\(([^)\s]{1,800})\)")

_MAGIC = {
    ".webm": lambda h: h.startswith(b"\x1a\x45\xdf\xa3"),
    ".mp4": lambda h: h[4:8] == b"ftyp",
    ".gif": lambda h: h[:6] in (b"GIF87a", b"GIF89a"),
    ".webp": lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP",
    ".png": lambda h: h.startswith(b"\x89PNG\r\n\x1a\n"),
    ".jpg": lambda h: h.startswith(b"\xff\xd8\xff"),
    ".jpeg": lambda h: h.startswith(b"\xff\xd8\xff"),
}


def media_dir() -> Path:
    """``<project>/docs/media`` (``docs_index.ROOT`` is read on every call: tests point it at a tmp tree)."""
    return docs_index.ROOT / "docs" / "media"


def _extension(name: str) -> str | None:
    """The lower-case extension of a media name made of 1-3 plain segments, or ``None``."""
    parts = name.split("/") if isinstance(name, str) else []
    if not 1 <= len(parts) <= MAX_SEGMENTS:
        return None
    if not all(_SEGMENT.fullmatch(p) and not _DEVICE.fullmatch(p) for p in parts):
        return None
    base = parts[-1]
    ext = base[base.rfind("."):].lower() if "." in base else ""
    return ext if ext in MEDIA_TYPES else None


def resolve(name: str) -> tuple[Path, str] | None:
    """``(real path, content type)`` of ``docs/media/<name>``, or ``None`` when it must not be served."""
    ext = _extension(name)
    if ext is None:
        return None
    base = media_dir()
    try:
        root = base.resolve(strict=True)
        real = (base / name).resolve(strict=True)
        if real == root or not real.is_relative_to(root) or not real.is_file():
            return None  # a symlink (or junction) leading out of docs/media, or a folder
        if real.stat().st_size > MAX_BYTES:
            return None
        with real.open("rb") as fh:
            head = fh.read(16)
    except (OSError, RuntimeError, ValueError):
        return None
    return (real, MEDIA_TYPES[ext]) if _MAGIC[ext](head) else None


def _media_name(target: str) -> str | None:
    """``media/x.webm``, ``docs/media/x.webm`` or ``./...`` -> ``x.webm``; anything else -> ``None``."""
    t = target.removeprefix("./")
    t = t.removeprefix("docs/")
    if not t.startswith("media/"):
        return None
    name = t[len("media/"):]
    return name if _extension(name) else None


def _embed(m: re.Match[str]) -> str:
    name = _media_name(m.group(2))
    if name is None:
        return m.group(0)
    title = m.group(1).strip() or name.rsplit("/", 1)[-1]
    return f"[{title}]({URL_PREFIX}{name}?embed=1)"


def _rewrite_text(text: str) -> str:
    if "![" not in text:
        return text
    out: list[str] = []
    last = 0
    for code in _CODE_SPAN.finditer(text):
        out.append(_EMBED.sub(_embed, text[last:code.start()]))
        out.append(code.group(0))
        last = code.end()
    out.append(_EMBED.sub(_embed, text[last:]))
    return "".join(out)


def rewrite(markdown: str) -> str:
    """The document with every docs/media embed turned into a ``/help/media/<name>?embed=1`` link (see the module
    docstring). Text without such embeds comes back unchanged, byte for byte."""
    if "![" not in markdown:
        return markdown
    lines = markdown.split("\n")
    out: list[str] = []
    para: list[str] = []  # the current run of lines between blank lines, fences and headings

    def flush() -> None:
        if para:
            out.append(_rewrite_text("\n".join(para)))
            para.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        fence = _FENCE.match(line)
        if fence:
            flush()
            closer = re.compile(f"^{fence.group(1)}`*\\s*$")
            out.append(line)
            i += 1
            while i < len(lines):
                out.append(lines[i])
                i += 1
                if closer.match(out[-1]):
                    break
            continue
        if not line.strip() or _HEADING.match(line):
            flush()  # headings stay as written: their anchors are what docs_index indexed
            out.append(line)
        else:
            para.append(line)
        i += 1
    flush()
    return "\n".join(out)
