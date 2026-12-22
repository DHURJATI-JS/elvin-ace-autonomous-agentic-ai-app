"""Descriptive tooltips: every icon-only button is named, the shell and the chat page carry descriptive titles, and
the styled-tooltip module (static/js/core/tooltips.js) is loaded on every page with its CSS built."""

# ruff: noqa: F811 - the chromium fixture is imported
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.test_ui_paging import chromium, open_page  # noqa: F401 - the browser fixture

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "app" / "templates"
TOOLTIPS_JS = ROOT / "app" / "static" / "js" / "core" / "tooltips.js"
BOOT_JS = ROOT / "app" / "static" / "js" / "core" / "boot.js"
CSS_SRC = ROOT / "app" / "static" / "src" / "tailwind.css"
CSS_BUILT = ROOT / "app" / "static" / "css" / "tailwind.css"

# <button ...>...</button>: attribute values may hold ">" inside quotes.
BUTTON_RE = re.compile(r"<button\b((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>(.*?)</button>", re.S | re.I)
LINK_RE = re.compile(r"<a\b((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>(.*?)</a>", re.S | re.I)
ICON_CALL_RE = re.compile(r"\{\{-?\s*icon\((?:[^()]|\([^()]*\))*\)\s*-?\}\}")
JINJA_STMT_RE = re.compile(r"\{%.*?%\}|\{#.*?#\}", re.S)
TAG_RE = re.compile(r"<[^>]+>")
NAMED_RE = re.compile(r"(?<![\w-])(title|aria-label|aria-labelledby)\s*=", re.I)
#: "template:line" of buttons that may stay unnamed (none today: name them instead of adding entries).
ALLOW: set[str] = set()


def _icon_only_unnamed(path: Path) -> list[str]:
    return _scan(path.read_text(encoding="utf-8"), path.relative_to(TEMPLATES).as_posix())


def _scan(text: str, name: str, pattern: re.Pattern[str] = BUTTON_RE) -> list[str]:
    out = []
    for match in pattern.finditer(text):
        attrs, inner = match.group(1), match.group(2)
        if NAMED_RE.search(attrs):
            continue
        # Visible text left once icons, Jinja statements and tags are gone ({{ expressions }} count as text).
        rest = TAG_RE.sub(" ", JINJA_STMT_RE.sub(" ", ICON_CALL_RE.sub(" ", inner)))
        if rest.strip():
            continue
        where = f"{name}:{text.count(chr(10), 0, match.start()) + 1}"
        if where not in ALLOW:
            out.append(f"{where}: {' '.join(match.group(0).split())[:140]}")
    return out


def _button(html: str, marker: str) -> str:
    """The opening tag of the button that contains ``marker`` in its attributes."""
    for match in BUTTON_RE.finditer(html):
        if marker in match.group(1):
            return match.group(1)
    raise AssertionError(f"no <button> with {marker}")


def _title(attrs: str) -> str:
    found = re.search(r'(?<![\w-])title="([^"]*)"', attrs)
    return found.group(1) if found else ""


def test_the_scanner_finds_an_unnamed_icon_button():
    sample = ('<button class="btn-icon">{{ icon("x", "size-4") }}</button>\n'
              '<button class="btn-icon" aria-label="Close">{{ icon("x", "size-4") }}</button>\n'
              '<button class="btn">{{ icon("plus", "size-4") }} New chat</button>\n'
              '<button class="btn-icon" title="Search">{{ icon("search") }}</button>\n'
              '<button>{{ label }}</button>\n'
              '<button class="btn-icon" data-x="a>b">{% if x %}{{ icon("y") }}{% endif %}<span></span></button>\n')
    found = _scan(sample, "probe.html")
    assert [line.split(": ", 1)[0] for line in found] == ["probe.html:1", "probe.html:6"]


def test_no_template_has_an_icon_only_button_without_a_title_or_aria_label():
    offenders = [line for path in sorted(TEMPLATES.rglob("*.html")) for line in _icon_only_unnamed(path)]
    assert not offenders, "Icon-only buttons need a title (and aria-label):\n" + "\n".join(offenders)


def test_no_template_has_an_icon_only_link_without_a_title_or_aria_label():
    offenders = [line for path in sorted(TEMPLATES.rglob("*.html"))
                 for line in _scan(path.read_text(encoding="utf-8"), path.relative_to(TEMPLATES).as_posix(), LINK_RE)]
    assert not offenders, "Icon-only links need a title (and aria-label):\n" + "\n".join(offenders)


