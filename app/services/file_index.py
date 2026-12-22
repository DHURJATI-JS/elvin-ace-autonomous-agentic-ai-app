"""Semantic search over workspace files.

Indexing (background job ``files.index``, queued after every save/upload/restore/move):
    text extraction (txt/md/code/csv/json/html, docx via python-docx, xlsx via openpyxl, pptx via python-pptx,
    pdf via pypdf, odt/ods/odp, rtf, ipynb and the office module's edoc/esheet/eslides) -> ~1200-character chunks
    with 200 characters of overlap, cut at paragraph/sentence boundaries -> ``FileChunk`` rows (text encrypted at
    rest) with embeddings from ``vectors.embed_documents``. Chunk 0 always describes the file (name, folder, type),
    so pictures, music and other binary files are found by name/meaning too. When the embedding server is down the
    vectors stay NULL and search falls back to lexical ranking.

Search: ``vectors.hybrid_search(task="file")`` over the chunks (vector candidates re-scored with BM25, RRF fused)
fused again with file-name/folder matches; one result per file with its best snippet.

Office containers are zip files: they are checked for zip bombs before any parser opens them.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import html
import json
import logging
import re
import zipfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker
from app.models.files import FileChunk, WorkspaceFile
from app.services import file_ops, vectors
from app.services import workspace as ws
from app.services.queue import JobContext, job_handler
from app.services.realtime import sync

logger = logging.getLogger(__name__)
logging.getLogger("pypdf").setLevel(logging.ERROR)  # malformed PDFs are common; their warnings are noise

CHUNK_CHARS = 1200
CHUNK_OVERLAP = 200
MAX_CHUNKS_PER_FILE = 300
MAX_INDEX_CHARS = CHUNK_CHARS * MAX_CHUNKS_PER_FILE
MAX_TEXT_BYTES = 8 * 1024 * 1024  # bytes of a text file read for indexing / previews
PDF_MAX_PAGES = 300
SHEET_MAX_ROWS = 5000
MEMBER_MAX_BYTES = 32 * 1024 * 1024  # one XML part of an ODF document
SEARCH_MIN_SIMILARITY = 0.2  # vector-only matches weaker than this are dropped (lexical matches always count)

_TAG = re.compile(r"<[^>]+>")
_SCRIPT = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_SPACES = re.compile(r"[ \t\f\v]+")
_BLANKS = re.compile(r"\n{3,}")


# ------------------------------------------------------------------------------------------------ decoding
def decode_text_info(data: bytes) -> tuple[str | None, str]:
    """(text, encoding) - encoding is "utf-8", "utf-8-sig", "utf-16" or "cp1252"; text is None for binary data."""
    if data.startswith(codecs.BOM_UTF8):
        return data[3:].decode("utf-8", "replace"), "utf-8-sig"
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", "replace"), "utf-16"
    if b"\x00" in data[:8192]:
        return None, ""
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError as exc:
        if exc.start >= len(data) - 3:  # a multi-byte character cut by a size cap
            return data.decode("utf-8", "replace"), "utf-8"
    if not file_ops.looks_like_text(data[:8192]):
        return None, ""
    return data.decode("cp1252", "replace"), "cp1252"


def decode_text(data: bytes) -> str | None:
    return decode_text_info(data)[0]


def read_text_file(path: Path, max_bytes: int = MAX_TEXT_BYTES) -> tuple[str | None, str, bool]:
    """(text, encoding, truncated) of a text file, reading at most ``max_bytes``."""
    with open(path, "rb") as fh:
        data = fh.read(max_bytes + 1)
    truncated = len(data) > max_bytes
    text, encoding = decode_text_info(data[:max_bytes])
    return text, encoding, truncated


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(_SPACES.sub(" ", line).rstrip() for line in text.split("\n"))
    return _BLANKS.sub("\n\n", text).strip()


def html_to_text(source: str) -> str:
    return html.unescape(_TAG.sub(" ", _SCRIPT.sub(" ", source)))


# ------------------------------------------------------------------------------------------------ extraction
def _zip_safe(path: Path, ext: str) -> bool:
    with open(path, "rb") as fh:
        problem = file_ops.zip_problem(fh, ext)
    if problem:
        logger.info("not indexing %s: %s", path.name, problem)
    return problem is None


def _docx(path: Path) -> str:
    from docx import Document

    document = Document(str(path))
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def _xlsx(path: Path, max_chars: int) -> str:
    from openpyxl import load_workbook

    book = load_workbook(str(path), read_only=True, data_only=True)
    out: list[str] = []
    total = rows_seen = 0
    try:
        for sheet in book.worksheets:
            out.append(f"# Sheet: {sheet.title}")
            for row in sheet.iter_rows(values_only=True):
                values = ["" if v is None else str(v) for v in row]
                while values and values[-1] == "":
                    values.pop()
                if any(values):
                    line = " | ".join(values)
                    out.append(line)
                    total += len(line)
                rows_seen += 1
                if rows_seen >= SHEET_MAX_ROWS or total >= max_chars:
                    return "\n".join(out)
    finally:
        book.close()
    return "\n".join(out)


def _pptx_shapes(shapes: Any) -> Iterator[str]:
    for shape in shapes:
        if getattr(shape, "shape_type", None) == 6 and hasattr(shape, "shapes"):  # MSO_SHAPE_TYPE.GROUP
            yield from _pptx_shapes(shape.shapes)
            continue
        if getattr(shape, "has_text_frame", False) and shape.has_text_frame:
            yield shape.text_frame.text
        if getattr(shape, "has_table", False) and shape.has_table:
            for row in shape.table.rows:
                yield " | ".join(cell.text for cell in row.cells)


def _pptx(path: Path) -> str:
    from pptx import Presentation

    deck = Presentation(str(path))
    slides: list[str] = []
    for number, slide in enumerate(deck.slides, 1):
        texts = [t for t in _pptx_shapes(slide.shapes) if t and t.strip()]
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text if slide.notes_slide.notes_text_frame else ""
            if notes.strip():
                texts.append(f"Notes: {notes}")
        slides.append(f"# Slide {number}\n" + "\n".join(texts))
    return "\n\n".join(slides)


def _pdf(path: Path, max_chars: int) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:  # noqa: BLE001 - pypdf raises many types; password-protected: nothing to index
            return ""
    out: list[str] = []
    total = 0
    for number, page in enumerate(reader.pages):
        if number >= PDF_MAX_PAGES or total >= max_chars:
            break
        try:
            text = page.extract_text() or ""
        except Exception:  # noqa: BLE001 - one broken page (any parser error) must not stop the rest
            text = ""
        out.append(text)
        total += len(text)
    return "\n\n".join(out)


def _odf(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        if "content.xml" not in archive.namelist():
            return ""
        with archive.open("content.xml") as member:
            data = member.read(MEMBER_MAX_BYTES)
    source = data.decode("utf-8", "replace")
    source = re.sub(r"</text:(p|h)>", "\n", source)
    return html_to_text(source)


def _rtf(source: str) -> str:
    text = re.sub(r"\\'([0-9a-fA-F]{2})", lambda m: bytes([int(m.group(1), 16)]).decode("cp1252", "replace"), source)
    text = re.sub(r"\\par[d]?\b", "\n", text)
    text = re.sub(r"\{\\\*[^{}]*\}", " ", text)
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", " ", text)
    return text.replace("{", " ").replace("}", " ")


def _json_strings(value: Any, out: list[str], depth: int = 0) -> None:
    if depth > 40 or len(out) > 20000:
        return
    if isinstance(value, str):
        stripped = value.strip()
        if len(stripped) >= 2 and not (len(stripped) > 200 and " " not in stripped):  # skip ids / base64 blobs
            out.append(stripped)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in ("id", "type", "style", "class", "src", "href", "data", "image", "b64"):
                continue
            _json_strings(item, out, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _json_strings(item, out, depth + 1)


def extract_text(path: Path, name: str, *, max_chars: int = MAX_INDEX_CHARS) -> str:
    """Plain text of a workspace file for search and previews ("" when there is none). Runs in a worker thread."""
    ext = ws.ext_of(name)
    text = ""
    if ext in ("docx", "xlsx", "pptx", "odt", "ods", "odp"):
        if not _zip_safe(path, ext):
            return ""
        if ext == "docx":
            text = _docx(path)
        elif ext == "xlsx":
            text = _xlsx(path, max_chars)
        elif ext == "pptx":
            text = _pptx(path)
        else:
            text = _odf(path)
    elif ext == "pdf":
        text = _pdf(path, max_chars)
    elif ext in file_ops.TEXT_EXTS or ext == "rtf" or ws.category_for(name) in ("text", "code"):
        raw, _encoding, _truncated = read_text_file(path)
        if raw is None:
            return ""
        if ext in ("html", "htm"):
            text = html_to_text(raw)
        elif ext == "rtf":
            text = _rtf(raw)
        elif ext == "ipynb":
            with contextlib.suppress(ValueError):
                notebook = json.loads(raw)
                cells = notebook.get("cells") or []
                raw = "\n\n".join("".join(c.get("source") or []) if isinstance(c.get("source"), list)
                                  else str(c.get("source") or "") for c in cells if isinstance(c, dict))
            text = raw
        elif ext in ("edoc", "esheet", "eslides"):
            try:
                strings: list[str] = []
                _json_strings(json.loads(raw), strings)
                text = "\n".join(strings)
            except ValueError:
                text = html_to_text(raw) if "<" in raw else raw
        else:
            text = raw
    return _tidy(text)[:max_chars]


# ------------------------------------------------------------------------------------------------ chunking
def chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP,
               max_chunks: int = MAX_CHUNKS_PER_FILE) -> list[str]:
    """~``size``-character chunks overlapping by ``overlap``, cut at a paragraph, line, sentence or word boundary."""
    text = text.strip()
    if not text:
        return []
    chunks: list[str] = []
    start = 0
    length = len(text)
    while start < length and len(chunks) < max_chunks:
        end = min(length, start + size)
        if end < length:
            window = text[start:end]
            for sep in ("\n\n", "\n", ". ", "! ", "? ", "; ", ", ", " "):
                cut = window.rfind(sep)
                if cut >= size * 0.5:
                    end = start + cut + len(sep)
                    break
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= length:
            break
        start = max(end - overlap, start + 1)
        # do not start in the middle of a word
        while 0 < start < length and not text[start - 1].isspace() and start < end:
            start += 1
    return chunks


# ------------------------------------------------------------------------------------------------ indexing
def lock_file_row(file_id: int) -> Any:
    """SELECT ... FOR UPDATE of the file's row, taken before its chunks are replaced.

    Every other writer (moving to the recycle bin, purge, project and folder deletes) changes the file's row first and
    its chunks second. The indexer used to do it the other way round, so Postgres found deadlocks under load: the
    stress run got HTTP 500 from DELETE /api/office/files/{id}, and two index jobs for one file deadlocked too. With
    the same order everywhere, concurrent writers of one file simply wait for each other. SQLite ignores FOR UPDATE."""
    return select(WorkspaceFile).where(WorkspaceFile.id == file_id).with_for_update()


async def index_file(file_id: int, *, force: bool = False) -> dict[str, Any]:
    """(Re)build the search chunks of one file. Skips files that did not change since the last index."""
    async with get_sessionmaker()() as db:
        row = await db.get(WorkspaceFile, file_id)
        if row is None or row.deleted:
            return {"indexed": False, "reason": "gone"}
        meta = row.meta or {}
        if not force and row.indexed and meta.get("indexed_sha") == row.sha256:
            return {"indexed": False, "reason": "unchanged"}
        name, rel, category, sha = row.name, row.path, row.category, row.sha256
    text = ""
    try:
        path = ws.resolve(rel)
        if path.is_file():
            text = await asyncio.wait_for(asyncio.to_thread(extract_text, path, name), timeout=300)
    except Exception as exc:  # noqa: BLE001 - corrupt documents (any parser error) are still indexed by name
        logger.info("text extraction failed for %s: %s", rel, exc)
        text = ""
    folder = rel.rpartition("/")[0]
    label = ws.CATEGORY_LABELS.get(category, category)
    pieces = [f"File: {name}\nFolder: {folder}\nType: {label} ({ws.ext_of(name) or 'no extension'})",
              *chunk_text(text)]
    embeddings = await vectors.embed_documents(pieces, titles=[name] * len(pieces), background=True)
    async with get_sessionmaker()() as db:
        row = (await db.execute(lock_file_row(file_id))).scalar_one_or_none()
        if row is None or row.deleted or row.sha256 != sha:
            return {"indexed": False, "reason": "changed meanwhile"}
        if not force and row.indexed and (row.meta or {}).get("indexed_sha") == sha:
            return {"indexed": False, "reason": "unchanged"}  # another job indexed it while this one was embedding
        await db.execute(delete(FileChunk).where(FileChunk.file_id == file_id))
        for number, (piece, vector) in enumerate(zip(pieces, embeddings, strict=True)):
            db.add(FileChunk(file_id=file_id, chunk_no=number, text=piece, embedding=vector))
        row.indexed = True
        row.meta = {**(row.meta or {}), "indexed_sha": sha, "chunks": len(pieces) - 1, "text_chars": len(text),
                    "embedded": any(v is not None for v in embeddings)}
        await db.commit()
    return {"indexed": True, "chunks": len(pieces)}


@job_handler("files.index", lane="background", timeout_s=1800, max_attempts=2, title="Index files for search")
async def index_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    ids = [int(i) for i in (payload.get("file_ids") or ([payload["file_id"]] if payload.get("file_id") else []))]
    force = bool(payload.get("force"))
    stats = {"indexed": 0, "skipped": 0, "failed": 0, "chunks": 0}
    for number, file_id in enumerate(ids, 1):
        ctx.check_cancel()
        try:
            result = await index_file(file_id, force=force)
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the batch
            logger.warning("indexing file %s failed: %s", file_id, exc)
            stats["failed"] += 1
            continue
        if result.get("indexed"):
            stats["indexed"] += 1
            stats["chunks"] += int(result.get("chunks", 0))
        else:
            stats["skipped"] += 1
        if len(ids) > 1 and (number % 10 == 0 or number == len(ids)):
            await ctx.progress(number / len(ids), f"Indexed {number}/{len(ids)} files for semantic search")
    if stats["indexed"]:
        await sync(ctx.user_id, "file", "indexed", None, {"ids": ids})
    return stats


# ------------------------------------------------------------------------------------------------ search
def snippet(text: str, query: str, width: int = 240) -> str:
    """The part of ``text`` around the first query word (the file-description chunk is shown as is)."""
    flat = " ".join(text.split())
    words = vectors.tokens(query)
    low = flat.lower()
    pos = min((low.find(w) for w in words if low.find(w) >= 0), default=-1)
    if pos < 0:
        return flat[:width] + ("…" if len(flat) > width else "")
    start = max(0, pos - width // 3)
    piece = flat[start:start + width]
    return ("…" if start else "") + piece + ("…" if start + width < len(flat) else "")


async def search_files(db: AsyncSession, query: str, *, category: str | None = None, project_id: int | None = None,
                       limit: int = 10, snippets: bool = True) -> list[dict[str, Any]]:
    """Files best matching ``query`` (meaning of their content + their names/folders), best first."""
    query = " ".join((query or "").split())[:500]
    if not query:
        return []
    limit = max(1, min(int(limit), 50))
    filters = [WorkspaceFile.deleted.is_(False)]
    if category:
        filters.append(WorkspaceFile.category == category)
    if project_id is not None:
        filters.append(WorkspaceFile.project_id == project_id)
    active = select(WorkspaceFile.id).where(*filters)
    hits = await vectors.hybrid_search(db, FileChunk, query, task="file", text_of=lambda c: c.text,
                                       k=max(limit * 4, 24), where=[FileChunk.file_id.in_(active)],
                                       min_score=SEARCH_MIN_SIMILARITY)
    content_rank: list[int] = []
    best: dict[int, str] = {}
    for chunk, _score in hits:
        if chunk.file_id not in best:
            content_rank.append(chunk.file_id)
            best[chunk.file_id] = chunk.text
    words = [w for w in vectors.tokens(query) if len(w) >= 2][:8]
    name_rank: list[int] = []
    bonus: dict[int, float] = {}
    if words:
        conditions = [WorkspaceFile.path.icontains(w, autoescape=True) for w in words]
        rows = (await db.execute(select(WorkspaceFile).where(*filters, or_(*conditions))
                                 .order_by(WorkspaceFile.updated_at.desc()).limit(300))).scalars().all()
        phrase = query.lower()

        def name_score(row: WorkspaceFile) -> tuple[int, int, int]:
            name = row.name.lower()
            return (int(phrase in name), sum(w in name for w in words), sum(w in row.path.lower() for w in words))

        scored = sorted(rows, key=name_score, reverse=True)
        name_rank = [r.id for r in scored if name_score(r)[1] or name_score(r)[2] > 1]
        for row in scored:
            in_name = name_score(row)
            # The file asked for by (part of) its name beats any content match; then more name words win.
            bonus[row.id] = (1.0 if in_name[0] else 0.0) + 0.004 * in_name[1] / len(words)
    fused = vectors.rrf([content_rank, name_rank] if name_rank else [content_rank])
    for file_id, extra in bonus.items():
        if file_id in fused:
            fused[file_id] += extra
    if not fused:
        return []
    top = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    rows_by_id = {r.id: r for r in (await db.execute(select(WorkspaceFile).where(
        WorkspaceFile.id.in_([fid for fid, _ in top])))).scalars()}
    results: list[dict[str, Any]] = []
    content_ids, name_ids = set(content_rank), set(name_rank)
    for file_id, score in top:
        row = rows_by_id.get(file_id)
        if row is None:
            continue
        item = file_ops.file_dict(row)
        item["score"] = round(score, 5)
        item["match"] = ("content+name" if file_id in content_ids and file_id in name_ids
                         else "content" if file_id in content_ids else "name")
        if snippets:
            item["snippet"] = snippet(best[file_id], query) if file_id in best else ""
        results.append(item)
    return results


def zip_listing(path: Path, limit: int = 300) -> dict[str, Any]:
    """Names in a zip archive (central directory only - nothing is extracted); unsafe names are flagged."""
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
    entries = []
    unsafe_any = False
    for info in infos[:limit]:
        name = info.filename.replace("\\", "/")
        unsafe = name.startswith("/") or ".." in PurePosixPath(name).parts or ":" in name
        unsafe_any = unsafe_any or unsafe
        entries.append({"name": info.filename, "size": info.file_size, "compressed": info.compress_size,
                        "dir": info.is_dir(), "unsafe": unsafe})
    return {"count": len(infos), "entries": entries, "truncated": len(infos) > limit,
            "total": sum(i.file_size for i in infos), "unsafe": unsafe_any}
