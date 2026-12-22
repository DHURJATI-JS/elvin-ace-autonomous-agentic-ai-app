"""The navigation map: which parts of ANY web page are its menu, search, sign-in, settings, cookie notice...

Nothing here knows a particular site. :func:`build` reads a scan (scanner.py) and recognises the features every site has
from several independent signals - ARIA roles and states, HTML landmarks, input types, link relations, the look (three
bars, a round picture), the position on the page, class names as a weak clue and words in many languages
(nav_words.json) - and gives each a confidence and how it was found. It only reads: nothing on the page is clicked
or changed.

``{"features": {kind: feature}, "overlays": [...], "menu_open": bool}``. A feature is ``{kind, id, text, where,
confidence, how, visible}`` (``id`` = element number of the scan); groups (main menu, tabs, breadcrumbs, footer, pages)
carry ``items`` instead. :func:`place` names an element's spot with words of a fixed vocabulary only ("link in the main
menu", "search box at the top"): that is all a remembered path (site_hints.py) may hold. Page text is DATA.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import regex

from app.services.browser.fusion import norm_text

__all__ = ["FEATURES", "WHAT", "WHERE", "build", "has_word", "in_words", "lines", "place"]

#: Words per feature in many languages (data: add a word there to teach another language).
WORDS_FILE = Path(__file__).with_name("nav_words.json")
_NO_SPACES = regex.compile(r"[\p{Han}\p{Hiragana}\p{Katakana}\p{Hangul}\p{Thai}]")
_PATHS = {
    "sign_in": r"log-?in|sign-?in|auth|session",
    "account": r"account|profile|konto|compte|cuenta|/me(?:/|$)|/user",
    "settings": r"settings?|preferences|einstellungen|ajustes|parametres|impostazioni",
    "cart": r"cart|basket|warenkorb|panier|carrito|carrello|koszyk",
}
_HINT_KINDS = {
    "sign_in": {"login", "signin", "sign-in"},
    "account": {"account", "profile", "user", "avatar"},
    "settings": {"setting", "gear"},
    "cart": {"cart", "basket"},
    "language": {"lang", "locale"},
}
_CLICKABLE = {
    "link",
    "button",
    "submit",
    "menuitem",
    "summary",
    "pointer",
    "onclick",
    "focusable",
    "tab",
    "menuitemradio",
    "option",
}
MENU_MAX = 40

#: The only words a remembered path is made of.
WHAT = frozenset(
    {
        "menu button",
        "link",
        "button",
        "search box",
        "search button",
        "tab",
        "menu item",
        "web search",
        "field",
        "setting",
        "cookie notice",
        "pop-up",
        "page",
        "result link",
        "scrolling",
    }
)
WHERE = frozenset(
    {
        "",
        "at the top",
        "at the top left",
        "at the top right",
        "in the main menu",
        "in the opened menu",
        "in the footer",
        "in the side bar",
        "in the page",
        "in the search results",
        "in the breadcrumbs",
        "in the tabs",
        "below the results",
        "for the site",
    }
)


# ------------------------------------------------------------------------------------------------ words
@lru_cache(maxsize=1)
def _lexicon() -> dict[str, tuple[frozenset[str], tuple[str, ...]]]:
    """kind -> (phrases compared as whole words, parts found anywhere: scripts without spaces)."""
    out = {}
    for kind, words in json.loads(WORDS_FILE.read_text(encoding="utf-8")).items():
        if not isinstance(words, list):
            continue
        symbols = {w for w in words if not norm_text(w)}
        plain = {norm_text(w) for w in words} - {""}
        out[kind] = (
            frozenset(w for w in plain if not _NO_SPACES.search(w)) | symbols,
            tuple(w for w in plain if _NO_SPACES.search(w)),
        )
    return out


def _is_code(*texts: Any) -> bool:
    codes = _lexicon()["language_codes"][0]
    return any(str(t or "") in codes for t in texts)


def _language_name(*texts: Any) -> bool:
    names = set().union(*_lexicon()["language_names"])
    return any(norm_text(str(t or "")) in names for t in texts)


def has_word(kind: str, *texts: Any, whole: bool = False) -> str:
    """The word of ``kind`` found in one of the texts ("" when none). ``whole``: the text is nothing but that word."""
    phrases, parts = _lexicon()[kind]
    for text in texts:
        raw = str(text or "").strip()
        if not raw:
            continue
        if raw in phrases:
            return raw
        norm = norm_text(raw)
        if norm in phrases:
            return norm
        if not whole and norm:
            padded = f" {norm} "
            found = next((p for p in phrases if len(p) > 1 and f" {p} " in padded), "")
            if found:
                return found
        hit = next((p for p in parts if p in norm and (not whole or len(norm) <= len(p) + 2)), "")
        if hit:
            return hit
    return ""


def _short(e: dict[str, Any], limit: int = 60) -> str:
    return " ".join(str(e.get("text") or e.get("label") or e.get("placeholder") or "").split())[:limit]


def _nav(e: dict[str, Any]) -> dict[str, Any]:
    return e.get("nav") or {}


def _hinted(e: dict[str, Any], names: Iterable[str], depth: int = 1) -> bool:
    wanted = set(names)
    return any(h[0] in wanted and h[1] <= depth for h in _nav(e).get("hints") or [])


class _Score:
    """Independent clues added up (1 - product of the doubts), with the clues in words."""

    def __init__(self) -> None:
        self.doubt, self.how = 1.0, []

    def add(self, condition: Any, weight: float, why: str) -> _Score:
        if condition:
            self.doubt *= 1 - weight
            self.how.append(why)
        return self

    @property
    def value(self) -> float:
        return round(min(0.99, 1 - self.doubt), 2)


# ------------------------------------------------------------------------------------------------ position
def _view(merged: dict[str, Any]) -> tuple[int, int, int]:
    view, doc = merged.get("viewport") or {}, merged.get("doc") or {}
    return int(view.get("w") or 1280), int(view.get("h") or 800), int(doc.get("h") or 0)


def _at_top(e: dict[str, Any], height: int) -> bool:
    y = _nav(e).get("y")
    return y is not None and 0 <= int(y) < max(140, height * 0.22)


def _region(e: dict[str, Any], merged: dict[str, Any]) -> str:
    """header | nav | footer | aside | tabs | breadcrumbs | pager | main | "" - landmarks first, class names and
    position when a page has none."""
    nav = _nav(e)
    marks = nav.get("marks") or []
    label = nav.get("label")
    if _hinted(e, {"breadcrumb", "bread crumb"}, 3) or regex.search(r"bread\s?crumb", str(label or ""), regex.I):
        return "breadcrumbs"
    if "tabs" in marks:
        return "tabs"
    if "footer" in marks or (not marks and _hinted(e, {"footer"}, 3)):
        return "footer"
    if _hinted(e, {"paginat", "pager"}, 3):
        return "pager"
    for mark in marks:
        if mark in ("nav", "header", "aside", "menu", "search"):
            return "nav" if mark == "menu" else mark
        if mark == "main":
            return "main"
    if _hinted(e, {"nav", "menu", "drawer", "offcanvas"}, 3):
        return "nav"
    if _hinted(e, {"header"}, 3):
        return "header"
    if _hinted(e, {"sidebar"}, 3):
        return "aside"
    _, height, doc = _view(merged)
    if doc > height * 1.5 and int(nav.get("y") or 0) > doc * 0.9:
        return "footer"
    return ""


def place(e: dict[str, Any], merged: dict[str, Any], *, what: str | None = None, menu_open: bool = False) -> str:
    """Where an element is, in words of the fixed vocabulary: "link in the main menu", "search box at the top"."""
    kind = e.get("kind") or ""
    nav = _nav(e)
    region = _region(e, merged)
    width, height, _ = _view(merged)
    if what is None:
        what = (
            "tab"
            if region == "tabs" or kind == "tab"
            else "link"
            if kind == "link"
            else "field"
            if kind in ("field", "select")
            else "setting"
            if kind in ("checkbox", "radio", "switch")
            else "menu item"
            if kind.startswith("menuitem")
            else "button"
        )
    if region == "tabs":
        where = "in the tabs"
    elif region == "footer":
        where = "in the footer"
    elif region == "breadcrumbs":
        where = "in the breadcrumbs"
    elif region == "pager":
        where = "below the results"
    elif what in ("link", "menu item") and (region == "nav" or nav.get("over", -1) >= 0):
        where = "in the opened menu" if menu_open else "in the main menu"
    elif _at_top(e, height):
        x = (e.get("box") or [0, 0, 0, 0])[0] + (e.get("box") or [0, 0, 0, 0])[2] / 2
        where = (
            "at the top"
            if what in ("search box", "link") or width * 0.3 < x < width * 0.7
            else "at the top left"
            if x <= width * 0.3
            else "at the top right"
        )
    elif region == "aside":
        where = "in the side bar"
    else:
        where = "in the page"
    return in_words(what, where)


def in_words(what: str, where: str = "") -> str:
    """One step of a path; anything outside the vocabulary becomes a neutral word."""
    return " ".join(x for x in (what if what in WHAT else "page", where if where in WHERE else "") if x)


# ------------------------------------------------------------------------------------------------ the features
def _one(kind: str, e: dict[str, Any], score: _Score, merged: dict[str, Any], what: str) -> dict[str, Any]:
    return {
        "kind": kind,
        "id": e["id"],
        "text": _short(e),
        "where": place(e, merged, what=what),
        "confidence": score.value,
        "how": score.how[:6],
        "visible": _usable(e),
        "href": e.get("href") if e.get("kind") == "link" else None,
    }


def _usable(e: dict[str, Any]) -> bool:
    return bool(e.get("visible") and e.get("dom") is not None and not e.get("disabled"))


def _search_box(e: dict[str, Any], top: bool) -> _Score:
    nav = _nav(e)
    word = has_word("search", e.get("placeholder"), e.get("label"), e.get("text"))
    return (
        _Score()
        .add(nav.get("searchbox"), 0.75, "search field type")
        .add("search" in (nav.get("marks") or []), 0.6, "inside a search area")
        .add(word, 0.65, f"labelled “{word}”")
        .add(
            str(e.get("name") or "").lower() in ("q", "query", "s", "search", "keyword", "keywords", "term", "wd"),
            0.4,
            "search field name",
        )
        .add(_hinted(e, {"search"}, 2), 0.35, "search in its class name")
        .add(top, 0.12, "at the top")
    )


def _menu_button(e: dict[str, Any], top: bool) -> _Score:
    nav, text = _nav(e), e.get("text") or ""
    word = has_word("menu", text, e.get("label"), whole=bool(text and len(str(text)) > 24))
    return (
        _Score()
        .add(nav.get("bars"), 0.6, "three-bar icon")
        .add(regex.search(r"[☰≡☷𝌆]", str(text)), 0.75, "menu symbol")
        .add(word, 0.6, f"labelled “{word}”")
        .add(nav.get("expanded") is not None, 0.3, "opens and closes something")
        .add(nav.get("popup") in ("true", "menu"), 0.2, "has a pop-up menu")
        .add(nav.get("controls") in ("nav", "menu", "dialog", "aside"), 0.4, "controls a menu")
        .add(_hinted(e, {"burger"}, 1), 0.55, "burger in its class name")
        .add(_hinted(e, {"menu", "nav", "drawer"}, 0) and nav.get("icon"), 0.3, "menu icon")
        .add(top, 0.12, "at the top")
    )


def _named(kind: str, e: dict[str, Any], top: bool) -> _Score:
    """Sign-in, account, settings, cart and language controls."""
    nav = _nav(e)
    word = has_word(kind, e.get("text"), e.get("label"))
    long = len(_short(e, 200)) > 40  # a headline that mentions the word is not the control
    path = urlsplit(str(e.get("href") or "")).path.lower()
    s = _Score().add(word and not long, 0.68, f"labelled “{word}”").add(word and long, 0.2, f"mentions “{word}”")
    s.add(kind in _PATHS and regex.search(_PATHS.get(kind, "$^"), path), 0.4, "its address says so")
    s.add(_hinted(e, _HINT_KINDS.get(kind, ()), 1), 0.35, "its class name says so")
    s.add(kind == "account" and nav.get("avatar") and (top or nav.get("popup")), 0.5, "round picture")
    if kind == "language":
        texts = [norm_text(t) for t in (e.get("text"), e.get("label"))]
        s.add(nav.get("lang"), 0.6, "link to another language").add(_language_name(*texts), 0.6, "names a language")
        s.add(sum(_language_name(o) for o in nav.get("options") or []) >= 2, 0.7, "lists languages")
        s.add(_is_code(*texts) and (top or _hinted(e, {"lang", "locale"}, 2)), 0.45, "language code")
    return s.add(s.how and top, 0.1, "at the top")


def _best(found: list[tuple[_Score, dict[str, Any]]], floor: float) -> tuple[_Score, dict[str, Any]] | None:
    good = [x for x in found if x[0].value >= floor]
    return max(good, key=lambda x: (_usable(x[1]), x[0].value, -x[1]["id"])) if good else None


def _groups(elements: list[dict[str, Any]], merged: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Links by region and by the list they stand in: {"nav:3": [...], "footer:": [...]}."""
    out: dict[str, list[dict[str, Any]]] = {}
    for e in elements:
        if e.get("kind") in ("link", "menuitem", "tab", "button", "summary") and _short(e):
            region = _region(e, merged)
            key = (
                region if region in ("footer", "breadcrumbs", "tabs", "pager") else f"{region}:{_nav(e).get('group')}"
            )
            out.setdefault(key, []).append(e)
    return out


