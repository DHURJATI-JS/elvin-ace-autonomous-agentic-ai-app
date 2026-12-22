"""What the built-in browser hides on web pages: the user's hidden elements and focus mode ("Unhook"-like).

* **Hidden elements** are rows of ``browser_element_rules`` (element_blocker.py): one sanitised selector per site.
* **Focus mode** hides the distracting parts of some sites. The rules are data - ``focus_rules.json``: selectors per
  site and feature, an optional path they apply to, a version. A feature may name one of the tiny built-in scripts in
  :data:`RULES_JS` (turning YouTube's autoplay off); the file itself never holds code. Which features are on is a
  per-user setting (``user.prefs["browser"]["focus"]``), and one switch turns the whole mode on or off.

:func:`refresh` compiles both into ONE script and gives it to the runtime (``set_page_script``): it runs in every new
document of every tab before the page's own code, in an isolated world the page cannot see, and picks the entries for
the page's site. The CSS goes into a constructed style sheet, which a site's content security policy does not block;
it is put back when a site replaces its style sheets and follows sites that change the address without loading a page.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.models.browser_models import ElementRule
from app.services.browser.selectors import SelectorRefused, sanitize
from app.services.startup import on_startup

logger = logging.getLogger(__name__)

__all__ = ["RULES_JS", "catalog", "compile_rules", "element_css", "ensure", "focus_catalog", "focus_state", "refresh",
           "script_for"]

RULES_FILE = Path(__file__).with_name("focus_rules.json")
PREFS_FOCUS = "focus"
#: Scripts a focus feature may name (implemented in RULES_JS).
SCRIPTS = frozenset({"youtube_autoplay_off"})

RULES_JS = """(() => {
  if (window !== window.top || !/^https?:$/.test(location.protocol)) return;
  const DATA = __DATA__;
  const host = location.hostname.toLowerCase();
  const here = (hosts) => hosts.some((h) => host === h || host.endsWith('.' + h));
  const me = globalThis.__elvinPageRules ||= { sheet: null, css: '', timer: 0, wired: false };
  me.rules = DATA.rules.filter((r) => here(r.h)).map((r) => ({ css: r.c, path: r.p ? new RegExp(r.p) : null }));
  me.scripts = DATA.scripts.filter((s) => here(s.h)).map((s) => s.n);
  const SCRIPTS = {
    youtube_autoplay_off() {
      const on = document.querySelector('.ytp-autonav-toggle-button[aria-checked="true"]');
      if (on) on.click();
    },
  };
  me.tick = () => {
    const css = me.rules.filter((r) => !r.path || r.path.test(location.pathname)).map((r) => r.css).join('\\n');
    if (css || me.sheet) {
      if (!me.sheet) me.sheet = new CSSStyleSheet();
      if (css !== me.css) { me.sheet.replaceSync(css); me.css = css; }
      const sheets = [...document.adoptedStyleSheets];
      if (!sheets.includes(me.sheet)) document.adoptedStyleSheets = [...sheets, me.sheet];
    }
    for (const name of me.scripts) SCRIPTS[name]?.();
  };
  me.tick();
  clearInterval(me.timer);
  me.timer = me.rules.length || me.scripts.length ? setInterval(() => me.tick(), 600) : 0;
  if (!me.wired) {
    me.wired = true;
    const again = () => me.tick();
    document.addEventListener('DOMContentLoaded', again);
    window.addEventListener('load', again);
    window.addEventListener('popstate', again);
    window.navigation?.addEventListener?.('currententrychange', again);
  }
})();"""


# ------------------------------------------------------------------------------------------------ focus rules (data)
@lru_cache(maxsize=1)
def catalog() -> dict[str, Any]:
    """``focus_rules.json``, checked: unknown scripts are dropped."""
    data = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    for site in data["sites"]:
        for feature in site["features"]:
            if feature.get("script") and feature["script"] not in SCRIPTS:
                logger.warning("focus rule %s.%s names an unknown script", site["id"], feature["id"])
                feature.pop("script")
    return data


def _features() -> Iterable[tuple[dict[str, Any], dict[str, Any], str]]:
    for site in catalog()["sites"]:
        for feature in site["features"]:
            yield site, feature, f"{site['id']}.{feature['id']}"


def focus_state(prefs: Any) -> dict[str, Any]:
    """``{"enabled": bool, "features": {"youtube.home_feed": bool, ...}}`` from ``user.prefs``: every known feature,
    the file's default where the user chose nothing."""
    stored = ((prefs or {}).get("browser") or {}).get(PREFS_FOCUS) if isinstance(prefs, dict) else None
    stored = stored if isinstance(stored, dict) else {}
    chosen = stored.get("features") if isinstance(stored.get("features"), dict) else {}
    return {"enabled": stored.get("enabled") is True,
            "features": {key: chosen[key] if isinstance(chosen.get(key), bool) else bool(f.get("default", True))
                         for _, f, key in _features()}}


