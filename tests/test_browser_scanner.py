"""Regex scan of the page source + merge with live-DOM boxes (app/services/browser/scanner.py)."""


from __future__ import annotations

from app.services.browser import scanner

FIXTURE = """<!doctype html>
<html><head><title>Fixture</title>
<script>
  function go() { window.location.href = '/dashboard'; }
  if (a > b) { location.assign("https://example.com/next"); }
  var tpl = '<a href="/not-a-real-link">fake</a>';
</script>
<script type="application/ld+json">{"@type": "Product", "url": "/ld-json-is-not-navigation"}</script>
<style>.btn { color: red } a[href] { x: 1 }</style>
</head>
<body>
<!-- <a href="/commented-out">Commented link</a> -->
<a href="/new">New <b>repository</b></a>
<a name="top"></a>
<abbr title="x">abbr</abbr><a href="https://github.com/login" class="btn">Sign in</a>
<button type="submit" id="create">Create repository</button>
<button onclick="location.href='/settings'">Settings</button>
<input type="submit" value="Commit changes">
<input type="button" value="Cancel">
<input type="text" name="repo" placeholder="Repository name">
<input type="hidden" name="csrf" value="secret">
<input type="password" name="pw">
<input type="file" name="files" multiple>
<input type="checkbox" name="readme" aria-label="Add a README file">
<div role="button" aria-label="Close dialog" onclick="closeIt()">X</div>
<span onclick="window.open('https://docs.example.com/help')">Help</span>
<li role="menuitem">Delete repository</li>
<div data-x='a>b' role="tab">Tab A</div>
<form action="/search" method="get"><input type="search" name="q"></form>
<details><summary>More options</summary></details>
<a href="#">Hash only</a>
<a href="javascript:void(0)" onclick="doThing()">JS link</a>
</body></html>"""


def _items(kind: str | None = None):
    res = scanner.scan_source(FIXTURE, "https://github.com/")
    return [i for i in res["items"] if kind is None or i.kind == kind], res


def test_finds_every_kind_of_clickable():
    items, res = _items()
    kinds = res["stats"]["kinds"]
    texts = {i.text for i in items}
    assert "New repository" in texts and "Sign in" in texts
    assert "Create repository" in texts and "Commit changes" in texts
    assert "Settings" in texts and "Help" in texts
    assert "Delete repository" in texts and "Tab A" in texts and "More options" in texts
    assert kinds["link"] >= 4 and kinds["submit"] >= 2 and kinds["summary"] == 1 and kinds["form"] == 1
    assert kinds["menuitem"] == 1 and kinds["tab"] == 1 and kinds["onclick"] == 1


def test_links_are_absolute_and_named_anchors_skipped():
    links, _ = _items("link")
    hrefs = {i.href for i in links}
    assert "https://github.com/new" in hrefs
    assert "https://github.com/login" in hrefs
    assert "#" in hrefs  # in-page anchors stay as written
    assert all(i.attrs.get("name") != "top" for i in links)  # <a name> is not clickable
    js = next(i for i in links if i.text == "JS link")
    assert js.href is None  # javascript: URLs are never treated as navigation


def test_comments_scripts_and_hidden_inputs_are_ignored():
    items, _ = _items()
    texts = {i.text for i in items}
    hrefs = {i.href for i in items}
    assert "Commented link" not in texts
    assert "https://github.com/not-a-real-link" not in hrefs  # markup inside a script string
    assert not any(i.attrs.get("name") == "csrf" for i in items)


def test_onclick_and_location_href_targets():
    items, res = _items()
    settings = next(i for i in items if i.text == "Settings")
    assert settings.action_url == "https://github.com/settings"
    help_item = next(i for i in items if i.text == "Help")
    assert help_item.kind == "onclick" and help_item.action_url == "https://docs.example.com/help"
    urls = {n["url"] for n in res["nav_targets"]}
    assert {"https://github.com/dashboard", "https://example.com/next", "https://github.com/settings",
            "https://docs.example.com/help"} <= urls
    assert "https://github.com/ld-json-is-not-navigation" not in urls
    via = {n["url"]: n["via"] for n in res["nav_targets"]}
    assert via["https://github.com/dashboard"] == "script"