def _items(elements: list[dict[str, Any]], limit: int = MENU_MAX) -> list[dict[str, Any]]:
    out, seen = [], set()
    for e in elements:
        key = (norm_text(_short(e)), e.get("href"))
        if key[0] and key not in seen:
            seen.add(key)
            out.append({"id": e["id"], "text": _short(e, 50), "href": e.get("href"), "visible": _usable(e)})
    return out[:limit]


def _main_menu(
    groups: dict[str, list[dict[str, Any]]], merged: dict[str, Any], menu_open: bool
) -> dict[str, Any] | None:
    _, height, _ = _view(merged)
    best: tuple[float, dict[str, Any]] | None = None
    for key, members in groups.items():
        region = key.split(":", 1)[0]
        links = [
            e
            for e in members
            if e.get("kind") in ("link", "menuitem", "summary", "button") and len(_short(e, 80)) <= 40
        ]
        if region in ("footer", "breadcrumbs", "tabs", "pager", "main", "search") or len(links) < 2:
            continue
        shown = [e for e in links if _usable(e)]
        sample = shown or links
        label = str(_nav(sample[0]).get("label") or "")
        s = (
            _Score()
            .add(region == "nav", 0.5, "navigation landmark")
            .add(region == "header", 0.3, "in the page header")
            .add(all(_at_top(e, height) for e in sample[:6]), 0.3, "at the top")
            .add(len(links) >= 3, 0.2, f"{len(links)} links in a row")
            .add(
                regex.search(r"\b(?:main|primary|haupt|principal|principale|global)\b", label, regex.I),
                0.4,
                "labelled as the main menu",
            )
            .add(menu_open and _nav(sample[0]).get("over", -1) >= 0, 0.35, "in the opened menu")
        )
        rank = s.value + (0.5 if shown else 0) - (0.25 if region == "aside" else 0)
        if s.value >= 0.45 and (best is None or rank > best[0]):
            best = (
                rank,
                {
                    "kind": "main_menu",
                    "confidence": s.value,
                    "how": s.how,
                    "visible": bool(shown),
                    "where": in_words("link", "in the opened menu" if menu_open else "in the main menu"),
                    "items": _items(links),
                },
            )
    return best[1] if best else None