def focus_catalog(state: dict[str, Any]) -> dict[str, Any]:
    """The switches the page shows: ``{"version", "note", "enabled", "sites": [{id, name, hosts, features: [{key,
    name, help, on}]}]}``."""
    data = catalog()
    return {"version": data["version"], "note": data["note"], "enabled": state["enabled"], "sites": [
        {"id": s["id"], "name": s["name"], "hosts": s["hosts"], "features": [
            {"key": f"{s['id']}.{f['id']}", "name": f["name"], "help": f.get("help", ""),
             "on": state["features"][f"{s['id']}.{f['id']}"]} for f in s["features"]]} for s in data["sites"]]}


# ------------------------------------------------------------------------------------------------ compiling
def element_css(selector: str) -> str:
    """The style rule for one hidden element ("" when the selector is not acceptable any more). Checked again here,
    and it can never match the page's <html> or <body>."""
    try:
        return f"{sanitize(selector)}:not(html):not(body){{display:none!important}}"
    except SelectorRefused as exc:
        logger.warning("element rule skipped: %s", exc)
        return ""


def compile_rules(elements: Iterable[tuple[str, str]], focus: dict[str, Any] | None = None) -> dict[str, Any]:
    """``{"rules": [{h: hosts, p: path regex, c: css}], "scripts": [{h, n}]}``. ``elements``: (site, selector)."""
    by_site: dict[str, list[str]] = {}
    for site, selector in elements:
        css = element_css(selector)
        if css:
            by_site.setdefault(site, []).append(css)
    rules = [{"h": [site], "p": "", "c": "\n".join(css)} for site, css in by_site.items()]
    scripts = []
    if focus and focus["enabled"]:
        for site, feature, key in _features():
            if not focus["features"].get(key):
                continue
            if feature.get("hide"):
                rules.append({"h": site["hosts"], "p": feature.get("path", ""),
                              "c": "\n".join(f"{s}{{display:none!important}}" for s in feature["hide"])})
            if feature.get("script"):
                scripts.append({"h": site["hosts"], "n": feature["script"]})
    return {"rules": rules, "scripts": scripts}


def script_for(compiled: dict[str, Any]) -> str:
    return RULES_JS.replace("__DATA__", json.dumps(compiled, ensure_ascii=True).replace("</", "<\\/"))


# ------------------------------------------------------------------------------------------------ into the browser
_loaded = False


async def refresh() -> None:
    """Read the rules and the setting again and apply them in every open tab (after each change, and at startup)."""
    global _loaded
    from app.models.user import User
    from app.services.browser.runtime import get_runtime

    runtime = get_runtime()
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(ElementRule.site, ElementRule.selector).where(ElementRule.enabled.is_(True))
                                 .order_by(ElementRule.id))).all()
        users = select(User).order_by(User.id).limit(1)
        if runtime.user_id is not None:
            users = select(User).where(User.id == runtime.user_id)
        user = (await db.execute(users)).scalar_one_or_none()
        prefs = user.prefs if user is not None else {}
    await runtime.set_page_script(script_for(compile_rules([(r[0], r[1]) for r in rows], focus_state(prefs))))
    _loaded = True


async def ensure() -> None:
    """Load the rules before the first page opens (normally done at startup). Never keeps a page from opening."""
    if _loaded:
        return
    try:
        await refresh()
    except Exception:  # browsing works without them; the next page tries again
        logger.exception("page rules could not be loaded")


@on_startup
async def _load_at_startup(settings: Any) -> None:
    await ensure()
