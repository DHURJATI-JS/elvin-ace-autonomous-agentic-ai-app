"""Right-click menus (app/static/js/menus.js and the pages that use it): one shared menu system with icons,
shortcuts, disabled-with-reason items, sub-menus, keyboard use and the touch long press; the Files page builds its
"New ▸" from the server's folder rules; every page keeps the app's rules (UI dialogs only, no innerHTML / inline
handlers under the strict CSP). The real-browser checks are in tests/test_context_menus_browser.py."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.services import file_ops

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "app" / "static" / "js"
MENUS = (JS / "menus.js").read_text(encoding="utf-8")
FILES = (JS / "pages" / "files.js").read_text(encoding="utf-8")
#: Pages that build their own right-click menus with menus.js (each one: open / edit / delete-like actions).
PAGES = ["files", "office-hub", "media", "notes", "todos", "reminders", "contacts", "projects", "code", "skills",
         "knowledge", "memory", "insights"]


def page_js(name: str) -> str:
    return (JS / "pages" / f"{name}.js").read_text(encoding="utf-8")


def icon_names() -> set[str]:
    block = MENUS.split("export const MENU_ICONS = {", 1)[1].split("};", 1)[0]
    return set(re.findall(r"^\s*([A-Za-z]+):", block, re.M))


# ------------------------------------------------------------------------------------------------ menus.js
def test_menus_module_api():
    for name in ("openMenu", "closeMenu", "contextMenu", "addMenu", "menuButton", "askElvin", "copyText", "rowItems",
                 "isTextField", "menuOpen", "MENU_ICONS"):
        assert re.search(rf"export (async )?(function|const) {name}\b", MENUS), name


def test_menus_support_icons_hints_reasons_submenus_and_touch():
    assert "aria-haspopup" in MENUS and "aria-expanded" in MENUS and "context-submenu" in MENUS  # sub-menus
    assert 'e.key === "ArrowRight"' in MENUS and 'e.key === "ArrowLeft"' in MENUS  # → opens, ← leaves a sub-menu
    assert 'e.key === "Escape"' in MENUS and "Shift" in MENUS and '"ContextMenu"' in MENUS
    assert "reason" in MENUS and "aria-disabled" in MENUS  # disabled items say why
    assert 'el("kbd"' in MENUS and "aria-keyshortcuts" in MENUS  # shortcuts shown
    assert 'role: "separator"' in MENUS
    assert "LONG_PRESS_MS" in MENUS and '"pointerdown"' in MENUS and "elvinTouch" in MENUS  # long press = right-click
    assert "clickGuard" in MENUS  # the tap that ends a long press does not click what is under the finger


@pytest.mark.parametrize("name", ["menus", *[f"pages/{p}" for p in PAGES]])
def test_no_browser_dialogs_or_inline_html(name):
    source = (JS / f"{name}.js").read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)
    for bad in (r"(?<![\w.])alert\(", r"(?<![\w.])confirm\(", r"(?<![\w.])prompt\(",
                r"window\.(alert|confirm|prompt)\(", r"\.innerHTML\s*=", r"insertAdjacentHTML",
                r"setAttribute\(\s*[\"']style[\"']", r"\bonclick\s*="):
        assert not re.search(bad, code), f"{name}.js: {bad}"


@pytest.mark.parametrize("name", PAGES)
def test_pages_use_the_shared_menu_system(name):
    source = page_js(name)
    assert re.search(r'from "\.\./menus\.js"', source), f"{name}.js does not use menus.js"
    assert "contextMenu(" in source or "menuButton(" in source
    office = re.search(r'import \{([^}]*)\} from "\.\./office/menus\.js"', source)  # the editors' own toolbar helpers
    assert not office or "contextMenu" not in office.group(1), f"{name}.js still uses the office editors' menu"


@pytest.mark.parametrize("name", PAGES)
def test_menu_icons_exist(name):
    known = icon_names()
    used = set(re.findall(r'\bicon: "([A-Za-z]+)"', page_js(name)))
    assert used, f"{name}.js: no menu icons found"
    assert used <= known, f"{name}.js uses unknown menu icons: {sorted(used - known)}"


def test_every_destructive_menu_item_asks_first():
    """Deleting asks in a dialog; permanent deletion goes through the password + CONFIRM approval."""
    files = FILES
    assert "confirmDialog(title," in files and "Move to recycle bin" in files
    assert "showApproval(res.approval)" in files  # purge + empty recycle bin: password + CONFIRM
    for name in ("notes", "todos", "reminders", "contacts", "knowledge", "memory", "media", "office-hub"):
        assert "confirmDialog(" in page_js(name), name


# ------------------------------------------------------------------------------------------------ Files page
def test_files_new_menu_covers_every_server_kind():
    """The "New ▸" sub-menu has an entry for every kind the server's folder rules can allow."""
    handled = set(re.findall(r'kinds\.has\("([a-z]+)"\)', FILES))
    assert handled == set(file_ops.NEW_KINDS)


def test_files_menus_cover_the_requested_actions():
    for label in ("New document", "New spreadsheet", "New presentation", "New text file", "New code file",
                  "Generate image…", "Generate music…", "Upload pictures…", "New folder…", "Upload files…",
                  "Upload folder…", "Paste", "Refresh", "Sort by", "Select all", "Open in editor", "Preview",
                  "Download", "Rename…", "Move to…", "Duplicate", "Copy link", "Versions / history",
                  "Ask Elvin about this file…", "Restore", "Delete permanently…", "Delete folder…",
                  "Empty recycle bin…", "Delete record…"):
        assert f'"{label}' in FILES, label
    # the rules come from the server (tree + sub-folder listings), not from a copy in the page
    assert "rulesCache.set" in FILES and "/api/files/folder-rules" in FILES
    # media generation is offered disabled with the runtime's reason when FLUX / ACE-Step is off
    assert "/api/media/features" in FILES and "disabled: true, reason: why" in FILES


def test_tailwind_has_the_menu_classes():
    css = (ROOT / "app" / "static" / "css" / "tailwind.css").read_text(encoding="utf-8")
    for cls in (r"min-w-\[14rem\]", r"aria-expanded\:bg-surface-2", r"overscroll-contain", r"ring-brand-500",
                r"text-\[14px\]"):
        assert cls.replace("\\", "") in css.replace("\\", ""), cls


def test_files_page_renders_with_the_menu_anchors(auth_client):
    page = auth_client.get("/files", headers={"accept": "text/html"})
    assert page.status_code == 200
    for anchor in ('id="files-main"', 'id="list-scroller"', 'id="file-list"', 'id="tree"', 'id="view-head"',
                   'id="file-input"', 'id="folder-input"', 'js/pages/files.js'):
        assert anchor in page.text, anchor
