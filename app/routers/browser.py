"""The built-in browser: page, REST API and the live-view Socket.IO events.

Socket.IO (default namespace, logged-in sessions only)
    browser.attach {tab}                -> join the tab's stream room; ack {ok, tab}
    browser.detach {tab}
    browser.input  {tab, kind, ...}     -> mouse move/down/up/click/wheel, key, type (CSS-pixel coordinates);
                                           queued in arrival order (runtime.post_input)
    browser.ack    {tab, seq}           -> flow control for the JPEG stream
Server -> page: browser.frame {tab, seq, w, h, data(jpeg bytes)}, browser.tabs, browser.tab (with ``bot_block``
when the site answered with an anti-bot page), browser.ai, browser.dialog, browser.filechooser, browser.download,
browser.selection {tab, text} (the page's selected text: Ctrl+C in the live view copies it), browser.hover {tab, url}
(the link under the pointer), browser.paste {tab, ok, chars, cut} (what became of a paste)
(+ ``sync`` for bookmarks/history/downloads/settings).

AI panel: questions go to a chat with ``page: {tab}`` (POST /api/chats/{id}/messages, app/services/browser/
page_context.py); /api/browser/chats/{id}/references lists what each answer used. /api/browser/tabs/{id}/ai gives
one-off answers that are not kept in a chat.

Hidden elements: /api/browser/tabs/{id}/pick finds a selector for a clicked element, /api/browser/element-rules keeps
the rules (element_blocker.py). Focus mode is the ``focus`` part of the browser settings. Both reach every open tab
through page_rules.refresh().

Settings: the address bar's search engine is a per-user preference (``user.prefs["browser"]``,
GET/PATCH /api/browser/settings). "Open in my browser" (/api/browser/open-external) uses a paired, online browser
extension (``tab.open``); without one the page offers a normal link.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import delete, func, or_, select

from app.core.guards import page, page_args, spam_guard
from app.core.limits import LIMITS
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.browser_models import ElementRule, SiteHint
from app.models.files import WorkspaceFile
from app.models.system import BrowserBookmark, BrowserDownload, BrowserHistory
from app.services.browser import element_blocker, engines, page_rules, service, site_hints
from app.services.browser.netguard import NavigationRefused
from app.services.browser.products import utc_iso
from app.services.browser.runtime import (
    KEY_RE,
    BrowserUnavailable,
    TabLimitReached,
    TabNotFound,
    UserTookOver,
    get_runtime,
)
from app.services.realtime import sio, sync

logger = logging.getLogger(__name__)

#: History rows scanned by a search (encrypted, matched in Python): the whole capped history.
HISTORY_SCAN = service.HISTORY_MAX + 200

router = APIRouter(tags=["browser"])
ROUTER_ORDER = 60
NAV = [{"label": "Browser", "href": "/browser", "icon": "globe", "order": 40, "group": "Work"}]

BOOKMARKS_MAX = 2000
SHOT_RE = re.compile(r"^\d{9,12}-[0-9a-f]{10}\.(png|jpg)$")
INPUT_KINDS = {"move", "down", "up", "click", "wheel", "type", "key", "paste"}


def _err(exc: Exception) -> HTTPException:
    if isinstance(exc, TabNotFound):
        return HTTPException(404, str(exc))
    if isinstance(exc, TabLimitReached):
        return HTTPException(409, str(exc))
    if isinstance(exc, BrowserUnavailable):
        return HTTPException(503, str(exc))
    if isinstance(exc, UserTookOver):
        return HTTPException(409, str(exc))
    if isinstance(exc, NavigationRefused | service.BrowserError | ValueError):
        return HTTPException(400, str(exc))
    if isinstance(exc, TimeoutError):
        return HTTPException(504, "The browser did not answer in time.")
    raise exc


# ================================================================================ page
@router.get("/browser", response_class=HTMLResponse, name="browser_page")
async def browser_page(user: CurrentUser) -> Response:
    runtime = get_runtime()
    return render("browser/index.html", {"title": "Browser", "status": runtime.status(),
                                         "settings": service.prefs_of(user), "engines": engines.public_list(),
                                         "limits": {"tabs": runtime.tab_limit(),
                                                    "downloads_mb": LIMITS["downloads_mb"],
                                                    "message_chars": LIMITS["message_chars"],
                                                    "paste_chars": LIMITS["browser_paste_chars"]}})


# ================================================================================ status + tabs
@router.get("/api/browser/status")
async def api_status(user: CurrentUser) -> dict[str, Any]:
    from app.services.browser.ocr import engines_status

    runtime = get_runtime()
    return {**runtime.status(), "ocr": engines_status()}


class AdblockBody(BaseModel):
    enabled: bool


@router.post("/api/browser/adblock")
async def api_adblock(body: AdblockBody, user: CurrentUser) -> dict[str, Any]:
    get_runtime().adblock = body.enabled
    await sync(user.id, "browser_settings", "update", None, {"adblock": body.enabled})
    return {"ok": True, "adblock": body.enabled}


class FocusPatch(BaseModel):
    """Focus mode: the main switch and / or single features ({"youtube.shorts": false})."""

    enabled: StrictBool | None = None
    features: dict[str, StrictBool] = Field(default_factory=dict, max_length=100)


class SettingsPatch(BaseModel):
    search_engine: str | None = Field(default=None, max_length=20)
    focus: FocusPatch | None = None


@router.get("/api/browser/settings")
async def api_settings(user: CurrentUser) -> dict[str, Any]:
    prefs = service.prefs_of(user)
    return {**prefs, "engines": engines.public_list(), "default_engine": engines.DEFAULT_ENGINE,
            "adblock": get_runtime().adblock, "focus_catalog": page_rules.focus_catalog(prefs["focus"])}


@router.patch("/api/browser/settings")
async def api_set_settings(body: SettingsPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    prefs = dict(user.prefs or {})
    mine = dict(prefs.get(service.PREFS_KEY) or {})
    if body.search_engine is not None:
        key = body.search_engine.strip().lower()
        if key not in engines.ENGINES:
            raise HTTPException(422, f"Unknown search engine (one of: {', '.join(engines.ENGINES)}).")
        mine["search_engine"] = key
    if body.focus is not None:
        focus = service.prefs_of(user)["focus"]
        unknown = sorted(set(body.focus.features) - set(focus["features"]))
        if unknown:
            raise HTTPException(422, f"Unknown focus switch: {unknown[0][:60]}")
        if body.focus.enabled is not None:
            focus["enabled"] = body.focus.enabled
        focus["features"].update(body.focus.features)
        mine[page_rules.PREFS_FOCUS] = focus
    prefs[service.PREFS_KEY] = mine
    user.prefs = prefs  # a new dict, so SQLAlchemy sees the change
    await db.commit()
    data = service.prefs_of(user)
    if body.focus is not None:
        service.set_user(user.id)
        await _apply_rules()
    await sync(user.id, "browser_settings", "update", None, data)
    return {"ok": True, **data}


@router.get("/api/browser/tabs")
async def api_tabs(user: CurrentUser) -> dict[str, Any]:
    runtime = get_runtime()
    return {"tabs": runtime.tabs_public(), "ai_tab": runtime.ai_tab_id, "limit": runtime.tab_limit()}


class NewTab(BaseModel):
    url: str | None = Field(default=None, max_length=2000)
    private: bool = False


@router.post("/api/browser/tabs")
async def api_new_tab(body: NewTab, user: CurrentUser) -> dict[str, Any]:
    try:
        return await service.open_tab(body.url or None, owner="user", user_id=user.id, private=body.private,
                                      engine=service.prefs_of(user)["search_engine"])
    except Exception as exc:
        raise _err(exc) from exc


@router.delete("/api/browser/tabs/{tab_id}")
async def api_close_tab(tab_id: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return {"ok": await service.close_tab(tab_id[:32])}
    except Exception as exc:
        raise _err(exc) from exc


class Navigate(BaseModel):
    url: str = Field(min_length=1, max_length=2000)
    engine: str | None = Field(default=None, max_length=20)  # search with this engine instead of the setting
    search: bool = False  # search for the text even when it looks like an address


@router.post("/api/browser/tabs/{tab_id}/navigate")
async def api_navigate(tab_id: str, body: Navigate, user: CurrentUser) -> dict[str, Any]:
    service.set_user(user.id)
    engine = body.engine.strip().lower() if body.engine else service.prefs_of(user)["search_engine"]
    if engine not in engines.ENGINES:
        raise HTTPException(422, "Unknown search engine.")
    try:
        get_runtime().get_tab(tab_id)
        get_runtime().user_acts(tab_id)  # an address typed into an AI tab makes it the user's
        return await service.navigate(tab_id, body.url, engine=engine, search=body.search)
    except Exception as exc:
        raise _err(exc) from exc


class TabAction(BaseModel):
    action: str = Field(pattern="^(back|forward|reload|stop)$")


@router.post("/api/browser/tabs/{tab_id}/action")
async def api_tab_action(tab_id: str, body: TabAction, user: CurrentUser) -> dict[str, Any]:
    try:
        get_runtime().get_tab(tab_id)
        if body.action in ("back", "forward"):
            get_runtime().user_acts(tab_id)
        return await service.history_action(tab_id, body.action)
    except Exception as exc:
        raise _err(exc) from exc


@router.post("/api/browser/tabs/{tab_id}/takeover")
async def api_takeover(tab_id: str, user: CurrentUser) -> dict[str, Any]:
    try:
        tab = get_runtime().takeover(tab_id)
    except Exception as exc:
        raise _err(exc) from exc
    from app.services.activity import log_activity

    await log_activity("You took over the browser tab - the AI stopped acting on it", level="warn", source="browser",
                       user_id=user.id)
    return tab


@router.post("/api/browser/tabs/{tab_id}/release")
async def api_release(tab_id: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return get_runtime().release(tab_id)
    except Exception as exc:
        raise _err(exc) from exc


class Viewport(BaseModel):
    width: int = Field(ge=320, le=1920)
    height: int = Field(ge=320, le=1200)


@router.post("/api/browser/tabs/{tab_id}/viewport")
async def api_viewport(tab_id: str, body: Viewport, user: CurrentUser) -> dict[str, Any]:
    runtime = get_runtime()
    try:
        runtime.get_tab(tab_id)
        return await runtime.call(runtime.set_viewport_inner, tab_id, body.width, body.height)
    except Exception as exc:
        raise _err(exc) from exc


@router.get("/api/browser/tabs/{tab_id}/reader")
async def api_reader(tab_id: str, user: CurrentUser, offset: int = 0, limit: int = 20000) -> dict[str, Any]:
    try:
        get_runtime().get_tab(tab_id)
        return await service.read(tab_id, offset=max(0, offset), limit=max(200, min(limit, 60000)))
    except Exception as exc:
        raise _err(exc) from exc


@router.post("/api/browser/tabs/{tab_id}/scan")
async def api_scan(tab_id: str, user: CurrentUser) -> dict[str, Any]:
    try:
        get_runtime().get_tab(tab_id)
        merged = await service.scan(tab_id)
    except Exception as exc:
        raise _err(exc) from exc
    from app.services.browser.scanner import compact

    return {"url": merged.get("url"), "title": merged.get("title"), "counts": merged["counts"],
            "source": merged.get("source_kind"), "viewport": merged.get("viewport"),
            "elements": [compact(e) for e in merged["elements"][:400]],
            "nav_targets": merged.get("nav_targets", [])[:50], "forms": merged.get("forms", [])[:20]}


class ShotBody(BaseModel):
    grid: bool = True
    save: bool = False


@router.post("/api/browser/tabs/{tab_id}/screenshot")
async def api_screenshot(tab_id: str, body: ShotBody, user: CurrentUser) -> dict[str, Any]:
    try:
        get_runtime().get_tab(tab_id)
        return await service.screenshot(tab_id, grid_overlay=body.grid, save_to_workspace=body.save, user_id=user.id)
    except Exception as exc:
        raise _err(exc) from exc


@router.post("/api/browser/tabs/{tab_id}/ocr")
async def api_ocr(tab_id: str, user: CurrentUser) -> dict[str, Any]:
    try:
        get_runtime().get_tab(tab_id)
        res = await service.run_ocr(tab_id)
    except Exception as exc:
        raise _err(exc) from exc
    return {"engines": res["engines"], "ms": res["ms"], "boxes": res["boxes"][:600]}


class LocateBody(BaseModel):
    target: str = Field(min_length=1, max_length=200)
    purpose: str = Field(default="click", pattern="^(click|type)$")


@router.post("/api/browser/tabs/{tab_id}/locate")
async def api_locate(tab_id: str, body: LocateBody, user: CurrentUser) -> dict[str, Any]:
    try:
        get_runtime().get_tab(tab_id)
        return await service.locate(tab_id, body.target, purpose=body.purpose)
    except Exception as exc:
        raise _err(exc) from exc


class PageAi(BaseModel):
    action: str = Field(pattern="^(summarize|explain|translate|ask)$")
    question: str = Field(default="", max_length=800)
    language: str = Field(default="English", max_length=40)
    effort: str = Field(default="medium", pattern="^(low|medium|high|max)$")


@router.post("/api/browser/tabs/{tab_id}/ai")
async def api_page_ai(tab_id: str, body: PageAi, user: CurrentUser) -> dict[str, Any]:
    from app.services.queue import enqueue

    try:
        tab = get_runtime().get_tab(tab_id)
    except Exception as exc:
        raise _err(exc) from exc
    if body.action == "ask":
        if not body.question.strip():
            raise HTTPException(400, "Type a question about the page.")
        await spam_guard(user.id, body.question)
    title = {"summarize": "Summarize page", "explain": "Explain page", "ask": "Ask about the page",
             "translate": f"Translate page to {body.language}"}[body.action]
    job_id = await enqueue("browser.page_ai", {"tab": tab_id, "action": body.action, "question": body.question,
                                               "language": body.language, "effort": body.effort},
                           title=f"{title}: {tab.title[:60] or tab.url[:60]}", user_id=user.id)
    return {"ok": True, "job_id": job_id}


@router.get("/api/browser/chats/{chat_id}/references")
async def api_references(chat_id: int, user: CurrentUser, db: DbSession, before: int | None = None,
                         limit: int = 20) -> dict[str, Any]:
    """What each answer of a chat is based on (the AI panel's "References"): web sources, else the page it was given."""
    from app.models.chat import Chat
    from app.services.browser import page_context

    if await db.get(Chat, chat_id) is None:
        raise HTTPException(404, "chat not found")
    _, lim = page_args(0, limit, default=20, maximum=50)
    return await page_context.references(db, chat_id, before=before, limit=lim)


# ================================================================================ hidden elements
async def _apply_rules() -> None:
    """Hidden elements / focus mode changed: every open tab follows at once. The change is saved either way."""
    try:
        await page_rules.refresh()
    except Exception:  # the browser is busy or restarting: new pages get the rules, and the next change retries
        logger.warning("page rules not applied to the open tabs", exc_info=True)


class PickBody(BaseModel):
    x: float = Field(ge=0, le=4000)
    y: float = Field(ge=0, le=4000)
    up: int = Field(default=0, ge=0, le=element_blocker.UP_MAX)


@router.post("/api/browser/tabs/{tab_id}/pick")
async def api_pick(tab_id: str, body: PickBody, user: CurrentUser) -> dict[str, Any]:
    """The element at a point of the page view: a stable selector, how many it matches, and "similar" ones."""
    try:
        return await element_blocker.pick(tab_id, body.x, body.y, body.up)
    except Exception as exc:
        raise _err(exc) from exc


class RuleBody(BaseModel):
    selector: str = Field(min_length=1, max_length=1000)
    tab: str | None = Field(default=None, pattern=r"^[0-9a-f]{6,32}$")  # the site of the page in this tab ...
    site: str | None = Field(default=None, max_length=253)  # ... or a site by name
    label: str = Field(default="", max_length=400)
    kind: str = Field(default="this", pattern="^(this|similar)$")


class RulePatch(BaseModel):
    enabled: StrictBool


@router.get("/api/browser/element-rules")
async def api_element_rules(user: CurrentUser, db: DbSession, site: str = "", offset: int = 0,
                            limit: int = 50) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=50, maximum=200)
    stmt = select(ElementRule)
    if site:
        stmt = stmt.where(ElementRule.site == site[:253].lower())
    rows = (await db.execute(stmt.order_by(ElementRule.site, ElementRule.id.desc()).offset(off)
                             .limit(lim + 1))).scalars().all()
    return {**page([element_blocker.public(r) for r in rows[:lim]], off, lim, len(rows) > lim),
            "sites": await element_blocker.sites(db)}


