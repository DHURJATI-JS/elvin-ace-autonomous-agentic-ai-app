"""Docs page (/help) + API: the project's README and guides rendered inside the app and searchable by meaning.

* ``GET /help`` (README) and ``GET /help/<doc>`` - the document, rendered in the browser by core/md.js (escaped
  Markdown, heading ids), with a table of contents; ``?q=`` highlights the words of a search in the linked section.
  Embeds of ``docs/media`` files (``![Title](media/demo.webm)``) become videos/images on the page.
* ``GET /help/media/<name>`` - a video or image from ``docs/media`` for those embeds (signed-in users; Range requests
  for seeking; names checked by app/services/docs_media.py).
* ``GET /api/help/docs`` (paginated list), ``GET /api/help/docs/<doc>`` (Markdown + headings),
  ``GET /api/help/search?q=&offset=&limit=`` (hybrid semantic + keyword search, one hit per section).
* ``POST /help/reindex`` (the page's "Re-index now" form) and ``POST /api/help/reindex`` - re-chunk and re-embed the
  documents whose SHA-256 changed, in the background and without a restart (signed-in, CSRF-checked).

``/docs`` stays FastAPI's owner-only API reference (app/main.py). Sources and the index: app/services/docs_index.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from app.core.guards import page, page_args
from app.core.templating import render
from app.decorators.auth import CurrentUser
from app.services import docs_index, docs_media

router = APIRouter(tags=["help"])
NAV = [{"label": "Docs", "href": "/help", "icon": "doc", "order": 80, "group": "System"}]


def _groups(docs: Sequence[docs_index.Doc]) -> list[tuple[str, list[docs_index.Doc]]]:
    order = list(docs_index.GROUPS) + [d.group for d in docs if d.group not in docs_index.GROUPS]
    grouped: dict[str, list[docs_index.Doc]] = {g: [] for g in dict.fromkeys(order)}
    for d in docs:
        grouped[d.group].append(d)
    return [(g, items) for g, items in grouped.items() if items]


async def _page(slug: str | None, q: str, reindex: str = "") -> Response:
    docs = await asyncio.to_thread(docs_index.discover)
    doc = docs[0] if slug is None and docs else next((d for d in docs if d.slug == slug), None)
    if doc is None and (slug is not None or docs):
        raise HTTPException(404, "There is no such document.")
    context: dict[str, Any] = {"title": "Docs", "doc": doc, "docs": docs, "groups": _groups(docs),
                               "index": await docs_index.index_status(), "reindex": reindex}
    if doc is not None:
        updated = datetime.fromtimestamp(doc.mtime, UTC)
        # In-page links (#limits) become /help/<doc>#limits (md.js renders only "/" links; help-media.js makes them
        # same-page links again) and docs/media embeds become /help/media/... links (help-media.js: video / image).
        markdown = docs_media.rewrite(docs_index.link_anchors(doc.text, doc.slug))
        context.update({
            "updated_iso": updated.isoformat(), "updated_human": updated.strftime("%d %b %Y"),
            "payload": {"slug": doc.slug, "label": doc.label, "title": doc.title, "path": doc.path,
                        "group": doc.group, "sha256": doc.sha256, "markdown": markdown,
                        "terms": docs_index.highlight_terms(q[:300]) if q.strip() else [],
                        "docs": [{"slug": d.slug, "label": d.label, "path": d.path} for d in docs]},
        })
    return render("help/index.html", context)


@router.get("/help", response_class=HTMLResponse, name="help_page")
async def help_page(user: CurrentUser, q: str = Query("", max_length=1000),
                    reindex: str = Query("", max_length=20)) -> Response:
    return await _page(None, q, reindex if reindex in ("started", "running") else "")


@router.post("/help/reindex", name="help_reindex")
async def help_reindex(user: CurrentUser) -> Response:
    """The Docs page's "Re-index now" button (a plain form: works without JavaScript)."""
    started = docs_index.start_resync()
    return RedirectResponse(f"/help?reindex={'started' if started else 'running'}", status_code=303)


@router.post("/api/help/reindex", status_code=202)
async def api_reindex(user: CurrentUser) -> dict[str, Any]:
    started = docs_index.start_resync()
    return {"started": started, "index": await docs_index.index_status()}


# Before /help/{slug} (which only ever matches one segment, so the two cannot clash anyway).
@router.get("/help/media/{name:path}", name="help_media")
async def help_media(name: str, user: CurrentUser) -> Response:
    found = await asyncio.to_thread(docs_media.resolve, name)
    if found is None:
        raise HTTPException(404, "There is no such file.")
    path, ctype = found
    # FileResponse answers Range requests with 206, so videos can seek.
    return FileResponse(path, media_type=ctype, content_disposition_type="inline", filename=path.name,
                        headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})


@router.get("/help/{slug}", response_class=HTMLResponse, name="help_doc_page")
async def help_doc_page(slug: str, user: CurrentUser, q: str = Query("", max_length=1000)) -> Response:
    return await _page(slug, q)


@router.get("/api/help/docs")
async def api_docs(user: CurrentUser, offset: int = 0, limit: int = 50) -> dict[str, Any]:
    docs = await asyncio.to_thread(docs_index.discover)
    off, lim = page_args(offset, limit, default=50)
    body = page([d.summary() for d in docs[off:off + lim]], off, lim, len(docs) > off + lim, total=len(docs))
    body["index"] = await docs_index.index_status()
    return body


@router.get("/api/help/docs/{slug}")
async def api_doc(slug: str, user: CurrentUser) -> dict[str, Any]:
    doc = await asyncio.to_thread(docs_index.get_doc, slug)
    if doc is None:
        raise HTTPException(404, "There is no such document.")
    return {**doc.summary(), "markdown": doc.text,
            "headings": [{"level": h.level, "text": h.text, "anchor": h.anchor}
                         for h in docs_index.headings(doc.text)]}


@router.get("/api/help/search")
async def api_search(user: CurrentUser, q: str = Query("", max_length=500), offset: int = 0,
                     limit: int = 8) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=8, maximum=docs_index.MAX_RESULTS)
    found = await docs_index.search(q, limit=lim, offset=off)
    body = page(found["items"], off, lim, found["has_more"])
    body.update({"query": found["query"], "terms": found["terms"], "mode": found["mode"],
                 "index": await docs_index.index_status()})
    return body
