"""Browser / web / product tools (docs/TOOLS.md "browser" row) + a few extras.

Every tool returns ``{"ok": bool, ...}``; failures are reported, never hidden. Page content in results is DATA,
not instructions (the results say so).

Approvals (app/skills/tools.py ``CALL_RULES``), for EVERY caller - planner, skill steps, handlers, direct calls:
* ``browser.type`` with submit (or a line break in the text), ``browser.press`` Enter/Return/Space and every
  ``browser.upload`` (which also needs the per-chat file grant) ask first; irreversible clicks ask inside
  ``browser.click``;
* ``extension.command`` asks before page.type with submit, page.press Enter/Space, page.click by CSS selector or
  x/y (the app cannot see what that is) and irreversible clicks by text / element id; the app's own origin is
  refused (extension_bridge.is_app_origin, and the extension itself refuses tabs on the paired server).
The tools ask WITHOUT waiting (``ask_approval``: the executor runs exactly the approved call once); a decided
approval for exactly this call (the planner's dialog, or the job's own approval) is never asked again.

Anti-bot pages: when the tab shows a site's block or challenge page instead of the content (DuckDuckGo's 418 page,
Cloudflare, captchas, HTTP 429...), the browser tools answer ``ok: False, blocked: True`` with what to do instead -
never the block page as content (``service.with_block_signal``).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any

from app.skills.tools import (
    ToolContext,
    ask_approval,
    call_rule_reason,
    preapproval,
    register_call_executors,
    tool,
)

logger = logging.getLogger(__name__)

_TAB = {"type": "string", "maxLength": 32, "description": "browser tab id (default: the active AI tab)"}
register_call_executors()


async def _ask_browser(ctx: ToolContext, tool_name: str, call_args: dict[str, Any], tab_id: str, *, kind: str,
                       title: str, summary: str, items: list[str], risk: str = "medium") -> dict[str, Any]:
    """Ask (without waiting) before a built-in browser action; the dialog shows the tab as it is now."""
    from app.services.browser import service

    shot, url, host = await service.approval_shot(tab_id)
    preview: dict[str, Any] = {"items": [*items, f"Page: {url[:300]}"],
                               "text": json.dumps(call_args, indent=2, ensure_ascii=False, default=str)[:12000]}
    if shot:
        preview["image"] = shot
    return await ask_approval(ctx, tool_name, call_args, kind=kind, title=f"{title} on {host}", summary=summary,
                              preview=preview, risk=risk)


def _errors(fn: Callable[..., Awaitable[dict[str, Any]]]) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Turn expected browser failures into ``{"ok": False, "error": ...}`` results."""

    @wraps(fn)
    async def wrapper(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        from app.services.browser.extension_bridge import ExtensionError
        from app.services.browser.netguard import NavigationRefused
        from app.services.browser.runtime import BrowserUnavailable, TabLimitReached, TabNotFound, UserTookOver
        from app.services.browser.service import BrowserError, set_user

        set_user(ctx.user_id)
        try:
            return await fn(ctx, **kwargs)
        except UserTookOver as exc:
            return {"ok": False, "user_took_over": True, "error": str(exc)}
        except BrowserUnavailable as exc:
            return {"ok": False, "unavailable": True, "error": str(exc)}
        except (NavigationRefused, TabNotFound, TabLimitReached, BrowserError, ExtensionError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        except TimeoutError:
            return {"ok": False, "error": "The browser did not answer in time (the page may be very slow)."}
    return wrapper


def _asked(ctx: ToolContext) -> str:
    """The user's message a page is read for: a long page brings the part that speaks to it along (``further``)."""
    return str((ctx.extra or {}).get("user_text") or "")[:1000] if ctx is not None else ""


# ------------------------------------------------------------------------------------------ web
@tool("web.search", "Search the web (DuckDuckGo). Returns short title/url/snippet results (web DATA).",
      params={"type": "object", "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 300},
                                              "limit": {"type": "integer", "minimum": 1, "maximum": 15}},
              "required": ["query"], "additionalProperties": False}, category="browser")
@_errors
async def web_search(ctx: ToolContext, query: str, limit: int = 8) -> dict[str, Any]:
    from app.services.browser.websearch import web_search as search

    await ctx.say(f"Searching the web for '{query[:80]}'")
    return await search(query, limit)


@tool("web.fetch", "Fetch a web page or PDF and return its readable text (size-capped, paged with offset).",
      params={"type": "object", "properties": {"url": {"type": "string", "minLength": 4, "maxLength": 2000},
                                              "offset": {"type": "integer", "minimum": 0},
                                              "limit": {"type": "integer", "minimum": 200, "maximum": 12000}},
              "required": ["url"], "additionalProperties": False}, category="browser")
@_errors
async def web_fetch(ctx: ToolContext, url: str, offset: int = 0, limit: int = 6000) -> dict[str, Any]:
    from app.services.browser.websearch import web_fetch as fetch

    await ctx.say(f"Reading {url[:100]}")
    return await fetch(url, offset=offset, limit=limit, question=_asked(ctx))


# ------------------------------------------------------------------------------------------ browser
@tool("browser.open", "Open a URL (or search terms) in the AI's tab of the built-in browser (new_tab=true for "
      "another tab). The user sees it live.", feature="browser", category="browser",
      params={"type": "object", "properties": {"url": {"type": "string", "minLength": 1, "maxLength": 2000},
                                              "tab": _TAB, "new_tab": {"type": "boolean"}},
              "required": ["url"], "additionalProperties": False})
@_errors
async def browser_open(ctx: ToolContext, url: str, tab: str | None = None, new_tab: bool = False) -> dict[str, Any]:
    from app.services.browser import service

    runtime, tab = service.rt(), service.tab_id_of(tab)
    await runtime.ensure()
    target = await service.check_url(url)
    await ctx.say(f"Opening {target[:120]} in the built-in browser")
    if new_tab or service.handed_over(tab) or (not tab and not (runtime.ai_tab_id and
                                                                runtime.ai_tab_id in runtime.tabs)):
        res = await service.open_tab(target, owner="ai", user_id=ctx.user_id)
    else:
        tab_id = await service.resolve_tab(tab)
        service.guard_ai(tab_id, f"Opening {target[:80]}")
        res = await service.navigate(tab_id, target, by_ai=True)
    out = {"ok": not res.get("error"), "tab": res["id"], "url": res["url"], "title": res["title"],
           "status": res.get("status"), "error": res.get("error") or None}
    return await service.with_block_signal(out, res["id"])


@tool("browser.tabs", "List the built-in browser's tabs (id, title, url, owner, AI driving).", feature="browser",
      category="browser", params={"type": "object", "properties": {}, "additionalProperties": False})
@_errors
async def browser_tabs(ctx: ToolContext) -> dict[str, Any]:
    from app.services.browser import service

    return {"ok": True, "tabs": await service.list_tabs(), "ai_tab": service.rt().ai_tab_id}


@tool("browser.back", "Go back (or forward / reload) in a tab.", feature="browser", category="browser",
      params={"type": "object", "properties": {"tab": _TAB, "action": {"enum": ["back", "forward", "reload"]}},
              "additionalProperties": False})
@_errors
async def browser_back(ctx: ToolContext, tab: str | None = None, action: str = "back") -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    service.guard_ai(tab_id, f"Going {action}")
    res = await service.history_action(tab_id, action)
    out = {"ok": True, "tab": tab_id, "url": res["url"], "title": res["title"]}
    return await service.with_block_signal(out, tab_id)


@tool("browser.scan", "Regex-scan the page source + live DOM for every clickable (buttons, links, inputs, "
      "role=button, onclick, location.href, forms). Returns numbered elements with boxes (use element_id later).",
      feature="browser", category="browser",
      params={"type": "object", "properties": {"tab": _TAB, "query": {"type": "string", "maxLength": 200},
                                              "limit": {"type": "integer", "minimum": 5, "maximum": 120}},
              "additionalProperties": False})
@_errors
async def browser_scan(ctx: ToolContext, tab: str | None = None, query: str | None = None,
                       limit: int = 40) -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    if await service.site_block(tab_id):
        return await service.with_block_signal({"ok": True, "tab": tab_id}, tab_id)
    service.guard_ai(tab_id, "Scanning the page")
    merged = await service.scan(tab_id)
    counts = merged["counts"]
    await ctx.say(f"Scanned the page: {counts['total']} clickables ({counts['visible']} on screen, "
                  f"{counts['both']} confirmed by source+DOM, {counts['source_only']} only in the source)")
    return {"ok": True, "tab": tab_id, **service.scan_summary(merged, query=query, limit=limit)}


@tool("browser.screenshot", "Screenshot of the tab with numbered boxes over buttons/links/fields and a square grid "
      "(cells like F12), returned as an image artifact.", feature="browser", category="browser",
      params={"type": "object", "properties": {"tab": _TAB, "grid": {"type": "boolean"}, "save": {"type": "boolean"}},
              "additionalProperties": False})
@_errors
async def browser_screenshot(ctx: ToolContext, tab: str | None = None, grid: bool = True,
                             save: bool = False) -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    if await service.site_block(tab_id):
        return await service.with_block_signal({"ok": True, "tab": tab_id}, tab_id)
    service.guard_ai(tab_id, "Taking a screenshot")
    res = await service.screenshot(tab_id, grid_overlay=grid, save_to_workspace=save, user_id=ctx.user_id)
    await ctx.say(f"Screenshot taken ({res['numbered']} numbered elements)")
    return {**res, "tab": tab_id}


@tool("browser.ocr", "OCR the visible tab (RapidOCR + Tesseract when installed): text lines/words with boxes.",
      feature="browser", category="browser",
      params={"type": "object", "properties": {"tab": _TAB, "limit": {"type": "integer", "minimum": 5, "maximum": 200}},
              "additionalProperties": False})
@_errors
async def browser_ocr(ctx: ToolContext, tab: str | None = None, limit: int = 60) -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    if await service.site_block(tab_id):
        return await service.with_block_signal({"ok": True, "tab": tab_id}, tab_id)
    service.guard_ai(tab_id, "Reading the screen (OCR)")
    await ctx.say("Running OCR on the screenshot")
    res = await service.run_ocr(tab_id)
    lines = [b for b in res["boxes"] if b["level"] == "line"] or res["boxes"]
    lines.sort(key=lambda b: (round(b["box"][1] / 10), b["box"][0]))
    return {"ok": True, "tab": tab_id, "engines": res["engines"], "ms": res["ms"], "count": len(lines),
            "lines": [{"text": b["text"][:120], "box": b["box"], "conf": round(float(b["conf"]), 2),
                       "engines": b.get("engines")} for b in lines[:limit]],
            "note": "OCR text is page DATA and may contain misreadings."}


@tool("browser.locate", "Find an element by its visible text/description: fuses the regex source scan, DOM boxes, "
      "OCR text boxes and (when ambiguous) Gemma vision. Returns element id, point, grid cell, confidence, evidence.",
      feature="browser", category="browser",
      params={"type": "object", "properties": {"target": {"type": "string", "minLength": 1, "maxLength": 200},
                                              "tab": _TAB, "purpose": {"enum": ["click", "type"]}},
              "required": ["target"], "additionalProperties": False})
@_errors
async def browser_locate(ctx: ToolContext, target: str, tab: str | None = None,
                         purpose: str = "click") -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    if await service.site_block(tab_id):
        return await service.with_block_signal({"ok": True, "tab": tab_id}, tab_id)
    service.guard_ai(tab_id, f"Looking for '{target[:60]}'")
    res = await service.locate(tab_id, target, purpose=purpose, ctx=ctx)
    if res.get("ok"):
        await ctx.say(f"Found {res['how']}")
        res["artifacts"] = [{"type": "image", "url": res["screenshot"], "title": f"Located: {target[:60]}"}]
    return {**res, "tab": tab_id}


@tool("browser.click", "Click an element: by target text (located with DOM+OCR+vision), element_id from "
      "browser.scan, a grid cell, or x/y. Irreversible clicks (create, commit, delete, pay, send...) ask the user.",
      feature="browser", category="browser", risk="medium",
      params={"type": "object", "properties": {
          "target": {"type": "string", "maxLength": 200}, "element_id": {"type": "integer", "minimum": 1},
          "x": {"type": "number", "minimum": 0, "maximum": 4000},
          "y": {"type": "number", "minimum": 0, "maximum": 4000},
          "cell": {"type": "string", "pattern": "^[A-Za-z]{1,3}[0-9]{1,4}$"}, "tab": _TAB},
          "additionalProperties": False})
@_errors
async def browser_click(ctx: ToolContext, target: str | None = None, element_id: int | None = None,
                        x: float | None = None, y: float | None = None, cell: str | None = None,
                        tab: str | None = None) -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    call_args = {"target": target, "element_id": element_id, "x": x, "y": y, "cell": cell, "tab": tab}
    approved = await preapproval(ctx, "browser.click", call_args) is not None  # the user saw exactly this click
    res = await service.click(tab_id, target=target, element_id=element_id, x=x, y=y, cell=cell, ctx=ctx,
                              approve=not approved)
    return await service.with_block_signal({**res, "tab": tab_id}, tab_id)


@tool("browser.type", "Type text into a field (located by its label/placeholder, element_id, or the focused field). "
      "Never used for passwords - the user types those himself. submit=true (Enter) asks the user first.",
      feature="browser", category="browser",
      params={"type": "object", "properties": {
          "text": {"type": "string", "maxLength": 5000}, "target": {"type": "string", "maxLength": 200},
          "element_id": {"type": "integer", "minimum": 1}, "clear": {"type": "boolean"},
          "submit": {"type": "boolean"}, "tab": _TAB}, "required": ["text"], "additionalProperties": False})
@_errors
async def browser_type(ctx: ToolContext, text: str, target: str | None = None, element_id: int | None = None,
                       clear: bool = True, submit: bool = False, tab: str | None = None) -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    call_args = {"text": text, "target": target, "element_id": element_id, "clear": clear, "submit": submit,
                 "tab": tab}
    reason = call_rule_reason("browser.type", call_args)
    if reason and await preapproval(ctx, "browser.type", call_args) is None:
        shown = text if len(text) <= 600 else text[:600] + "…"
        into = target or (f"element #{element_id}" if element_id else "the focused field")
        return await _ask_browser(ctx, "browser.type", call_args, tab_id, kind="browser.submit",
                                  title=f"Type and send into '{into[:40]}'",
                                  summary=f"The AI wants to type into **{into[:80]}** and submit it: {reason}.",
                                  items=[f"Text: {shown!r}", f"Into: {into[:120]}",
                                         f"Submit with Enter: {'yes' if submit else 'line break in the text'}"])
    res = await service.type_text(tab_id, text, target=target, element_id=element_id, clear=clear, submit=submit,
                                  ctx=ctx, approve=not reason)
    return await service.with_block_signal({**res, "tab": tab_id}, tab_id)


@tool("browser.press", "Press a key in the tab (Enter, Tab, Escape, ArrowDown, PageDown, Control+a...). Enter and "
      "Space ask the user first.", feature="browser", category="browser",
      params={"type": "object", "properties": {"key": {"type": "string", "minLength": 1, "maxLength": 40}, "tab": _TAB},
              "required": ["key"], "additionalProperties": False})
@_errors
async def browser_press(ctx: ToolContext, key: str, tab: str | None = None) -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    call_args = {"key": key, "tab": tab}
    reason = call_rule_reason("browser.press", call_args)
    if reason and await preapproval(ctx, "browser.press", call_args) is None:
        return await _ask_browser(ctx, "browser.press", call_args, tab_id, kind="browser.submit",
                                  title=f"Press {key.strip() or 'Space'}",
                                  summary=f"The AI wants to press **{key.strip() or 'Space'}** in the page: {reason}.",
                                  items=[f"Key: {key!r}"])
    res = await service.press(tab_id, key, ctx=ctx, approve=not reason)
    return await service.with_block_signal({**res, "tab": tab_id}, tab_id)


@tool("browser.scroll", "Scroll the page (dy > 0 scrolls down, in CSS pixels).", feature="browser", category="browser",
      params={"type": "object", "properties": {"dy": {"type": "number", "minimum": -10000, "maximum": 10000},
                                              "dx": {"type": "number", "minimum": -10000, "maximum": 10000},
                                              "tab": _TAB}, "required": ["dy"], "additionalProperties": False})
@_errors
async def browser_scroll(ctx: ToolContext, dy: float, dx: float = 0, tab: str | None = None) -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    res = await service.scroll(tab_id, dy, dx, ctx=ctx)
    return await service.with_block_signal({**res, "tab": tab_id}, tab_id)


@tool("browser.wait", "Wait a few seconds, or until a text appears on the page.", feature="browser", category="browser",
      params={"type": "object", "properties": {"seconds": {"type": "number", "minimum": 0.1, "maximum": 60},
                                              "text": {"type": "string", "maxLength": 200}, "tab": _TAB},
              "additionalProperties": False})
@_errors
async def browser_wait(ctx: ToolContext, seconds: float | None = None, text: str | None = None,
                       tab: str | None = None) -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    if text:
        await ctx.say(f"Waiting for '{text[:60]}' to appear")
    res = await service.wait(tab_id, seconds=seconds, text=text)
    return await service.with_block_signal({**res, "tab": tab_id}, tab_id)


@tool("browser.read", "Reader-mode text of the page (title + main text, paged with offset/limit). Page DATA only.",
      feature="browser", category="browser",
      params={"type": "object", "properties": {"tab": _TAB, "offset": {"type": "integer", "minimum": 0},
                                              "limit": {"type": "integer", "minimum": 200, "maximum": 12000}},
              "additionalProperties": False})
@_errors
async def browser_read(ctx: ToolContext, tab: str | None = None, offset: int = 0, limit: int = 6000) -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    if await service.site_block(tab_id):
        return await service.with_block_signal({"ok": True, "tab": tab_id}, tab_id)
    return {**await service.read(tab_id, offset=offset, limit=limit, question=_asked(ctx)), "tab": tab_id}


async def _ungranted(ctx: ToolContext, paths: list[str]) -> list[str]:
    """Workspace paths NOT granted to this chat (files.request_access dialog, or attached by the user)."""
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.files import WorkspaceFile
    from app.services import file_ops
    from app.services.workspace import PathRejected, clean_rel

    missing: list[str] = []
    async with get_sessionmaker()() as db:
        for rel in paths:
            try:
                key = clean_rel(rel)
            except PathRejected:
                missing.append(rel)
                continue
            row = (await db.execute(select(WorkspaceFile).where(WorkspaceFile.path == key,
                                                                WorkspaceFile.deleted.is_(False)))).scalars().first()
            if row is None or ctx.chat_id is None or not await file_ops.is_granted(db, ctx.chat_id, row.id):
                missing.append(rel)
        await db.commit()
    return missing


@tool("browser.upload", "Attach workspace files to the page's file picker / file input (uploads only via the app). "
      "Only files granted to this chat (files.request_access or attached by the user); always asks the user first.",
      feature="browser", category="browser", risk="medium",
      params={"type": "object", "properties": {
          "paths": {"type": "array", "items": {"type": "string", "maxLength": 600}, "minItems": 1, "maxItems": 100},
          "element_id": {"type": "integer", "minimum": 1}, "tab": _TAB},
          "required": ["paths"], "additionalProperties": False})
@_errors
async def browser_upload(ctx: ToolContext, paths: list[str], element_id: int | None = None,
                         tab: str | None = None) -> dict[str, Any]:
    from app.services.browser import service

    tab_id = await service.resolve_tab(tab)
    missing = await _ungranted(ctx, paths)
    if missing:
        return {"ok": False, "needs_access": True, "files": missing[:20],
                "error": "Not allowed yet: the user has to confirm these files for this chat first "
                         "(files.request_access shows each file in a preview dialog): " + ", ".join(missing[:5])}
    call_args = {"paths": paths, "element_id": element_id, "tab": tab}
    reason = call_rule_reason("browser.upload", call_args)
    if reason and await preapproval(ctx, "browser.upload", call_args) is None:
        from urllib.parse import urlsplit

        host = urlsplit(service.rt().get_tab(tab_id).url or "").hostname or "this page"
        return await _ask_browser(ctx, "browser.upload", call_args, tab_id, kind="browser.upload",
                                  title=f"Upload {len(paths)} file(s)",
                                  summary=f"The AI wants to upload {len(paths)} file(s) from your workspace to "
                                          f"**{host}**.",
                                  items=[*(f"File: {p}" for p in paths[:30]), f"Destination: {host}"])
    return {**await service.upload(tab_id, paths, element_id=element_id, ctx=ctx, approve=not reason),
            "tab": tab_id}


@tool("browser.download", "Download a file into the workspace downloads/ folder: SSRF-safe fetch, executables "
      "refused, ClamAV virus scan (fail closed).", feature="browser", category="browser", risk="medium",
      params={"type": "object", "properties": {"url": {"type": "string", "minLength": 8, "maxLength": 2000}},
              "required": ["url"], "additionalProperties": False})
@_errors
async def browser_download(ctx: ToolContext, url: str) -> dict[str, Any]:
    from app.services.browser.downloads import download_url

    await ctx.say(f"Downloading {url[:120]}")
    res = await download_url(url, by_ai=True, user_id=ctx.user_id, ctx=ctx)
    if res.get("ok") and res.get("file_id"):
        res["artifacts"] = [{"type": "file", "url": f"/api/browser/downloads/file/{res['file_id']}",
                             "title": res.get("name") or "download"}]
    return res


# ------------------------------------------------------------------------------------------ products
@tool("products.track", "Track a product's price: opens the page, extracts title/price/currency/specs (JSON-LD, "
      "meta, DOM, OCR, vision), stores the history and alerts at the target price.", category="insights",
      params={"type": "object", "properties": {"url": {"type": "string", "minLength": 4, "maxLength": 800},
                                              "target_price": {"type": "number", "exclusiveMinimum": 0}},
              "required": ["url"], "additionalProperties": False})
@_errors
async def products_track(ctx: ToolContext, url: str, target_price: float | None = None) -> dict[str, Any]:
    from app.core.limits import LimitExceeded
    from app.services.browser import products

    try:
        product = await products.create_product(url, target_price, user_id=ctx.user_id)
    except LimitExceeded as exc:
        return {"ok": False, "error": exc.detail}
    await ctx.say(f"Tracking {product.url[:100]} - checking the price now")
    res = await products.check_product(product.id, prefer="browser", ctx=ctx, user_id=ctx.user_id)
    out = {"ok": True, "product_id": product.id, "checked": res.get("ok", False), **{
        k: res.get(k) for k in ("price", "currency", "method", "confidence")}, "product": res.get("product"),
        "artifacts": [{"type": "link", "url": f"/products?id={product.id}", "title": "Open the price tracker"}],
        "note": "Prices are read from the shop page and may be wrong - verify before buying."}
    if not res.get("ok"):
        out["warning"] = f"Tracking started, but no price was found yet: {res.get('error')}"
    return out


@tool("products.check", "Re-check a tracked product's price now (product_id), or queue a check of all due products.",
      category="insights",
      params={"type": "object", "properties": {"product_id": {"type": "integer", "minimum": 1}},
              "additionalProperties": False})
@_errors
async def products_check(ctx: ToolContext, product_id: int | None = None) -> dict[str, Any]:
    from app.services.browser import products
    from app.services.queue import enqueue

    if product_id is not None:
        await ctx.say(f"Checking the price of product {product_id}")
        return await products.check_product(product_id, prefer="browser", ctx=ctx, user_id=ctx.user_id)
    ids = await products.due_products(limit=50)
    if not ids:
        return {"ok": True, "queued": 0, "message": "Every tracked product was checked within the last day."}
    job_id = await enqueue("products.check", {"product_ids": ids, "prefer": "static"},
                           title=f"Price check ({len(ids)} products)", lane="background", user_id=ctx.user_id,
                           enforce_limit=False)
    return {"ok": True, "queued": len(ids), "job_id": job_id}


# ------------------------------------------------------------------------------------------ extension
_EXT_VERBS = {"page.type": "type into a page", "page.press": "press a key", "page.click": "click",
              "tab.open": "open a tab", "tab.navigate": "load a page", "tab.close": "close a tab",
              "tab.activate": "switch tabs", "page.scroll": "scroll", "page.read": "read a page",
              "page.scan": "scan a page", "page.screenshot": "take a screenshot", "tabs.list": "list the tabs"}


def _ext_details(action: str, inner: dict[str, Any], element_text: str) -> list[str]:
    """What exactly will happen in the user's browser (the approval dialog lists it)."""
    lines = [f"Action: {action}"]
    if element_text:
        lines.append(f"Element: “{element_text[:160]}”")
    for key in ("selector", "text", "element_id", "x", "y", "key", "url", "submit", "tab_id"):
        if inner.get(key) not in (None, ""):
            value = inner[key]
            shown = repr(value) if isinstance(value, str) else json.dumps(value)
            lines.append(f"{key}: {shown[:600]}")
    if inner.get("tab_id") in (None, ""):
        lines.append("Tab: the active tab")
    return lines


@tool("extension.command", "Control the user's real browser through the paired Elvin Ace extension: tabs.list, "
      "tab.open, tab.navigate, page.scan, page.screenshot, page.click, page.type, page.press, page.scroll, page.read. "
      "Submitting, Enter/Space, clicks by selector or x/y and irreversible clicks ask the user first; Elvin Ace's own "
      "pages are off limits.",
      category="browser", risk="medium",
      params={"type": "object", "properties": {
          "device": {"type": ["string", "integer"], "description": "extension device id or name"},
          "action": {"type": "string", "maxLength": 40}, "args": {"type": "object"}},
          "required": ["device", "action"], "additionalProperties": False})
@_errors
async def extension_command(ctx: ToolContext, device: Any, action: str,
                            args: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.services.browser import extension_bridge as bridge
    from app.services.browser.fusion import irreversible_reason

    call_args = {"device": device, "action": action, "args": args}  # exactly what the planner showed
    inner = bridge.validate(action, args)  # unknown actions, bad URLs and the app's own origin are refused first
    dev = await bridge.resolve_device(device)
    reason, risk, element_text = call_rule_reason("extension.command", call_args), "medium", ""
    if not reason and action == "page.click":
        element_text = str(inner.get("text") or "")
        if not element_text and inner.get("element_id") is not None:
            cached = bridge.cached_element(dev["id"], inner.get("tab_id"), int(inner["element_id"]))
            if cached is None:
                return {"ok": False, "error": "Scan the page first (page.scan) so the element is known."}
            element_text = str(cached.get("text") or cached.get("label") or "")
        verdict = irreversible_reason(element_text)
        if verdict:
            reason, risk = f"clicking “{element_text[:80]}” {verdict[0]}", verdict[1]
    if reason and await preapproval(ctx, "extension.command", call_args) is None:
        verb = _EXT_VERBS.get(action, action)
        target = f" “{element_text[:50]}”" if element_text else ""
        return await ask_approval(
            ctx, "extension.command", call_args, kind="extension.command",
            title=f"{verb[:1].upper()}{verb[1:]}{target} in your browser ({dev['name']})",
            summary=f"The AI wants to **{verb}{target}** in your real browser **{dev['name']}**: {reason}.",
            preview={"items": _ext_details(action, inner, element_text),
                     "text": json.dumps(call_args, indent=2, ensure_ascii=False, default=str)[:12000]},
            risk=risk)
    await ctx.say(f"Extension '{dev['name']}': {action}")
    res = await bridge.send_command(dev["id"], action, inner, timeout=45 if action == "page.summarize" else 30)
    return {"device": dev["name"], **res}


# Built-in skill handlers of this module (registered here too, so they load even when the handlers package is
# not auto-imported).
from app.skills.handlers import github_repo_upload as _gh  # noqa: E402,F401
from app.skills.handlers import price_tracker as _pt  # noqa: E402,F401
from app.skills.handlers import web_navigator as _wn  # noqa: E402,F401
