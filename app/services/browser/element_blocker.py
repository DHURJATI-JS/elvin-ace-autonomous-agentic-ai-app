""""Hide element": what did the user click, which selector finds it again, and the rules that hide it.

:func:`pick` asks the page about the element under a point (and its ancestors), lets selectors.py build candidate
selectors, has the page count what each of them matches and keeps the best: ``this`` matches only the clicked element,
``similar`` the repeated items it belongs to (cards, rows, ads). ``up`` walks to the enclosing element ("Larger").
Nothing changes on the page until a rule is saved; what the page answers is DATA and is sanitised before use.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import LIMITS, LimitExceeded, enforce_count
from app.models.browser_models import ElementRule
from app.services.browser import selectors
from app.services.browser.selectors import SelectorRefused

__all__ = ["SelectorRefused", "add_rule", "pick", "public", "site_of", "sites"]

UP_MAX = 12
BOXES_MAX = 60
_FIND_JS = """
  let el = document.elementFromPoint(x, y);
  if (el && el.ownerSVGElement) el = el.ownerSVGElement;
  if (el && el.tagName.toLowerCase() === 'svg' && el.parentElement) el = el.parentElement;
  const top = [document.body, document.documentElement];
  let moved = 0;
  while (el && moved < up && el.parentElement && !top.includes(el.parentElement)) { el = el.parentElement; moved += 1; }
  if (!el || top.includes(el)) return null;