def test_role_button_and_fields():
    items, _ = _items()
    close = next(i for i in items if i.attrs.get("aria-label") == "Close dialog")
    assert close.kind == "button" and close.tag == "div"
    fields = [i for i in items if i.kind == "field"]
    assert any(i.text == "Repository name" for i in fields)
    assert any(i.kind == "file" for i in items)
    assert any(i.kind == "checkbox" and i.text == "Add a README file" for i in items)
    attr_value_with_gt = next(i for i in items if i.text == "Tab A")
    assert attr_value_with_gt.attrs.get("data-x") == "a>b"  # quoted '>' does not end the tag


def test_line_numbers_point_into_the_source():
    items, _ = _items()
    create = next(i for i in items if i.text == "Create repository")
    line = FIXTURE.splitlines()[create.line - 1]
    assert "Create repository" in line


def test_hostile_source_is_capped_and_fast():
    evil = "<a " + "x" * 50000 + ">" + "<div onclick='" + "'" * 10 + "\"" * 10
    res = scanner.scan_source(evil * 3, "https://example.com/")
    assert res["stats"]["ms"] < 5000


def _dom(*elements):
    return {"elements": list(elements), "viewport": {"w": 1280, "h": 800}, "scroll": {"x": 0, "y": 0},
            "url": "https://github.com/"}


def _el(dom, tag, kind, text, box, **extra):
    base = {"dom": dom, "tag": tag, "type": "", "role": "", "kind": kind, "text": text, "label": "", "placeholder": "",
            "name": "", "id_attr": "", "href": None, "onclick": "", "form_action": None, "form_method": None,
            "disabled": False, "checked": None, "box": box, "visible": True, "in_viewport": True, "covered": False,
            "font": 14}
    base.update(extra)
    return base


def test_merge_matches_source_items_to_dom_and_numbers_visible_first():
    source = scanner.scan_source(FIXTURE, "https://github.com/")
    dom = _dom(
        _el(0, "a", "link", "Sign in", [900, 10, 60, 20], href="https://github.com/login"),
        _el(1, "button", "submit", "Create repository", [500, 600, 160, 32], id_attr="create"),
        _el(2, "a", "link", "New repository", [20, 100, 140, 24], href="https://github.com/new"),
        _el(3, "button", "button", "Settings", [20, 2000, 80, 24], in_viewport=False),
        _el(4, "div", "pointer", "Card", [0, 0, 0, 0], visible=False, in_viewport=False),
    )
    merged = scanner.merge(source, dom)
    els = merged["elements"]
    assert [e["id"] for e in els] == list(range(1, len(els) + 1))
    first_three = [e["text"] for e in els[:3]]
    assert first_three == ["Sign in", "New repository", "Create repository"]  # reading order: top to bottom
    create = next(e for e in els if e["text"] == "Create repository")
    assert create["sources"] == ["dom", "source"] and create["line"]
    settings = next(e for e in els if e["text"] == "Settings" and e["dom"] is not None)
    assert settings["action_url"] == "https://github.com/settings"  # onclick target carried over
    source_only = [e for e in els if e["dom"] is None]
    assert source_only and all(e["sources"] == ["source"] and not e["visible"] for e in source_only)
    assert els.index(settings) < els.index(source_only[0])  # off-screen DOM before source-only
    assert merged["counts"]["both"] >= 3 and merged["counts"]["source_only"] == len(source_only)
    assert merged["forms"] and merged["forms"][0]["kind"] == "form"


def test_compact_is_small_and_marks_offscreen():
    e = _el(5, "a", "link", "x" * 300, [1, 2, 3, 4], href="https://example.com/" + "p" * 300, in_viewport=False)
    e.update({"id": 9, "sources": ["dom", "source"], "action_url": None})
    out = scanner.compact(e)
    assert out["id"] == 9 and len(out["text"]) == 80 and len(out["href"]) <= 140
    assert out["onscreen"] is False and out["src"] == "dom+source"


def test_dom_collector_script_is_valid_javascript_shape():
    js = scanner.DOM_COLLECT_JS.strip()
    assert js.startswith("(args) =>") and "getBoundingClientRect" in js and "data-elvin-dom" in js
    assert "elementFromPoint" in js and "cursor" in js
