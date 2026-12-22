"""UI check: opens the app's pages in a headless browser at phone, tablet and desktop width and reports layout problems.

Used by ``run_stress.py --ui`` (stored with the run, shown on /results) and on its own against the demo instance::

    .venv/Scripts/python.exe scripts/stress/ui_check.py --themes dark,light --shots data/ui-audit

**Read-only.** It signs in, opens pages and looks. It never clicks or types on a page, and every request a page makes
by itself that could change data (POST, PUT, PATCH, DELETE) is stopped in the browser.

Problems (``severity`` error = the page view fails, warn = worth a look): ``overflow`` (the page scrolls sideways or
something sticks out of the screen), ``offscreen`` / ``covered`` / ``target`` (a control outside the screen, under
another element, or under 24 x 24 px right next to another one on a phone), ``contrast`` (under 3:1 error, under 4.5:1
warn), ``cut`` (cut text without a tooltip), ``loading`` / ``image`` (never finished), ``console`` / ``request`` /
``http`` (script errors, failed requests, no 200 answer).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parents[2]
WIDTHS: tuple[tuple[str, int, int], ...] = (("phone", 375, 812), ("tablet", 768, 1024), ("desktop", 1440, 900))
#: (key, label, path, main page = opened by the stress test). ``{chat}`` ... become the id of the newest item.
PAGES: tuple[tuple[str, str, str, bool], ...] = (
    ("results", "Stress-test results", "/results", True), ("stress", "Public stress summary", "/stress", True),
    ("loadtest", "Project load test", "/code/p/{project}/loadtest", True), ("login", "Sign in", "/auth/login", True),
    ("legal", "Disclaimer", "/legal", True), ("chat", "Chat", "/chat/{chat}", True),
    ("projects", "Projects", "/projects", True), ("code", "Code", "/code", True),
    ("code_project", "Code project", "/code/p/{project}", True),
    ("code_editor", "Code editor", "/code/p/{project}/editor", False),
    ("code_history", "Code history", "/code/p/{project}/history", False),
    ("code_vulns", "Vulnerabilities", "/code/p/{project}/vulns", False),
    ("code_bughunt", "Bug Hunt", "/code/p/{project}/bughunt", False),
    ("code_git", "Git", "/code/p/{project}/git", False), ("code_github", "GitHub", "/code/github", False),
    ("code_clone", "Clone a repository", "/code/clone", False), ("browser", "Browser", "/browser", True),
    ("files", "Files", "/files", True), ("office", "Office", "/office", True),
    ("office_doc", "Document editor", "/office/doc/{doc}", False),
    ("office_sheet", "Spreadsheet editor", "/office/sheet/{sheet}", False),
    ("office_slides", "Slides editor", "/office/slides/{slides}", False), ("charts", "Charts", "/charts", True),
    ("chart", "Chart", "/charts/{viz}", False), ("media", "Media", "/media", True),
    ("characters", "Characters", "/characters", True), ("live", "Live talk", "/live", True),
    ("immersive", "Immersive talk", "/live/immersive", False), ("notes", "Notes", "/notes", True),
    ("todos", "To-dos", "/todos", True), ("reminders", "Reminders", "/reminders", True),
    ("scheduled", "Scheduled", "/scheduled", True), ("contacts", "Contacts", "/contacts", True),
    ("mail", "Mail", "/mail", True), ("planner", "Planner", "/planner", True),
    ("plan", "Plan", "/planner/{plan}", False),
    ("estimator", "Cost estimator", "/estimator", True), ("products", "Products", "/products", True),
    ("news", "News", "/insights/news", True), ("scams", "Scams", "/insights/scams", True),
    ("market", "Market", "/insights/market", True), ("memory", "Memory", "/memory", True),
    ("knowledge", "Knowledge", "/knowledge", True), ("skills", "Skills", "/skills", True),
    ("devices", "Devices", "/devices", True), ("vault", "Passwords", "/vault", True),
    ("system", "System", "/system", True), ("settings", "Settings", "/settings", True),
    ("models", "AI models", "/settings/models", True), ("api_keys", "API keys", "/api-keys", True),
    ("help", "Docs", "/help", True),
)
PUBLIC = frozenset({"stress", "login", "legal"})  # opened without a login
MAX_ISSUES = 12  # kept per page view
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")

#: Runs inside the page: reads the layout, changes nothing. Returns [{kind, severity, where, detail}].
PROBE_JS = r"""
(opts) => {
  const out = [], doc = document.documentElement, vw = doc.clientWidth, vh = window.innerHeight;
  const main = document.getElementById("main"), styles = new Map();
  const style = (el) => { let s = styles.get(el); if (!s) styles.set(el, s = getComputedStyle(el)); return s; };
  const name = (el) => { const c = (typeof el.className === "string" ? el.className : "").split(/\s+/).filter((x) => x && !/[:[\]/]/.test(x)).slice(0, 2);
    return el.tagName.toLowerCase() + (el.id ? `#${el.id}` : c.length ? `.${c.join(".")}` : ""); };
  const where = (el) => { const home = el.parentElement?.closest("[id]"); return home && home !== doc ? `${name(home)} ${name(el)}` : name(el); };
  const label = (el) => (el.getAttribute("aria-label") || el.innerText || el.value || el.placeholder || "").trim().replace(/\s+/g, " ").slice(0, 50);
  const shown = (el) => el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
  const add = (kind, severity, el, detail) => out.push({ kind, severity, where: where(el), detail });
  const up = (el, test) => { for (let p = el.parentElement; p && p !== doc; p = p.parentElement) if (test(p)) return p; return null; };
  const scrolls = (p) => p !== main && p !== document.body && /auto|scroll/.test(style(p).overflowX);
  const parked = (el) => { for (let p = el; p && p !== document.body; p = p.parentElement) { // a closed drawer outside the screen
    const r = p.getBoundingClientRect(); if (r.width && (r.right <= 1 || r.left >= vw - 1)) return true; } return false; };
  const flat = (el) => up(el, (p) => { const r = p.getBoundingClientRect(); return (r.height < 2 && style(p).overflowY !== "visible") || (r.width < 2 && style(p).overflowX !== "visible"); }); // inside a collapsed box
  const visible = [...document.body.querySelectorAll("*")].filter((el) => !el.ownerSVGElement && shown(el) && !el.closest(".aurora, .sr-only") && !flat(el));

  for (const box of [doc, main]) if (box && box.scrollWidth > box.clientWidth + 1) add("overflow", "error", box, `scrolls sideways: ${box.scrollWidth} px of content in ${box.clientWidth} px`);
  for (const el of visible) { // the outermost element that sticks out, unless something scrolls or clips it
    const r = el.getBoundingClientRect(), pr = el.parentElement.getBoundingClientRect();
    if (r.width < 2 || r.height < 2 || (r.right <= vw + 1 && r.left >= -1) || pr.right > vw + 1 || pr.left < -1) continue;
    if (parked(el) || up(el, (p) => scrolls(p) || (p !== document.body && p.id !== "app" && /hidden|clip/.test(style(p).overflowX)))) continue;
    add("overflow", "error", el, `sticks out: ${Math.round(r.left)}..${Math.round(r.right)} px on a ${vw} px screen`);
  }

  const boxes = visible.filter((el) => el.matches("a[href], button, input:not([type=hidden]), select, textarea, summary, [role=button], [role=tab], [role=switch]")
    && style(el).pointerEvents !== "none" && !parked(el)).map((el) => ({ el, r: el.getBoundingClientRect() })).filter((b) => b.r.width >= 1 && b.r.height >= 1);
  const dialog = [...document.querySelectorAll(".dialog-backdrop")].some(shown), seen = new Set();
  const away = (el, x, y) => up(el, (p) => { // scrolled out of its own scroll box at this point
    if (style(p).overflowX === "visible" && style(p).overflowY === "visible") return false;
    const q = p.getBoundingClientRect(); return x < q.left || x > q.right || y < q.top || y > q.bottom; });
  const floats = (el) => { for (let p = el; p && p !== doc; p = p.parentElement) if (/fixed|sticky/.test(style(p).position)) return p; return null; };
  for (const { el, r } of boxes) {
    const clip = up(el, (p) => scrolls(p) || /hidden|clip/.test(style(p).overflowX));
    const c = clip?.getBoundingClientRect();
    if (clip && !scrolls(clip) && (r.right > c.right + 3 || r.left < c.left - 3)) add("offscreen", "error", el, `"${label(el)}" is cut off by ${name(clip)}`);
    else if (!(clip && scrolls(clip)) && (r.right > vw + 2 || r.left < -2)) add("offscreen", "error", el, `"${label(el)}" is at ${Math.round(r.left)}..${Math.round(r.right)} px on a ${vw} px screen`);
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    if (dialog || x < 0 || y < 0 || x >= vw || y >= vh) continue;
    if (away(el, x, y)) continue;
    const hit = document.elementFromPoint(x, y);
    if (!hit || el.contains(hit) || hit.contains(el) || el.closest("label")?.contains(hit) || (el.matches("input") && el.parentElement.contains(hit))) continue;
    const bar = floats(hit); // content scrolls out from under a fixed or sticky bar
    if (bar && !bar.contains(el) && main && main.scrollHeight > main.clientHeight + 2) continue;
    const key = where(el) + where(hit);
    if (!seen.has(key)) { seen.add(key); add("covered", "error", el, `"${label(el)}" is under ${where(hit)}`); }
  }
  if (opts.touch) { // WCAG 2.2 target size: 24 x 24 px, or enough room around a smaller one
    const area = (b) => (b.el.matches("input[type=checkbox], input[type=radio]") && b.el.closest("label") || b.el).getBoundingClientRect();
    const areas = boxes.map(area);
    boxes.forEach((b, i) => {
      const r = areas[i];
      if ((r.width >= 24 && r.height >= 24) || (b.el.tagName === "A" && style(b.el).display === "inline")) return;
      const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
      if (away(b.el, cx, cy)) return;
      const near = boxes.find((o, k) => { // a 24 px circle around it must not touch another control (or a small one's circle)
        const q = areas[k];
        if (k === i || o.el.contains(b.el) || b.el.contains(o.el) || away(o.el, q.left + q.width / 2, q.top + q.height / 2)) return false;
        return Math.hypot(Math.max(q.left - cx, 0, cx - q.right), Math.max(q.top - cy, 0, cy - q.bottom)) < 12
          || ((q.width < 24 || q.height < 24) && Math.hypot(q.left + q.width / 2 - cx, q.top + q.height / 2 - cy) < 24);
      });
      if (near) add("target", "error", b.el, `"${label(b.el)}" is ${Math.round(r.width)} x ${Math.round(r.height)} px, right next to "${label(near.el)}"`);
    });
  }

  const ctx = Object.assign(document.createElement("canvas"), { width: 1, height: 1 }).getContext("2d", { willReadFrequently: true }), known = new Map();
  const rgba = (v) => { let c = known.get(v); if (!c) { ctx.clearRect(0, 0, 1, 1); ctx.fillStyle = v; ctx.fillRect(0, 0, 1, 1); const d = ctx.getImageData(0, 0, 1, 1).data; known.set(v, c = [d[0], d[1], d[2], d[3] / 255]); } return c; };
  const over = (a, b) => [0, 1, 2].map((i) => a[i] * a[3] + b[i] * (1 - a[3]));
  const lum = (c) => { const f = (v) => ((v /= 255) <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4); return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]); };
  const behind = (el) => { const layers = []; // null: a picture or gradient is behind the text
    for (let p = el; p; p = p.parentElement) { const s = style(p); if (s.backgroundImage !== "none") return null; const c = rgba(s.backgroundColor); if (c[3]) layers.push(c); if (c[3] > 0.99) break; }
    return layers.reverse().reduce((base, layer) => over(layer, base), [255, 255, 255]); };
  const faint = new Map();
  for (const el of visible) {
    const own = [...el.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent.trim()).join(" ").trim();
    if (!own || el.closest("svg, canvas, option")) continue;
    const s = style(el), r = el.getBoundingClientRect();
    if (r.width < 2 || parked(el)) continue;
    if (/hidden|clip/.test(s.overflowX) && el.scrollWidth > el.clientWidth + 1 && !el.closest("[title], .truncate, a[href], button, summary")) // .truncate: core/tooltips.js shows the rest
      add("cut", "warn", el, `"${own.slice(0, 50)}" is cut off`);
    const bg = el.closest(":disabled, [aria-disabled=true], .cv-surface, .sl-thumb, .hub-prev, .dc-paper") || el.closest("label")?.control?.disabled || // disabled, or a document with its own colours
      s.webkitBackgroundClip === "text" ? null : behind(el);
    if (!bg) continue;
    const fg = rgba(s.color).slice();
    for (let p = el; p && p !== doc; p = p.parentElement) fg[3] *= Number(style(p).opacity);
    const a = lum(over(fg, bg)), b = lum(bg), value = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05), px = parseFloat(s.fontSize);
    const large = px >= 24 || (px >= 18.6 && Number(s.fontWeight) >= 700);
    if (value >= (large ? 3 : 4.5)) continue;
    const key = s.color + bg.map((v) => Math.round(v / 8)), f = faint.get(key);
    if (f) f.n += 1; else faint.set(key, { n: 1, value, el, own, px });
  }
  for (const f of faint.values()) add("contrast", f.value < 3 ? "error" : "warn", f.el, `${f.value.toFixed(1)}:1 for "${f.own.slice(0, 40)}" (${f.px}px)${f.n > 1 ? ` and ${f.n - 1} more` : ""}`);

  const waiting = visible.filter((el) => el.matches(".skeleton, .animate-spin, [aria-busy=true]"));
  if (waiting.length) add("loading", "error", waiting[0], `${waiting.length} placeholder(s) still loading`);
  for (const img of document.images) if (shown(img) && img.complete && !img.naturalWidth && img.getAttribute("src")) add("image", "error", img, `picture did not load: ${img.getAttribute("src").slice(0, 80)}`);
  return out;
}
"""  # noqa: E501 - JavaScript
#: Height of all content (the app shell scrolls inside #main) - for full-page pictures.
HEIGHT_JS = """() => { const m = document.getElementById("main"), d = document.documentElement.scrollHeight;
  return m ? Math.max(d, Math.ceil(m.getBoundingClientRect().top + m.scrollHeight)) : d; }"""


class UiCheckError(RuntimeError):
    """The check could not run at all (no browser, login refused, unknown page)."""


@dataclass
class Options:
    host: str
    user: str
    password: str = field(repr=False)
    pages: tuple[str, ...] = ()  # keys, "all", or empty = the main pages
    widths: tuple[tuple[str, int, int], ...] = WIDTHS
    themes: tuple[str, ...] = ("dark",)
    shots: Path | None = None  # folder for pictures of every page view
    concurrency: int = 3
    timeout_s: float = 20.0


# ------------------------------------------------------------------------------------------------ results
def finish_row(row: dict[str, Any]) -> dict[str, Any]:
    """Sort (errors first), clean, count and cap the issues; ``ok`` = no error."""
    issues = sorted(({"kind": str(i.get("kind") or "")[:20],
                      "severity": "error" if i.get("severity") == "error" else "warn",
                      "where": str(i.get("where") or "")[:160], "detail": str(i.get("detail") or "")[:240]}
                     for i in row.get("issues") or []), key=lambda i: (i["severity"], i["kind"]))
    errors = sum(1 for i in issues if i["severity"] == "error")
    return {**row, "ok": errors == 0, "errors": errors, "warnings": len(issues) - errors, "issues": issues[:MAX_ISSUES]}


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Totals of a check: page views that passed, per width, and the load times."""
    widths: dict[str, dict[str, int]] = {}
    for r in rows:
        w = widths.setdefault(r["width"], {"checked": 0, "passed": 0})
        w["checked"] += 1
        w["passed"] += int(bool(r["ok"]))
    loads = sorted(r["load_ms"] for r in rows if r.get("load_ms"))
    return {"pages": len({r["page"] for r in rows}), "checked": len(rows), "passed": sum(bool(r["ok"]) for r in rows),
            "errors": sum(r["errors"] for r in rows), "warnings": sum(r["warnings"] for r in rows), "widths": widths,
            "median_load_ms": loads[len(loads) // 2] if loads else None, "max_load_ms": loads[-1] if loads else None}


def summary_lines(result: dict[str, Any], limit: int = 12, *, every: bool = False) -> list[str]:
    """What run_stress.py prints (ASCII). ``every``: each issue of each page view instead of the first one."""
    s = result["summary"]
    lines = [f"UI check: {s['passed']} of {s['checked']} page views passed ({s['pages']} pages), {s['errors']} "
             f"problem(s), {s['warnings']} warning(s), median load {s['median_load_ms'] or 0} ms"]
    bad = [r for r in result["rows"] if not r["ok"] or (every and r["issues"])]
    for r in bad[:limit]:
        for i in r["issues"] if every else r["issues"][:1]:
            lines.append(f"  {r['page']} {r['width']}/{r['theme']}: {i['severity']} {i['kind']} | {i['where']} | "
                         f"{i['detail']}")
    if len(bad) > limit:
        lines.append(f"  ... and {len(bad) - limit} more page views with problems")
    return [line[:230].encode("ascii", "replace").decode("ascii") for line in lines]


def page_list(keys: Iterable[str] = ()) -> list[tuple[str, str, str]]:
    wanted = {k for k in keys if k}
    unknown = wanted - {"all"} - {p[0] for p in PAGES}
    if unknown:
        raise UiCheckError(f"unknown page(s): {', '.join(sorted(unknown))}")
    return [(k, label, path) for k, label, path, main in PAGES if "all" in wanted or (k in wanted if wanted else main)]


# ------------------------------------------------------------------------------------------------ browser
async def _guard(route: Any) -> None:
    """Pages may only read: a request that could change data never leaves the browser."""
    if route.request.method in SAFE_METHODS or urlsplit(route.request.url).path.startswith("/socket.io/"):
        await route.continue_()
    else:
        await route.abort("blockedbyclient")


async def _login(browser: Any, o: Options) -> dict[str, Any]:
    """Sign in once (the only POST of the check); returns the browser state with the session cookie."""
    context = await browser.new_context()
    try:
        page = await context.new_page()
        await page.goto(f"{o.host}/auth/login", wait_until="domcontentloaded", timeout=o.timeout_s * 1000)
        await page.locator("[name=username]").first.fill(o.user)
        await page.locator("[name=password]").first.fill(o.password)
        await page.locator("[name=password]").first.press("Enter")
        await page.wait_for_url(lambda url: "/auth/login" not in str(url), timeout=o.timeout_s * 1000)
        return await context.storage_state()
    except Exception as exc:  # noqa: BLE001 - its message may quote the typed values: only the type is shown
        raise UiCheckError(f"could not sign in at {o.host} ({type(exc).__name__})") from None
    finally:
        await context.close()


async def _newest(context: Any, host: str) -> dict[str, str]:
    """Ids for the pages that show one item, read from the list APIs; missing ones are left out."""
    sources = {"chat": ("/api/chats?limit=1", ""), "project": ("/api/projects?limit=1", ""),
               "plan": ("/api/plans?limit=1", ""), "viz": ("/api/viz?limit=1", ""),
               "doc": ("/api/files?category=documents&limit=50", ".edoc"),
               "sheet": ("/api/files?category=spreadsheets&limit=50", ".esheet"),
               "slides": ("/api/files?category=presentations&limit=50", ".eslides")}
    found = {}
    for key, (path, suffix) in sources.items():
        try:
            response = await context.request.get(f"{host}{path}", timeout=8000)
            items = (await response.json()).get("items") or []
            found[key] = next(str(i["id"]) for i in items if str(i.get("name") or "").endswith(suffix))
        except Exception:  # noqa: BLE001, S112 - an optional page: it is reported as "not opened"
            continue
    return found


async def _visit(context: Any, o: Options, row: dict[str, Any], height: int) -> dict[str, Any]:
    page = await context.new_page()
    busy: set[Any] = set()
    issues: list[dict[str, Any]] = []

    def error(kind: str, where: str, detail: str) -> None:
        issue = {"kind": kind, "severity": "error", "where": where, "detail": detail}
        if issue not in issues:
            issues.append(issue)

    def live(request: Any) -> bool:
        return "/socket.io/" in request.url or request.resource_type in ("media", "websocket", "eventsource")

    def on_response(r: Any) -> None:
        if r.status >= 400 and r.request.method in SAFE_METHODS and r.request.resource_type != "document":
            error("request", row["path"], f"{r.status} {r.request.method} {urlsplit(r.url).path}")

    def on_console(m: Any) -> None:
        own = m.text.startswith("Failed to load resource") or "ERR_BLOCKED_BY_CLIENT" in m.text
        if m.type == "error" and not own:
            error("console", "script", m.text)

    page.on("request", lambda r: None if live(r) else busy.add(r))
    page.on("requestfinished", busy.discard)
    page.on("requestfailed", busy.discard)
    page.on("response", on_response)
    page.on("console", on_console)
    page.on("pageerror", lambda e: error("console", "script", str(e)))
    try:
        response = await page.goto(o.host + row["path"], wait_until="load", timeout=o.timeout_s * 1000)
        if response is None or response.status >= 400:
            error("http", row["path"], f"answered {response.status if response else 'nothing'}")
        elif urlsplit(page.url).path != row["path"]:
            error("http", row["path"], f"was sent on to {urlsplit(page.url).path}")
        row["load_ms"] = await page.evaluate("Math.round(performance.getEntriesByType('navigation')[0].loadEventEnd)")
        end, quiet = time.monotonic() + 5, 0
        while time.monotonic() < end and quiet < 4:  # until the page's own requests are answered
            await page.wait_for_timeout(100)
            quiet = 0 if busy else quiet + 1
        await page.wait_for_timeout(300)
        issues += await page.evaluate(PROBE_JS, {"touch": row["width"] == "phone"})
        if o.shots is not None:
            tall = min(int(await page.evaluate(HEIGHT_JS)), 4000)
            await page.set_viewport_size({"width": row["px"], "height": max(tall, height)})
            await page.wait_for_timeout(150)
            o.shots.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(o.shots / f"{row['page']}-{row['width']}-{row['theme']}.png"))
    except Exception as exc:  # noqa: BLE001 - one broken page must not end the check
        error("http", row["path"], f"{type(exc).__name__}: {str(exc).splitlines()[0]}")
    finally:
        await page.close()
    return finish_row({**row, "issues": issues})


async def check(o: Options, log: Callable[[str], None] = lambda _t: None) -> dict[str, Any]:
    """Open every page at every width: ``{"summary", "rows", "skipped"}``."""
    from playwright.async_api import async_playwright

    o.host = o.host.rstrip("/")
    pages = page_list(o.pages)
    rows: list[dict[str, Any]] = []
    skipped: list[str] = []
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - turned into one clear message
            raise UiCheckError(f"no browser ({type(exc).__name__}): run  python -m playwright install chromium"
                               ) from None
        try:
            state = await _login(browser, o)
            reader = await browser.new_context(storage_state=state)
            ids = await _newest(reader, o.host)
            await reader.close()
            opened = []
            for key, label, path in pages:
                try:
                    opened.append((key, label, path.format(**ids)))
                except KeyError as missing:
                    skipped.append(f"{label}: there is no {missing.args[0]} yet")
            gate = asyncio.Semaphore(max(1, o.concurrency))

            async def visit(context: Any, row: dict[str, Any], height: int) -> dict[str, Any]:
                async with gate:
                    return await _visit(context, o, row, height)

            for theme in o.themes:
                for width, px, height in o.widths:
                    contexts = []
                    for login in (state, None):  # signed in, and as a visitor for the public pages
                        context = await browser.new_context(
                            storage_state=login, viewport={"width": px, "height": height}, reduced_motion="reduce",
                            has_touch=width == "phone", is_mobile=width == "phone", service_workers="block",
                            color_scheme="light" if theme == "light" else "dark")
                        await context.add_cookies([{"name": "theme", "value": theme, "url": o.host}])
                        await context.route("**/*", _guard)
                        contexts.append(context)
                    done = await asyncio.gather(*(visit(
                        contexts[key in PUBLIC], {"page": key, "label": label, "path": path, "width": width, "px": px,
                                                  "theme": theme}, height) for key, label, path in opened))
                    rows += done
                    passed = sum(r["ok"] for r in done)
                    log(f"UI check, {width} ({px} px, {theme}): {passed} of {len(done)} pages passed")
                    for context in contexts:
                        await context.close()
        finally:
            await browser.close()
    return {"summary": summarise(rows), "rows": rows, "skipped": skipped}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--pages", default="", help="comma separated page keys, or 'all' (default: the main pages)")
    ap.add_argument("--widths", default="phone,tablet,desktop")
    ap.add_argument("--themes", default="dark", help="dark,light")
    ap.add_argument("--shots", default="", help="save a picture of every page view in this folder")
    ap.add_argument("--json", default="", help="write the full result to this file")
    args = ap.parse_args(argv)
    sys.path.insert(0, str(BASE_DIR / "scripts"))
    from demo_instance import DemoError, demo_login  # on its own it only looks at the demo instance

    def names(text: str) -> tuple[str, ...]:
        return tuple(t.strip() for t in text.split(",") if t.strip())

    try:
        host, user, password = demo_login()
        result = asyncio.run(check(Options(
            host=host, user=user, password=password, pages=names(args.pages), themes=names(args.themes),
            widths=tuple(w for w in WIDTHS if w[0] in names(args.widths)),
            shots=Path(args.shots).resolve() if args.shots else None), log=print))
    except (DemoError, UiCheckError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
    print(os.linesep.join(summary_lines(result, limit=500, every=True)))
    for line in result["skipped"]:
        print(f"  not opened - {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