"""
PICK_JS = "({x, y, up}) => {" + _FIND_JS + """
  const KEYS = ['data-testid', 'data-test-id', 'data-test', 'data-qa', 'data-cy', 'data-component', 'data-ad-slot',
                'data-ad-name', 'data-widget', 'data-module', 'itemprop', 'name', 'aria-label', 'role'];
  const chain = [];
  for (let n = el; n && !top.includes(n) && chain.length < 12; n = n.parentElement) {
    const attrs = {};
    for (const k of KEYS) { const v = n.getAttribute(k); if (v) attrs[k] = v.slice(0, 120); }
    let nth = 1, same = 0;
    for (const s of n.parentElement ? n.parentElement.children : []) if (s.tagName === n.tagName) { same += 1; if (s === n) nth = same; }
    chain.push({tag: n.tagName.toLowerCase(), id: String(n.id || '').slice(0, 120), classes: [...n.classList].slice(0, 16).map((c) => c.slice(0, 80)), attrs, nth, same});
  }
  const r = el.getBoundingClientRect();
  const w = Math.max(0, Math.min(r.right, innerWidth) - Math.max(r.left, 0));
  const h = Math.max(0, Math.min(r.bottom, innerHeight) - Math.max(r.top, 0));
  return {chain, up: moved, larger: !!el.parentElement && !top.includes(el.parentElement),
          text: String(el.innerText || el.getAttribute('aria-label') || el.getAttribute('alt') || el.getAttribute('title') || '').replace(/\\s+/g, ' ').trim().slice(0, 160),
          box: [r.left, r.top, r.width, r.height].map(Math.round), covers: (w * h) / Math.max(1, innerWidth * innerHeight)};
}"""  # noqa: E501 - JavaScript
COUNT_JS = "({x, y, up, list}) => {" + _FIND_JS + """
  return list.map((s) => {
    try {
      const all = [...document.querySelectorAll(s)].filter((n) => !top.includes(n));
      const boxes = [];
      for (const n of all) {
        const r = n.getBoundingClientRect();
        if (r.width > 1 && r.height > 1 && r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth) boxes.push([r.left, r.top, r.width, r.height].map(Math.round));
        if (boxes.length >= LIMIT) break;
      }
      return {count: all.length, self: el.matches(s), around: !!el.closest(s), boxes};
    } catch (e) { return null; }
  });
}""".replace("LIMIT", str(BOXES_MAX))  # noqa: E501 - JavaScript


def site_of(url: str) -> str:
    """The site of a web page ("" for anything else)."""
    parts = urlsplit(url or "")
    return selectors.normal_site(parts.hostname) if parts.scheme in ("http", "https") else ""


async def pick(tab_id: str, x: float, y: float, up: int = 0) -> dict[str, Any]:
    """The element at a point of the page view and the selectors that would hide it (see the module docstring)."""
    from app.services.browser.service import BrowserError, rt

    runtime = rt()
    site = site_of(runtime.get_tab(tab_id).url)
    if not site:
        raise BrowserError("Open a web page first - elements are hidden per web site.")
    where = {"x": float(x), "y": float(y), "up": max(0, min(int(up), UP_MAX))}
    facts = await runtime.call(runtime.evaluate_inner, tab_id, PICK_JS, where, call_timeout=15)
    if not isinstance(facts, dict) or not facts.get("chain"):
        raise BrowserError("There is nothing to hide here - click a part of the page.")
    built = selectors.build(facts["chain"])
    wanted = list(dict.fromkeys([*built["this"], *built["similar"]]))
    found = await runtime.call(runtime.evaluate_inner, tab_id, COUNT_JS, {**where, "list": wanted}, call_timeout=15)
    counts = dict(zip(wanted, found or [], strict=False))

    def option(selector: str) -> dict[str, Any]:
        info = counts[selector]
        return {"selector": selector, "count": int(info["count"]), "boxes": info["boxes"]}

    exact = [s for s in built["this"] if counts.get(s) and counts[s]["self"]]
    this = next((s for s in exact if counts[s]["count"] == 1), None)
    similar = next((s for s in built["similar"] if counts.get(s) and counts[s]["around"]
                    and counts[s]["count"] > 1), None)
    if this is None and exact:  # nothing tells it apart from its look-alikes: hiding it hides them too
        similar = similar or min(exact, key=lambda s: counts[s]["count"])
    return {"ok": True, "site": site, "element": {"tag": str(facts["chain"][0]["tag"])[:40], "text": facts.get("text"),
                                                  "box": facts.get("box"), "up": facts.get("up", 0),
                                                  "larger": bool(facts.get("larger"))},
            "covers": round(float(facts.get("covers") or 0), 2), "this": option(this) if this else None,
            "similar": option(similar) if similar and similar != this else None,
            "note": "" if this or similar else "This part has no name to find it by again - choose “Larger” to hide "
                                               "the box around it."}


def public(rule: ElementRule) -> dict[str, Any]:
    return {"id": rule.id, "site": rule.site, "selector": rule.selector, "label": rule.label, "kind": rule.kind,
            "enabled": rule.enabled}


async def add_rule(db: AsyncSession, site: str, selector: str, *, label: str = "", kind: str = "this") -> ElementRule:
    """Save (or switch on again) the rule; the caller commits. :class:`SelectorRefused` for unusable input."""
    host = selectors.normal_site(site)
    if not host:
        raise SelectorRefused("That is not a web site's address.")
    safe = selectors.sanitize(selector)
    same = (await db.execute(select(ElementRule).where(ElementRule.site == host, ElementRule.selector == safe)
                             .limit(1))).scalar_one_or_none()
    if same is not None:
        same.enabled = True
        return same
    await enforce_count(db, ElementRule, "element_rules_total", what="hidden elements")
    here = select(func.count()).select_from(ElementRule).where(ElementRule.site == host)
    mine = (await db.execute(here)).scalar_one()
    if mine >= LIMITS["element_rules_per_site"]:
        raise LimitExceeded("element_rules_per_site", LIMITS["element_rules_per_site"], f"hidden elements on {host}")
    rule = ElementRule(site=host, selector=safe, label=" ".join(str(label or "").split())[:160],
                       kind="similar" if kind == "similar" else "this", enabled=True)
    db.add(rule)
    await db.flush()
    return rule


async def sites(db: AsyncSession) -> list[dict[str, Any]]:
    """``[{"site", "total", "enabled"}]``, sites in alphabetical order."""
    rows = (await db.execute(select(ElementRule.site, ElementRule.enabled, func.count())
                             .group_by(ElementRule.site, ElementRule.enabled))).all()
    out: dict[str, dict[str, Any]] = {}
    for site, enabled, count in rows:
        item = out.setdefault(site, {"site": site, "total": 0, "enabled": 0})
        item["total"] += int(count)
        item["enabled"] += int(count) if enabled else 0
    return [out[s] for s in sorted(out)]
