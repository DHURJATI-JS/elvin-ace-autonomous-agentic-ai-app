"""Export / import dispatch for office files (Word, Excel, PowerPoint, CSV, Markdown, native JSON).

* :func:`export_bytes` turns native content into a downloadable file (images are pre-loaded from the workspace).
* :func:`import_bytes` turns an uploaded file into native content; embedded pictures are stored in the workspace
  ``images/`` folder and referenced as ``/api/office/media/<id>``.
Heavy work (python-docx / openpyxl / python-pptx) runs in a worker thread.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.office import model, store
from app.services.office.model import OfficeFormatError

EXPORT_FORMATS: dict[str, dict[str, tuple[str, str]]] = {
    # kind -> format -> (mime, extension)
    "doc": {"docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx"),
            "md": ("text/markdown; charset=utf-8", "md"), "txt": ("text/plain; charset=utf-8", "txt"),
            "edoc": ("application/json", "edoc")},
    "sheet": {"xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
              "csv": ("text/csv; charset=utf-8", "csv"), "esheet": ("application/json", "esheet")},
    "slides": {"pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", "pptx"),
               "md": ("text/markdown; charset=utf-8", "md"), "eslides": ("application/json", "eslides")},
}
NATIVE_ALIASES = {"json": None, "native": None}
IMPORT_KINDS = {"docx": "doc", "md": "doc", "markdown": "doc", "txt": "doc", "xlsx": "sheet",
                "csv": "sheet", "tsv": "sheet", "pptx": "slides", "edoc": "doc", "esheet": "sheet",
                "eslides": "slides"}
MAX_IMPORT_BYTES = 40 * 1024 * 1024


def export_formats(kind: str) -> list[str]:
    return list(EXPORT_FORMATS.get(kind, {}))


async def export_bytes(db: AsyncSession, kind: str, content: dict[str, Any], fmt: str, *,
                       sheet: int | None = None) -> tuple[bytes, str, str]:
    """(data, mime, extension) for ``content`` exported as ``fmt``."""
    fmt = (fmt or "").lower()
    if fmt in NATIVE_ALIASES:
        fmt = model.KINDS[kind]["ext"]
    spec = EXPORT_FORMATS.get(kind, {}).get(fmt)
    if spec is None:
        raise store.OfficeError(f"cannot export a {model.KINDS[kind]['label'].lower()} as {fmt!r} "
                                f"(choose {', '.join(export_formats(kind))})")
    mime, ext = spec
    if fmt == model.KINDS[kind]["ext"]:
        return json.dumps(content, ensure_ascii=False, indent=1).encode("utf-8"), mime, ext
    if kind == "doc":
        if fmt == "docx":
            from app.services.office import docx_io

            media = await store.gather_media(db, model.collect_srcs(kind, content))
            return await asyncio.to_thread(docx_io.export_docx, content, media), mime, ext
        if fmt == "md":
            return doc_to_markdown(content).encode("utf-8"), mime, ext
        return model.plain_text(kind, content).encode("utf-8"), mime, ext
    if kind == "sheet":
        from app.services.office import xlsx_io

        if fmt == "xlsx":
            media = await store.gather_media(db, model.collect_srcs(kind, content))
            return await asyncio.to_thread(xlsx_io.export_xlsx, content, media), mime, ext
        text = await asyncio.to_thread(xlsx_io.export_csv, content, sheet)
        return ("﻿" + text).encode("utf-8"), mime, ext
    if fmt == "pptx":
        from app.services.office import pptx_io

        media = await store.gather_media(db, model.collect_srcs(kind, content))
        return await asyncio.to_thread(pptx_io.export_pptx, content, media), mime, ext
    return slides_to_markdown(content).encode("utf-8"), mime, ext


def kind_for_upload(filename: str, kind_hint: str | None = None) -> tuple[str, str]:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    kind = IMPORT_KINDS.get(ext)
    if kind is None:
        raise store.OfficeError("Unsupported file type - import .docx, .md, .txt, .xlsx, .csv, .tsv, .pptx or an "
                                "Elvin office file.", 415)
    if kind_hint and kind_hint != kind:
        raise store.OfficeError(f"A .{ext} file becomes a {model.KINDS[kind]['label'].lower()}, "
                                f"not a {model.KINDS[kind_hint]['label'].lower()}.", 415)
    return kind, ext


async def import_bytes(db: AsyncSession, data: bytes, filename: str, *, kind_hint: str | None = None,
                       origin: str = "import", scan_status: str | None = None,
                       user_id: int | None = None) -> tuple[str, dict[str, Any], list[int]]:
    """(kind, native content, ids of stored images). Raises OfficeError for unsupported / broken files."""
    kind, ext = kind_for_upload(filename, kind_hint)
    title = re.sub(r"[_-]+", " ", filename.rsplit(".", 1)[0]).strip()[:120] or "Imported"
    images: list[dict[str, Any]] = []
    try:
        if ext in ("edoc", "esheet", "eslides"):
            content = json.loads(data.decode("utf-8-sig"))
        elif ext == "docx":
            from app.services.office import docx_io

            content, images = await asyncio.to_thread(docx_io.import_docx, data, title=title)
        elif ext in ("md", "markdown", "txt"):
            content = markdown_to_doc(data.decode("utf-8-sig", errors="replace"), title=title,
                                      plain=ext == "txt")
        elif ext == "xlsx":
            from app.services.office import xlsx_io

            content = await asyncio.to_thread(xlsx_io.import_xlsx, data, title=title)
        elif ext in ("csv", "tsv"):
            from app.services.office import xlsx_io

            content = await asyncio.to_thread(xlsx_io.import_csv, data, title=title)
        else:
            from app.services.office import pptx_io

            content, images = await asyncio.to_thread(pptx_io.import_pptx, data, title=title)
    except store.OfficeError:
        raise
    except Exception as exc:  # corrupt / unexpected files: a clear message, never a 500
        raise store.OfficeError(f"Could not read {filename}: {type(exc).__name__}: {str(exc)[:200]}", 422) from exc
    stored: list[int] = []
    mapping: dict[str, str | None] = {}
    for img in images[:200]:
        key = f"pending:{img['key']}"
        try:
            wf = await store.store_binary(db, folder="images", name=f"{img.get('name') or title}.{img['ext']}",
                                          data=img["data"], mime=store.IMAGE_MIME.get(img["ext"], "image/png"),
                                          origin=origin, author="user", note=f"Imported from {filename}"[:300],
                                          scan_status=scan_status, user_id=user_id)
            stored.append(wf.id)
            mapping[key] = store.media_url(wf.id)
        except Exception:  # noqa: BLE001 - a picture that cannot be stored is dropped; the import goes on
            mapping[key] = None
    model.replace_srcs(kind, content, mapping)
    # any placeholder left (e.g. more than 200 pictures) is dropped
    leftovers = {s: None for s in model.collect_srcs(kind, content) if s.startswith("pending:")}
    if leftovers:
        model.replace_srcs(kind, content, leftovers)
    try:
        model.validate(kind, content)
    except OfficeFormatError as exc:
        if stored:
            await store.purge_created(db, stored)
        raise store.OfficeError(f"The imported file could not be converted: {exc}", 422) from exc
    return kind, content, stored


# --------------------------------------------------------------------------- Markdown (documents, slide outlines)
def _md_runs(runs: list[dict[str, Any]]) -> str:
    out = []
    for r in runs or []:
        t = str(r.get("t", ""))
        if not t:
            continue
        core = t.strip()
        if not core:
            out.append(t)
            continue
        lead = t[: len(t) - len(t.lstrip())]
        trail = t[len(t.rstrip()):]
        if r.get("b") and r.get("i"):
            core = f"***{core}***"
        elif r.get("b"):
            core = f"**{core}**"
        elif r.get("i"):
            core = f"*{core}*"
        if r.get("s"):
            core = f"~~{core}~~"
        if r.get("href"):
            core = f"[{core}]({r['href']})"
        out.append(lead + core + trail)
    return "".join(out)


def doc_to_markdown(doc: dict[str, Any]) -> str:
    lines: list[str] = []
    for b in doc.get("blocks", []):
        t = b.get("type")
        if t == "heading":
            lines += ["#" * int(b.get("level", 1)) + " " + _md_runs(b.get("runs")), ""]
        elif t == "paragraph":
            lines += [_md_runs(b.get("runs")), ""]
        elif t == "quote":
            lines += ["> " + _md_runs(b.get("runs")), ""]
        elif t == "list":
            for n, item in enumerate(b.get("items", []), 1):
                pad = "  " * int(item.get("level", 0))
                lines.append(f"{pad}{f'{n}.' if b.get('ordered') else '-'} {_md_runs(item.get('runs'))}")
            lines.append("")
        elif t == "table":
            rows = [[_md_runs(c.get("runs")).replace("|", "\\|") for c in r] for r in b.get("rows", [])]
            if rows:
                lines.append("| " + " | ".join(rows[0]) + " |")
                lines.append("|" + "---|" * len(rows[0]))
                lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
                lines.append("")
        elif t == "image":
            lines += [f"![{b.get('caption') or b.get('alt') or 'image'}]({b.get('src', '')})", ""]
        elif t in ("divider", "pagebreak"):
            lines += ["---", ""]
        elif t == "drawing":
            text = [model.paras_text(e.get("paras"), " ") for e in b.get("elements", []) if e.get("paras")]
            if any(text):
                lines += ["_Drawing: " + " · ".join(x for x in text if x) + "_", ""]
    return "\n".join(lines).strip() + "\n"


def slides_to_markdown(deck: dict[str, Any]) -> str:
    lines = [f"# {deck.get('title', 'Presentation')}", ""]
    for n, s in enumerate(deck.get("slides", []), 1):
        title = next((model.paras_text(e.get("paras"), " ") for e in s.get("elements", []) if e.get("role") == "title"
                      and e.get("paras")), "") or f"Slide {n}"
        lines += [f"## {n}. {title}", ""]
        for e in s.get("elements", []):
            if e.get("type") == "table" and e.get("rows"):  # a Markdown table (first row = header)
                rows = [[_md_runs(c.get("runs")).replace("|", "\\|").replace("\n", " ") for c in r] for r in e["rows"]]
                width = max(len(r) for r in rows)
                rows = [r + [""] * (width - len(r)) for r in rows]
                lines += ["", "| " + " | ".join(rows[0]) + " |", "|" + " --- |" * width]
                lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
                lines.append("")
                continue
            if e.get("role") == "title" or not e.get("paras"):
                continue
            for p in e["paras"]:
                txt = _md_runs(p.get("runs"))
                if txt.strip():
                    lines.append(("- " if p.get("bullet") else "") + txt)
        if s.get("notes"):
            lines += ["", "> Notes: " + s["notes"].replace("\n", " ")]
        lines.append("")
    return "\n".join(lines).strip() + "\n"


_MD_INLINE = re.compile(r"(\*\*\*[^*]+\*\*\*|\*\*[^*]+\*\*|\*[^*\s][^*]*\*|~~[^~]+~~|\[[^\]]+\]\([^)\s]+\)|`[^`]+`)")


def md_runs(text: str) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    pos = 0
    for m in _MD_INLINE.finditer(text):
        if m.start() > pos:
            runs.append({"t": text[pos:m.start()]})
        tok = m.group(0)
        if tok.startswith("***"):
            runs.append({"t": tok[3:-3], "b": True, "i": True})
        elif tok.startswith("**"):
            runs.append({"t": tok[2:-2], "b": True})
        elif tok.startswith("~~"):
            runs.append({"t": tok[2:-2], "s": True})
        elif tok.startswith("`"):
            runs.append({"t": tok[1:-1], "f": "mono"})
        elif tok.startswith("["):
            label, _, url = tok[1:-1].partition("](")
            run: dict[str, Any] = {"t": label}
            if re.match(model.HREF_PATTERN, url):
                run["href"] = url
            runs.append(run)
        else:
            runs.append({"t": tok[1:-1], "i": True})
        pos = m.end()
    if pos < len(text):
        runs.append({"t": text[pos:]})
    return [r for r in runs if r["t"]]


def markdown_to_doc(text: str, *, title: str, plain: bool = False) -> dict[str, Any]:
    doc = model.new_content("doc", title)
    blocks: list[dict[str, Any]] = []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    i = 0
    para: list[str] = []

    def flush() -> None:
        if para:
            joined = " ".join(p.strip() for p in para).strip()
            if joined:
                blocks.append({"id": model.new_id("b"), "type": "paragraph",
                               "runs": [{"t": joined}] if plain else md_runs(joined)})
            para.clear()

    while i < len(lines) and len(blocks) < model.MAX_BLOCKS - 2:
        line = lines[i]
        stripped = line.strip()
        if plain:
            if not stripped:
                flush()
            else:
                para.append(line)
            i += 1
            continue
        h = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if h:
            flush()
            blocks.append({"id": model.new_id("b"), "type": "heading", "level": min(3, len(h.group(1))),
                           "runs": md_runs(h.group(2).strip())})
            i += 1
            continue
        if re.match(r"^(-{3,}|\*{3,}|_{3,})$", stripped):
            flush()
            blocks.append({"id": model.new_id("b"), "type": "divider"})
            i += 1
            continue
        if stripped.startswith(">"):
            flush()
            quote = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote.append(lines[i].strip()[1:].strip())
                i += 1
            blocks.append({"id": model.new_id("b"), "type": "quote", "runs": md_runs(" ".join(quote))})
            continue
        if re.match(r"^\s*([-*+]|\d+[.)])\s+", line):
            flush()
            ordered = bool(re.match(r"^\s*\d+[.)]\s+", line))
            items = []
            while i < len(lines) and re.match(r"^\s*([-*+]|\d+[.)])\s+", lines[i]):
                raw = lines[i]
                level = min(4, (len(raw) - len(raw.lstrip(" "))) // 2)
                items.append({"runs": md_runs(re.sub(r"^\s*([-*+]|\d+[.)])\s+", "", raw)), "level": level})
                i += 1
            blocks.append({"id": model.new_id("b"), "type": "list", "ordered": ordered, "items": items})
            continue
        if stripped.startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
            flush()
            rows = []

            def cells(row: str) -> list[str]:
                return [c.strip() for c in row.strip().strip("|").split("|")]

            rows.append(cells(stripped))
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(cells(lines[i]))
                i += 1
            width = max(len(r) for r in rows)
            cols = min(width, model.MAX_TABLE_COLS)
            table_rows = [[{"runs": md_runs(r[c]) if c < len(r) else []} for c in range(cols)]
                          for r in rows[: model.MAX_TABLE_ROWS]]
            blocks.append({"id": model.new_id("b"), "type": "table", "header": True, "rows": table_rows})
            continue
        if not stripped:
            flush()
        else:
            para.append(line)
        i += 1
    flush()
    if blocks and blocks[0]["type"] == "heading" and blocks[0]["level"] == 1:
        doc["title"] = model.runs_text(blocks[0]["runs"])[:200] or title
    else:
        blocks.insert(0, {"id": model.new_id("b"), "type": "heading", "level": 1, "runs": [{"t": title}]})
    doc["blocks"] = blocks or doc["blocks"]
    return doc