#: Any control of a template: an opening tag whose attribute values may hold ">" or Jinja expressions.
CONTROL_RE = re.compile(r"<(button|a|input|select|textarea|summary|th)\b((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>",
                        re.S | re.I)
#: Controls that need no title, as (template, text in the tag) - a title would only repeat what is already there.
NO_TITLE = {
    ("macros/forms.html", 'name="{{ name }}"'): "the macro's label says what the field is; callers add the rest",
    ("public/stress.html", 'scope="row"'): "a row's name and date, not a heading that needs explaining",
    ("auth/login.html", 'name="username"'): "the title is on its label (the sign-in form itself stays as it is)",
    ("auth/login.html", 'name="password"'): "the title is on its label",
    ("auth/login.html", 'class="btn btn-primary w-full" type="submit"'): "the one button of the sign-in form",
}


def test_every_control_of_every_template_says_what_it_does():
    """Buttons, links, fields and table headings carry a title (or at least an aria-label)."""
    missing = []
    for path in sorted(TEMPLATES.rglob("*.html")):
        name = path.relative_to(TEMPLATES).as_posix()
        text = path.read_text(encoding="utf-8")
        text = re.sub(r"\{#.*?#\}", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
        for match in CONTROL_RE.finditer(text):
            attrs = match.group(2)
            if NAMED_RE.search(attrs) or 'type="hidden"' in attrs:
                continue
            if any(name == file and part in attrs for file, part in NO_TITLE):
                continue
            line = text.count(chr(10), 0, match.start()) + 1
            missing.append(f"{name}:{line}: {' '.join(match.group(0).split())[:120]}")
    assert not missing, "\n".join(missing)


def test_titles_describe_instead_of_repeating_the_button():
    """title="Delete" on a button that says "Delete" helps nobody."""
    repeated = []
    for path in sorted(TEMPLATES.rglob("*.html")):
        for match in BUTTON_RE.finditer(path.read_text(encoding="utf-8")):
            title = _title(match.group(1))
            shown = " ".join(TAG_RE.sub(" ", JINJA_STMT_RE.sub(" ", ICON_CALL_RE.sub(" ", match.group(2)))).split())
            if title and shown and "{{" not in title and title.strip(" .…").lower() == shown.strip(" .…").lower():
                repeated.append(f"{path.name}: {title}")
    assert not repeated, repeated


#: Buttons and fields made in JavaScript: el("button", { ... }).
EL_RE = re.compile(r'el\("(button|input|select|textarea)",\s*\{')
#: ... where a title would only repeat the row or chip itself (its whole text is the name of the item it opens).
NO_TITLE_JS = re.compile(r"role: \"(?:option|menuitem|treeitem|listitem|radio)\"|w-full text-left|"
                         r"type: \"(?:checkbox|radio|file)\"|class: cls\b|class: `")


def test_controls_made_in_javascript_have_titles():
    missing = []
    for path in sorted((ROOT / "app" / "static" / "js").rglob("*.js")):
        text = path.read_text(encoding="utf-8")
        for match in EL_RE.finditer(text):
            depth, end = 1, match.end()
            while depth and end < len(text):
                depth += {"{": 1, "}": -1}.get(text[end], 0)
                end += 1
            attrs = text[match.end():end]
            if not re.search(r"(?<![\w-])title\b|aria-label|aria-hidden", attrs) and not NO_TITLE_JS.search(attrs):
                line = text.count(chr(10), 0, match.start()) + 1
                missing.append(f"{path.name}:{line}: {' '.join(attrs.split())[:110]}")
    assert not missing, "\n".join(missing)


@pytest.mark.parametrize("marker", ['data-action="close-sidebar"', 'data-action="open-sidebar"', 'id="queue-pill"',
                                    'id="notif-button"', 'data-action="terminal-clear"', 'aria-label="Close terminal"',
                                    'data-action="notif-read-all"', 'aria-label="Sign out"'])
def test_top_bar_and_sidebar_controls_have_descriptive_titles(marker):
    title = _title(_button((TEMPLATES / "base.html").read_text(encoding="utf-8"), marker))
    assert len(title) >= 12, f"{marker}: title {title!r} is missing or not descriptive"


@pytest.mark.parametrize("marker", ['id="new-chat"', 'id="chat-drawer-close"', 'id="chat-archived"',
                                    'id="chat-drawer-btn"', 'id="phone-new-chat"', 'id="attach-btn"',
                                    'id="folder-btn"', 'id="camera-btn"', 'id="shot-btn"', 'id="voice-btn"',
                                    'id="stop-btn"', 'id="send-btn"'])
def test_chat_page_controls_have_descriptive_titles(marker):
    attrs = _button((TEMPLATES / "chat" / "index.html").read_text(encoding="utf-8"), marker)
    assert len(_title(attrs)) >= 12, f"{marker}: title missing or not descriptive"


def test_send_button_title_survives_the_queue_guard():
    """shell.js applyQueue() rewrites the title of [data-ai-send] buttons from data-title: they must match."""
    attrs = _button((TEMPLATES / "chat" / "index.html").read_text(encoding="utf-8"), 'id="send-btn"')
    data_title = re.search(r'data-title="([^"]*)"', attrs)
    assert data_title and data_title.group(1) == _title(attrs)


def test_tooltips_module_is_imported_by_boot_js_on_every_page():
    assert TOOLTIPS_JS.is_file()
    assert re.search(r'^import "\./tooltips\.js";', BOOT_JS.read_text(encoding="utf-8"), re.M)
    assert "js/core/boot.js" in (TEMPLATES / "base.html").read_text(encoding="utf-8")


def test_tooltips_module_behaviour_markers():
    js = TOOLTIPS_JS.read_text(encoding="utf-8")
    for marker in ("data-tip-title", "aria-describedby", '"tooltip"', "DELAY_MS = 350", '"Escape"', '"touch"',
                   ":focus-visible", "data-no-tip", "MutationObserver", "isConnected"):
        assert marker in js, marker
    # Titles carry user content (file names, chat titles): text only, never markup; no browser dialogs.
    for banned in ("innerHTML", "insertAdjacentHTML", "alert(", "confirm(", "prompt("):
        assert banned not in js, banned
    assert "setAttribute(\"style\"" not in js  # CSP: styles only through the CSSOM


def test_tooltip_css_is_in_the_source_and_built():
    src = CSS_SRC.read_text(encoding="utf-8")
    assert "/* ===== tooltips (Part 3) =====" in src
    built = CSS_BUILT.read_text(encoding="utf-8")
    assert re.search(r"\.tip\{[^}]*z-index:1000", built), "rebuild: ./tools/tailwindcss.exe -i app/static/src/" \
                                                          "tailwind.css -o app/static/css/tailwind.css --minify"
    assert ".tip.is-shown" in built and "--tip-arrow-x" in built and ".dark .tip" in built


def test_rendered_chat_page_carries_the_titles_and_boot_js(auth_client):
    page = auth_client.get("/chat", headers={"accept": "text/html"})
    assert page.status_code == 200
    html = page.text
    assert 'title="Notifications - ' in html and 'title="Close the terminal' in html
    assert 'title="Attach files or pictures' in html and "js/core/boot.js" in html


def test_badges_and_cut_text_explain_themselves(chromium, auth_client):
    """Hovering a badge without a title says what its word means; cut one-line text shows all of it; a title stays."""
    page, errors = open_page(chromium, auth_client, "/todos")
    page.evaluate("""() => { const box = document.createElement('div'); document.querySelector('#main').prepend(box);
      box.innerHTML = '<span id="p1" class="badge badge-bad">phishing</span>'
        + '<span id="p2" class="badge badge-warn">12 left</span>'
        + '<span id="p3" class="badge">nothing known</span><span id="p4" class="badge" title="My own words">spam</span>'
        + '<div id="p5" class="truncate" style="width:80px">A name that is much too long for this box</div>'
        + '<div id="p6" class="truncate">short</div>'; }""")
    seen = {}
    for name in ("p1", "p2", "p3", "p4", "p5", "p6"):
        page.mouse.move(1, 1)
        page.hover(f"#{name}")
        page.wait_for_timeout(550)
        tip = page.locator("#elvin-tip")
        seen[name] = tip.inner_text() if tip.count() and tip.is_visible() else ""
    assert "passwords" in seen["p1"] and seen["p2"] == "Amber: needs your attention"
    assert seen["p3"] == "" and seen["p4"] == "My own words"
    assert seen["p5"] == "A name that is much too long for this box" and seen["p6"] == "" and not errors