@router.post("/api/browser/element-rules")
async def api_add_element_rule(body: RuleBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    site = body.site or ""
    if body.tab:
        try:
            site = element_blocker.site_of(get_runtime().get_tab(body.tab).url)
        except TabNotFound as exc:
            raise _err(exc) from exc
    try:
        rule = await element_blocker.add_rule(db, site, body.selector, label=body.label, kind=body.kind)
    except element_blocker.SelectorRefused as exc:
        raise HTTPException(422, str(exc)) from exc
    await db.commit()
    data = element_blocker.public(rule)
    await _apply_rules()
    await sync(user.id, "browser_element_rule", "create", rule.id, data)
    return data


@router.post("/api/browser/element-rules/undo")
async def api_undo_element_rule(user: CurrentUser, db: DbSession, site: str = "") -> dict[str, Any]:
    """Take back the rule made last (on ``site``, when given)."""
    stmt = select(ElementRule)
    if site:
        stmt = stmt.where(ElementRule.site == site[:253].lower())
    rule = (await db.execute(stmt.order_by(ElementRule.id.desc()).limit(1))).scalar_one_or_none()
    if rule is None:
        raise HTTPException(404, "There is nothing to undo.")
    data = element_blocker.public(rule)
    await db.delete(rule)
    await db.commit()
    await _apply_rules()
    await sync(user.id, "browser_element_rule", "delete", data["id"], data)
    return {"ok": True, "removed": data}


async def _element_rule(db: DbSession, rule_id: int) -> ElementRule:
    rule = await db.get(ElementRule, rule_id)
    if rule is None:
        raise HTTPException(404, "This rule no longer exists.")
    return rule


@router.patch("/api/browser/element-rules/{rule_id}")
async def api_patch_element_rule(rule_id: int, body: RulePatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    rule = await _element_rule(db, rule_id)
    rule.enabled = body.enabled
    await db.commit()
    data = element_blocker.public(rule)
    await _apply_rules()
    await sync(user.id, "browser_element_rule", "update", rule_id, data)
    return data


@router.delete("/api/browser/element-rules/{rule_id}")
async def api_delete_element_rule(rule_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """The page asks for confirmation first; this is only called after "Delete"."""
    rule = await _element_rule(db, rule_id)
    data = element_blocker.public(rule)
    await db.delete(rule)
    await db.commit()
    await _apply_rules()
    await sync(user.id, "browser_element_rule", "delete", rule_id, data)
    return {"ok": True}


# ================================================================================ copy from the page
class ClipBody(BaseModel):
    x: float = Field(ge=0, le=4000)
    y: float = Field(ge=0, le=4000)
    word: StrictBool = False  # a long press: select the word under the finger


@router.post("/api/browser/tabs/{tab_id}/clip")
async def api_clip(tab_id: str, body: ClipBody, user: CurrentUser) -> dict[str, Any]:
    """For the right-click menu: the selected text, the link and picture at a point, whether a field is focused."""
    runtime = get_runtime()
    try:
        runtime.get_tab(tab_id)
        return await runtime.call(runtime.clip_info_inner, tab_id, body.x, body.y, body.word, call_timeout=15)
    except Exception as exc:
        raise _err(exc) from exc


@router.get("/api/browser/tabs/{tab_id}/image")
async def api_clip_image(tab_id: str, user: CurrentUser, x: float, y: float) -> Response:
    """The picture at a point of the page as PNG (what a clipboard takes)."""
    runtime = get_runtime()
    try:
        runtime.get_tab(tab_id)
        data = await runtime.call(runtime.image_at_inner, tab_id, x, y, call_timeout=30)
        png = await asyncio.to_thread(service.as_png, data) if data else None
    except Exception as exc:
        raise _err(exc) from exc
    if png is None:
        raise HTTPException(404, "There is no picture here that can be copied.")
    return Response(png, media_type="image/png",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


# ================================================================================ what worked on web sites
@router.get("/api/browser/site-hints")
async def api_site_hints(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """The hints Elvin keeps about web sites (landmarks and paths in words, app/services/browser/site_hints.py)."""
    return {"items": [site_hints.public(h) for h in await site_hints.rows(db) if h.path or h.landmarks]}


@router.delete("/api/browser/site-hints/{hint_id}")
async def api_delete_site_hint(hint_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await db.get(SiteHint, hint_id)
    if row is None:
        raise HTTPException(404, "This hint no longer exists.")
    await db.delete(row)
    await db.commit()
    await sync(user.id, "browser_site_hint", "delete", hint_id)
    return {"ok": True}


class FilesBody(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=100)


@router.post("/api/browser/tabs/{tab_id}/files")
async def api_files(tab_id: str, body: FilesBody, user: CurrentUser) -> dict[str, Any]:
    try:
        get_runtime().get_tab(tab_id)
        return await service.user_upload(tab_id, body.paths)
    except Exception as exc:
        raise _err(exc) from exc


@router.get("/api/browser/shots/{name}")
async def api_shot(name: str, user: CurrentUser) -> Response:
    if not SHOT_RE.match(name):
        raise HTTPException(404, "not found")
    path = service.shots_dir() / name
    if not path.is_file():
        raise HTTPException(404, "This screenshot has expired.")
    return FileResponse(path, media_type="image/png" if name.endswith(".png") else "image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"})


# ================================================================================ bookmarks
def _bookmark(b: BrowserBookmark) -> dict[str, Any]:
    return {"id": b.id, "url": b.url, "title": b.title, "folder": b.folder,
            "created_at": utc_iso(getattr(b, "created_at", None))}


class BookmarkBody(BaseModel):
    url: str = Field(min_length=4, max_length=800)
    title: str = Field(default="", max_length=300)
    folder: str = Field(default="", max_length=80)


class BookmarkPatch(BaseModel):
    title: str | None = Field(default=None, max_length=300)
    folder: str | None = Field(default=None, max_length=80)


def _http_url(url: str) -> str:
    url = url.strip()
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(400, "Only http(s) addresses can be bookmarked.")
    return url


@router.get("/api/browser/bookmarks")
async def api_bookmarks(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 50, q: str = "",
                        folder: str = "", url: str = "") -> dict[str, Any]:
    """``url``: exactly this address (the star in the toolbar asks whether the page is bookmarked)."""
    off, lim = page_args(offset, limit, default=50, maximum=200)
    stmt = select(BrowserBookmark)
    if url:
        stmt = stmt.where(BrowserBookmark.url == url[:800])
    if q:
        like = f"%{q[:100]}%"
        stmt = stmt.where(or_(BrowserBookmark.title.ilike(like), BrowserBookmark.url.ilike(like)))
    if folder:
        stmt = stmt.where(BrowserBookmark.folder == folder[:80])
    rows = (await db.execute(stmt.order_by(BrowserBookmark.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    return page([_bookmark(b) for b in rows[:lim]], off, lim, len(rows) > lim)


@router.post("/api/browser/bookmarks")
async def api_add_bookmark(body: BookmarkBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    url = _http_url(body.url)
    existing = (await db.execute(select(BrowserBookmark).where(BrowserBookmark.url == url))).scalar_one_or_none()
    if existing is not None:
        return {**_bookmark(existing), "existing": True}
    count = (await db.execute(select(func.count()).select_from(BrowserBookmark))).scalar_one()
    if count >= BOOKMARKS_MAX:
        raise HTTPException(409, f"Limit reached: bookmarks (max {BOOKMARKS_MAX}).")
    row = BrowserBookmark(url=url, title=body.title.strip()[:300] or url[:300], folder=body.folder.strip()[:80])
    db.add(row)
    await db.commit()
    data = _bookmark(row)
    await sync(user.id, "browser_bookmark", "create", row.id, data)
    return data


@router.patch("/api/browser/bookmarks/{bookmark_id}")
async def api_patch_bookmark(bookmark_id: int, body: BookmarkPatch, user: CurrentUser, db: DbSession) -> dict:
    row = await db.get(BrowserBookmark, bookmark_id)
    if row is None:
        raise HTTPException(404, "bookmark not found")
    if body.title is not None:
        row.title = body.title.strip()[:300]
    if body.folder is not None:
        row.folder = body.folder.strip()[:80]
    await db.commit()
    data = _bookmark(row)
    await sync(user.id, "browser_bookmark", "update", row.id, data)
    return data


@router.delete("/api/browser/bookmarks/{bookmark_id}")
async def api_delete_bookmark(bookmark_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await db.get(BrowserBookmark, bookmark_id)
    if row is None:
        raise HTTPException(404, "bookmark not found")
    address = row.url
    await db.delete(row)
    await db.commit()
    await sync(user.id, "browser_bookmark", "delete", bookmark_id, {"url": address})
    return {"ok": True}


# ================================================================================ history
@router.get("/api/browser/history")
async def api_history(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 50, q: str = "",
                      by_ai: bool | None = None) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=50, maximum=200)
    stmt = select(BrowserHistory)
    if by_ai is not None:
        stmt = stmt.where(BrowserHistory.by_ai.is_(by_ai))
    if q:
        # URLs and titles are encrypted at rest: search them in Python. History is capped (HISTORY_MAX + 200 rows,
        # app/services/browser/service.py), so scanning all of it stays cheap.
        needle = q[:100].casefold()
        recent = (await db.execute(stmt.order_by(BrowserHistory.id.desc()).limit(HISTORY_SCAN))).scalars().all()
        hits = [h for h in recent if needle in (h.title or "").casefold() or needle in (h.url or "").casefold()]
        rows = hits[off:off + lim + 1]
    else:
        rows = (await db.execute(stmt.order_by(BrowserHistory.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    return page([{"id": h.id, "url": h.url, "title": h.title, "by_ai": h.by_ai,
                  "visited_at": utc_iso(h.visited_at)} for h in rows[:lim]],
                off, lim, len(rows) > lim)


@router.delete("/api/browser/history/{entry_id}")
async def api_delete_history(entry_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await db.get(BrowserHistory, entry_id)
    if row is None:
        raise HTTPException(404, "history entry not found")
    await db.delete(row)
    await db.commit()
    await sync(user.id, "browser_history", "delete", entry_id)
    return {"ok": True}


@router.post("/api/browser/history/clear")
async def api_clear_history(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    res = await db.execute(delete(BrowserHistory))
    await db.commit()
    await sync(user.id, "browser_history", "clear")
    return {"ok": True, "deleted": res.rowcount or 0}


# ================================================================================ downloads
@router.get("/api/browser/downloads")
async def api_downloads(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    rows = (await db.execute(select(BrowserDownload).order_by(BrowserDownload.id.desc()).offset(off)
                             .limit(lim + 1))).scalars().all()
    file_ids = [r.file_id for r in rows[:lim] if r.file_id]
    names: dict[int, str] = {}
    if file_ids:
        for f in (await db.execute(select(WorkspaceFile).where(WorkspaceFile.id.in_(file_ids)))).scalars().all():
            names[f.id] = f.path
    return page([{"id": r.id, "url": r.url, "status": r.status, "detail": r.detail, "file_id": r.file_id,
                  "path": names.get(r.file_id or 0),
                  "created_at": utc_iso(r.created_at)} for r in rows[:lim]],
                off, lim, len(rows) > lim)


class DownloadBody(BaseModel):
    url: str = Field(min_length=8, max_length=2000)


@router.post("/api/browser/downloads")
async def api_download(body: DownloadBody, user: CurrentUser) -> dict[str, Any]:
    from app.services.browser.downloads import download_url

    return await download_url(body.url.strip(), by_ai=False, user_id=user.id)


@router.get("/api/browser/downloads/file/{file_id}")
async def api_download_file(file_id: int, user: CurrentUser, db: DbSession) -> Response:
    from app.services.workspace import PathRejected, resolve

    row = await db.get(WorkspaceFile, file_id)
    if row is None or row.deleted or not row.path.startswith(("downloads/", "screenshots/")):
        raise HTTPException(404, "file not found")
    try:
        path = resolve(row.path)
    except PathRejected as exc:
        raise HTTPException(404, "file not found") from exc
    if not path.is_file():
        raise HTTPException(404, "file not found")
    return FileResponse(path, filename=row.name, media_type="application/octet-stream",
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


# ================================================================================ workspace picker (file chooser)
@router.get("/api/browser/workspace-files")
async def api_workspace_files(user: CurrentUser, db: DbSession, q: str = "", offset: int = 0,
                              limit: int = 40) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=40, maximum=100)
    stmt = select(WorkspaceFile).where(WorkspaceFile.deleted.is_(False))
    if q:
        like = f"%{q[:100]}%"
        stmt = stmt.where(or_(WorkspaceFile.name.ilike(like), WorkspaceFile.path.ilike(like)))
    rows = (await db.execute(stmt.order_by(WorkspaceFile.id.desc()).offset(off).limit(lim + 1))).scalars().all()
    items = [{"path": f.path, "name": f.name, "size": f.size, "category": f.category} for f in rows[:lim]]
    await db.commit()  # end the read transaction before touching the disk
    if not items and off == 0:  # files not indexed yet: walk the workspace folder
        from app.services.workspace import root

        base = root()
        needle = q.lower()
        with contextlib.suppress(OSError):
            for path in sorted(base.rglob("*"), key=lambda p: p.as_posix())[:5000]:
                if path.is_file() and (not needle or needle in path.name.lower()):
                    items.append({"path": path.relative_to(base).as_posix(), "name": path.name,
                                  "size": path.stat().st_size, "category": path.relative_to(base).parts[0]})
                    if len(items) >= lim:
                        break
        return page(items, off, lim, False)
    return page(items, off, lim, len(rows) > lim)


# ================================================================================ browser extension devices
@router.get("/api/browser/extensions")
async def api_extensions(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    from app.models.devices import Device
    from app.services.browser.extension_bridge import ACTIONS, device_online

    rows = (await db.execute(select(Device).where(Device.kind == "extension").order_by(Device.id))).scalars().all()
    return {"items": [{"id": d.id, "name": d.name, "online": device_online(d.id), "blocked": d.blocked,
                       "last_seen_at": utc_iso(d.last_seen_at),
                       "info": d.info or {}} for d in rows], "actions": ACTIONS}


class ExtCommand(BaseModel):
    action: str = Field(min_length=3, max_length=40)
    args: dict[str, Any] = Field(default_factory=dict)


@router.post("/api/browser/extensions/{device_id}/command")
async def api_extension_command(device_id: int, body: ExtCommand, user: CurrentUser, db: DbSession) -> dict:
    from app.models.devices import Device
    from app.services.browser.extension_bridge import ExtensionError, send_command

    device = await db.get(Device, device_id)
    if device is None or device.kind != "extension":
        raise HTTPException(404, "extension not found")
    if device.blocked:
        raise HTTPException(403, "This extension is blocked.")
    await db.commit()  # end the read transaction: the command may take a minute
    try:
        return await send_command(device_id, body.action, body.args,
                                  timeout=60 if body.action == "page.summarize" else 30)
    except ExtensionError as exc:
        raise HTTPException(400, str(exc)) from exc


class ExternalOpen(BaseModel):
    url: str = Field(min_length=8, max_length=2000)


@router.post("/api/browser/open-external")
async def api_open_external(body: ExternalOpen, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """"Open in my browser": a new tab in the user's own browser through a paired, online extension. Without one
    the answer is ``{"ok": False, "offline": True}`` and the page opens a normal link instead."""
    from app.models.devices import Device
    from app.services.browser.extension_bridge import ExtensionError, device_online, send_command, validate

    try:
        args = validate("tab.open", {"url": body.url.strip(), "active": True})
    except ExtensionError as exc:
        raise HTTPException(400, str(exc)) from exc
    rows = (await db.execute(select(Device).where(Device.kind == "extension", Device.blocked.is_(False))
                             .order_by(Device.last_seen_at.desc()))).scalars().all()
    devices = [(d.id, d.name) for d in rows if device_online(d.id)]
    await db.commit()  # end the read transaction before waiting for the extension
    if not devices:
        return {"ok": False, "offline": True, "url": args["url"],
                "error": "No browser extension is online - the link opens in a new tab of this browser."}
    device_id, name = devices[0]
    try:
        res = await send_command(device_id, "tab.open", args, timeout=15)
    except ExtensionError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {**res, "via": "extension", "device": name, "url": args["url"]}


# ================================================================================ Socket.IO (live view)
async def _sio_user(sid: str) -> int | None:
    with contextlib.suppress(Exception):
        session = await sio.get_session(sid)
        return int(session.get("user_id")) if session and session.get("user_id") else None
    return None


def _tab_arg(data: Any) -> str:
    tab = str((data or {}).get("tab") or "") if isinstance(data, dict) else ""
    if not re.fullmatch(r"[0-9a-f]{6,32}", tab):
        raise ValueError("bad tab id")
    return tab


@sio.on("browser.attach")
async def sio_attach(sid: str, data: Any = None) -> dict[str, Any]:
    user_id = await _sio_user(sid)
    if user_id is None:
        return {"ok": False, "error": "not signed in"}
    runtime = get_runtime()
    try:
        tab = _tab_arg(data)
        runtime.get_tab(tab)
        runtime.user_id = user_id
        for room in list(sio.rooms(sid)):
            if isinstance(room, str) and room.startswith("browser:tab:") and room != f"browser:tab:{tab}":
                await sio.leave_room(sid, room)
                await runtime.call(runtime.detach_viewer_inner, room.rsplit(":", 1)[1], sid)
        await sio.enter_room(sid, f"browser:tab:{tab}")
        info = await runtime.call(runtime.attach_viewer_inner, tab, sid)
        return {"ok": True, "tab": info}
    except (ValueError, TabNotFound, BrowserUnavailable, TimeoutError) as exc:
        return {"ok": False, "error": str(exc)}


@sio.on("browser.detach")
async def sio_detach(sid: str, data: Any = None) -> dict[str, Any]:
    if await _sio_user(sid) is None:
        return {"ok": False}
    try:
        tab = _tab_arg(data)
    except ValueError:
        return {"ok": False}
    with contextlib.suppress(Exception):
        await sio.leave_room(sid, f"browser:tab:{tab}")
        runtime = get_runtime()
        if runtime.loop is not None:
            await runtime.call(runtime.detach_viewer_inner, tab, sid, call_timeout=10)
    return {"ok": True}


def _clean_input(data: dict[str, Any]) -> dict[str, Any]:
    kind = data.get("kind")
    if kind not in INPUT_KINDS:
        raise ValueError("bad input kind")
    event: dict[str, Any] = {"kind": kind}
    if kind in ("move", "down", "up", "click", "wheel"):
        event["x"] = float(data.get("x", 0))
        event["y"] = float(data.get("y", 0))
        event["button"] = data.get("button") if data.get("button") in ("left", "right", "middle") else "left"
        event["clicks"] = max(1, min(3, int(data.get("clicks") or 1)))
        event["dx"] = float(data.get("dx", 0) or 0)
        event["dy"] = float(data.get("dy", 0) or 0)
    elif kind == "type":
        event["text"] = str(data.get("text", ""))[:5000]
    elif kind == "paste":  # the user's clipboard, for the field they focused; never logged
        text = str(data.get("text", ""))
        event["text"] = text[: LIMITS["browser_paste_chars"]]
        event["cut"] = bool(data.get("cut")) or len(text) > len(event["text"])
    elif kind == "key":
        key = str(data.get("key", ""))
        if not KEY_RE.match(key):
            raise ValueError("unsupported key")
        event["key"] = key
    return event


@sio.on("browser.input")
async def sio_input(sid: str, data: Any = None) -> dict[str, Any]:
    if await _sio_user(sid) is None or not isinstance(data, dict):
        return {"ok": False, "error": "not signed in"}
    runtime = get_runtime()
    try:
        tab = _tab_arg(data)
        event = _clean_input(data)
        if runtime.loop is None:
            return {"ok": False, "error": "the browser is not running"}
        return runtime.post_input(tab, event)  # no await before the queue: events keep their order
    except (ValueError, TypeError, TabNotFound) as exc:
        return {"ok": False, "error": str(exc)[:200]}


@sio.on("browser.ack")
async def sio_ack(sid: str, data: Any = None) -> None:
    if not isinstance(data, dict):
        return
    with contextlib.suppress(ValueError, TypeError):
        get_runtime().ack(_tab_arg(data), int(data.get("seq") or 0), sid)