def _pages(
    groups: dict[str, list[dict[str, Any]]], elements: list[dict[str, Any]], merged: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    numbers = [
        e for e in elements if e.get("kind") in ("link", "button") and str(e.get("text") or "").strip().isdigit()
    ]
    numbered = len(numbers) >= 3
    for kind in ("next", "previous", "load_more"):
        found = []
        for e in elements:
            if e.get("kind") not in _CLICKABLE or not _usable(e):
                continue
            rel = str(_nav(e).get("rel") or "").split()
            word = has_word(kind, e.get("text"), e.get("label"), whole=kind != "load_more")
            if not word and not rel:
                continue
            s = (
                _Score()
                .add(
                    kind[:4] in rel or (kind == "previous" and "prev" in rel), 0.85, "marked as the " + kind + " page"
                )
                .add(word, 0.5, f"labelled “{word}”")
                .add(_region(e, merged) == "pager", 0.4, "in the page list")
                .add(numbered and kind != "load_more", 0.3, "next to page numbers")
            )
            found.append((s, e))
        hit = _best(found, 0.5)
        if hit:
            out[kind] = _one(kind, hit[1], hit[0], merged, "page" if kind != "load_more" else "button")
    return out


def _overlays(merged: dict[str, Any]) -> list[dict[str, Any]]:
    """Cookie notices and other pop-ups that lie over the page, with the buttons that get past them."""
    out = []
    for index, box in enumerate(merged.get("overlays") or []):
        if not box.get("visible"):
            continue
        inside = [e for e in merged["elements"] if _nav(e).get("over") == index and _usable(e)]
        hints = set(box.get("hints") or [])
        cookie = has_word("cookie", box.get("text"), box.get("label"))
        s = (
            _Score()
            .add(cookie, 0.7, f"mentions “{cookie}”")
            .add(hints & {"cookie", "consent", "gdpr"}, 0.6, "cookie in its class name")
        )
        consent = s.value >= 0.6
        if not consent and not (
            box.get("modal")
            or hints & {"popup", "modal", "newsletter"}
            or (box.get("pos") == "fixed" and box.get("covers", 0) >= 0.35)
        ):
            continue  # a fixed header, a chat button, a sticky menu
        if not consent and hints & {"menu", "nav", "drawer", "offcanvas", "sidebar"}:
            continue
        if not consent and any(_nav(e).get("marks", [""])[:1] == ["nav"] for e in inside):
            continue  # a navigation drawer is a menu, not something in the way
        buttons: dict[str, int] = {}
        for e in inside:
            for role in ("reject", "close", "accept"):
                if (
                    role not in buttons
                    and e.get("kind") in _CLICKABLE
                    and has_word(role, e.get("text"), e.get("label"), whole=role != "reject")
                ):
                    buttons[role] = e["id"]
                    break
        if not consent:
            s.add(box.get("modal"), 0.7, "a dialog").add(hints, 0.4, "pop-up in its class name").add(
                box.get("covers", 0) >= 0.35, 0.4, "covers the page"
            )
        out.append(
            {
                "kind": "consent" if consent else "popup",
                "confidence": s.value,
                "how": s.how,
                "modal": bool(box.get("modal")),
                "covers": float(box.get("covers") or 0),
                "buttons": buttons,
                "where": in_words("cookie notice" if consent else "pop-up"),
            }
        )
    return out


def build(merged: dict[str, Any]) -> dict[str, Any]:
    """The navigation map of a scanned page (see the module docstring)."""
    elements = [e for e in merged.get("elements") or [] if e.get("dom") is not None]
    width, height, _ = _view(merged)
    overlays = _overlays(merged)
    covered = {i for i, o in enumerate(merged.get("overlays") or []) if o.get("visible")}
    features: dict[str, dict[str, Any]] = {}
    boxes, buttons, menus = [], [], []
    named: dict[str, list[tuple[_Score, dict[str, Any]]]] = {
        k: [] for k in ("sign_in", "account", "settings", "cart", "language")
    }
    for e in elements:
        kind, top = e.get("kind"), _at_top(e, height)
        if (
            kind == "field"
            and e.get("tag") == "input"
            and e.get("type") not in ("password", "email", "tel", "number", "date")
        ):
            boxes.append((_search_box(e, top), e))
        if kind in _CLICKABLE and kind != "option":
            if kind != "link" or _nav(e).get("bars") or _hinted(e, {"burger", "menu"}, 0):
                menus.append((_menu_button(e, top), e))
            if kind != "submit" or _nav(e).get("icon"):
                word = has_word("search", e.get("text"), e.get("label"), whole=bool(e.get("text")))
                buttons.append(
                    (
                        _Score()
                        .add(word, 0.62, f"labelled “{word}”")
                        .add(_hinted(e, {"search"}, 1), 0.4, "search in its class name")
                        .add(_nav(e).get("icon"), 0.1, "an icon")
                        .add(top, 0.12, "at the top"),
                        e,
                    )
                )
        if kind in _CLICKABLE or kind == "select":
            for name, found in named.items():
                if kind != "select" or name == "language":
                    score = _named(name, e, top)
                    if score.how:
                        found.append((score, e))
    for name, found, floor, what in (
        ("search", boxes, 0.55, "search box"),
        ("menu_button", menus, 0.6, "menu button"),
        ("search_button", buttons, 0.6, "search button"),
    ):
        hit = _best(found, floor)
        if hit and not (name == "search_button" and features.get("search", {}).get("visible")):
            features[name] = _one(name, hit[1], hit[0], merged, what)
    used = {f["id"] for f in features.values()}
    for name, found in named.items():
        hit = _best([x for x in found if x[1]["id"] not in used], 0.5)
        if hit:
            features[name] = _one(name, hit[1], hit[0], merged, "link" if hit[1].get("kind") == "link" else "button")
            used.add(hit[1]["id"])
    button = next((e for e in elements if e["id"] == features.get("menu_button", {}).get("id")), None)
    menu_open = bool(button is not None and _nav(button).get("expanded") == "true") or any(
        _nav(e).get("over", -1) in covered and _nav(e).get("marks", [""])[:1] == ["nav"] and _usable(e)
        for e in elements
    )
    groups = _groups(elements, merged)
    menu = _main_menu(groups, merged, menu_open)
    if menu:
        features["main_menu"] = menu
    for name, key, weight, why in (
        ("footer", "footer", 0.9, "page footer"),
        ("breadcrumbs", "breadcrumbs", 0.85, "breadcrumb trail"),
        ("tabs", "tabs", 0.9, "tab list"),
    ):
        if len(groups.get(key, [])) >= (1 if name == "footer" else 2):
            features[name] = {
                "kind": name,
                "confidence": weight,
                "how": [why],
                "visible": any(_usable(e) for e in groups[key]),
                "where": place(groups[key][0], merged),
                "items": _items(groups[key]),
            }
    features.update(_pages(groups, elements, merged))
    return {"features": features, "overlays": overlays, "menu_open": menu_open, "width": width}


FEATURES = {
    "main_menu": "main menu",
    "menu_button": "menu button",
    "search": "search box",
    "search_button": "search button",
    "sign_in": "sign-in",
    "account": "account menu",
    "settings": "settings",
    "cart": "cart",
    "language": "language choice",
    "tabs": "tabs",
    "breadcrumbs": "breadcrumbs",
    "next": "next page",
    "previous": "previous page",
    "load_more": "load more",
    "footer": "footer links",
}


def lines(nav: dict[str, Any], *, limit: int = 14) -> list[str]:
    """The map in short lines for the model (element numbers in square brackets; texts are page DATA)."""
    out = []
    for box in nav["overlays"]:
        choices = ", ".join(f"{k} [{i}]" for k, i in box["buttons"].items()) or "no button recognised"
        out.append(
            f"- {'cookie notice' if box['kind'] == 'consent' else 'pop-up'} over the page "
            f"({box['confidence']}): {choices}"
        )
    for kind, title in FEATURES.items():
        f = nav["features"].get(kind)
        if not f:
            continue
        if "items" in f:
            items = ", ".join(f"{i['text'][:28]} [{i['id']}]" for i in f["items"][:14])
            hidden = "" if f["visible"] else " (hidden until the menu is opened)"
            out.append(f"- {title} ({f['confidence']}){hidden}: {items}")
        else:
            out.append(
                f"- {title} [{f['id']}] {f['where']} ({f['confidence']})" + ("" if f["visible"] else " (hidden)")
            )
    return out[:limit]
