"""md.js: the Docs page's heading ids are an opt-in option - every existing caller (chat, browser, devices...) gets
byte-for-byte the HTML it always got - the ids are XSS-safe, and md.js and app/services/docs_index.py compute the same
anchors for every indexed document (search hits deep-link to /help/<doc>#<anchor>).

The renderer runs in the Node.js runtime bundled with Playwright (skipped when there is none).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.services import docs_index

ROOT = Path(__file__).resolve().parents[1]
MD_JS = ROOT / "app" / "static" / "js" / "core" / "md.js"
REFLOW_JS = ROOT / "app" / "static" / "js" / "pages" / "help-reflow.js"
NODE = ROOT / ".venv" / "Lib" / "site-packages" / "playwright" / "driver" / "node.exe"

#: Rendered by the ORIGINAL md.js (before the headingIds option existed): renderMarkdown(src) must not change.
GOLDEN: list[tuple[str | None, str]] = [
    ('# Title\n\nSome *em* and **strong** text.',
     '<h1>Title</h1><p>Some <em>em</em> and <strong>strong</strong> text.</p>'),
    ('## Section with `code` and [link](https://example.com)\ntext',
     ('<h2>Section with <code>code</code> and <a href="https://example.com" target="_blank" rel="'
      'noopener noreferrer nofollow">link</a></h2><p>text</p>')),
    ('### Tools & skills (agentic layer)\n#### 4. Jobs (Redis Streams queue, 4 workers, failsafe)',
     '<h3>Tools &amp; skills (agentic layer)</h3><h4>4. Jobs (Redis Streams queue, 4 workers, failsafe)</h4>'),
    ('##### not a heading\n###### also not',
     '<p>##### not a heading<br>###### also not</p>'),
    ('#NoSpace is not a heading',
     '<p>#NoSpace is not a heading</p>'),
    ("```python\n# not a heading inside code\nprint('<b>')\n```\n## After code",
     ('<pre data-lang="python"><code># not a heading inside code\nprint(&#39;&lt;b&gt;&#39;)</cod'
      'e></pre><h2>After code</h2>')),
    ('````\n```\nnested\n```\n````\n# after',
     '<pre data-lang=""><code>```\nnested\n```</code></pre><h1>after</h1>'),
    ('| a | b |\n|---|:--:|\n| `x` | **y** |\n| <i>z</i> | [l](/help) |',
     ('<div class="overflow-x-auto"><table><thead><tr><th>a</th><th>b</th></tr></thead><tbody><tr'
      '><td><code>x</code></td><td><strong>y</strong></td></tr><tr><td>&lt;i&gt;z&lt;/i&gt;</td><'
      'td><a href="/help" target="_blank" rel="noopener noreferrer nofollow">l</a></td></tr></tbo'
      'dy></table></div>')),
    ('> [!CAUTION]\n> **No warranty** & no <b>liability</b>',
     '<blockquote>[!CAUTION]<br><strong>No warranty</strong> &amp; no &lt;b&gt;liability&lt;/b&gt;</blockquote>'),
    ('- one\n- [x] done\n- [ ] todo\n\n1. first\n2) second',
     ('<ul><li>one</li><li><input type="checkbox" disabled checked> done</li><li><input type="che'
      'ckbox" disabled > todo</li></ul><ol><li>first</li><li>second</li></ol>')),
    ('<script>alert(1)</script>\n<img src=x onerror=alert(1)>',
     '<p>&lt;script&gt;alert(1)&lt;/script&gt;<br>&lt;img src=x onerror=alert(1)&gt;</p>'),
    ('[click](javascript:alert(1)) [data](data:text/html,hi) [rel](/chat) [proto](//evil.com) [mail](mailto:a@b.c)',
     ('<p>click) data <a href="/chat" target="_blank" rel="noopener noreferrer nofollow">rel</a> '
      'proto <a href="mailto:a@b.c" target="_blank" rel="noopener noreferrer nofollow">mail</a></'
      'p>')),
    ('Visit https://example.com/a_b_c?x=1&y=2 now',
     ('<p>Visit <a href="https://example.com/a_b_c?x=1&y=2" target="_blank" rel="noopener norefer'
      'rer nofollow">https://example.com/a_b_c?x=1&amp;y=2</a> now</p>')),
    ('snake_case_word and __strong__ and _em_ and ~~gone~~',
     '<p>snake_case_word and <strong>strong</strong> and <em>em</em> and <del>gone</del></p>'),
    ('line one\r\nline two\r\n\r\npara two',
     '<p>line one<br>line two</p><p>para two</p>'),
    ('---\n***\n___',
     '<hr><hr><hr>'),
    ('',
     ''),
    ('## Duplicate\n## Duplicate\n## Duplicate',
     '<h2>Duplicate</h2><h2>Duplicate</h2><h2>Duplicate</h2>'),
    ('## Ünïcödé — heading 日本語\ntext',
     '<h2>Ünïcödé — heading 日本語</h2><p>text</p>'),
    ('## A "quoted" heading\'s <tag> & more',
     '<h2>A &quot;quoted&quot; heading&#39;s &lt;tag&gt; &amp; more</h2>'),
    ('# x\n\x00hidden',
     '<h1>x</h1><p>hidden</p>'),
    ('text with trailing spaces   \nnext',
     '<p>text with trailing spaces   <br>next</p>'),
    ('## Heading with trailing #s ##',
     '<h2>Heading with trailing #s ##</h2>'),
    ('  ## indented is not a heading',
     '<p>  ## indented is not a heading</p>'),
    ('## <img src=x onerror=alert(1)> "><script>alert(2)</script>\n# \' onmouseover=\'alert(3)',
     ('<h2>&lt;img src=x onerror=alert(1)&gt; &quot;&gt;&lt;script&gt;alert(2)&lt;/script&gt;</h2'
      '><h1>&#39; onmouseover=&#39;alert(3)</h1>')),
    ('# `docs.search` and **bold** _em_ [ref](https://x.y)',
     ('<h1><code>docs.search</code> and <strong>bold</strong> <em>em</em> <a href="https://x.y" t'
      'arget="_blank" rel="noopener noreferrer nofollow">ref</a></h1>')),
    (None,
     ''),
]


XSS_HEADINGS = [
    '## <img src=x onerror=alert(1)>',
    '# "><script>alert(1)</script>',
    "### ' onmouseover='alert(1)' x='",
    "## [x](javascript:alert(1)) `<svg onload=alert(1)>`",
    '#### &quot; autofocus onfocus=alert(1) &#39;',
    "## \u202e\u0000<iframe srcdoc=x>",
]

SLUG_CASES = [
    "1. Request + security model", "Tools & skills (agentic layer)", "SKILL_AUTHORING.md - how to write skills",
    "`docs.search` and **bold** _em_ [ref](https://x.y)", "snake_case and __strong__ and _em_",
    "Ünïcödé — heading 日本語", "  padded  heading  ", "???", "", "Heading with trailing #s ##",
    "`_private_` code", "A \u00a0nbsp\ttab", "İstanbul ΣΑΣ", "x-1", "emoji 🚀 rocket", "a_b_c", "[a](b) [c](d)",
    "C# / .NET & F#", "100% done", "café (déjà vu)",
]


#: help-reflow.js (Docs page only): GitHub soft wraps before md.js renders; code, headings, tables, rules untouched.
REFLOW_CASES = [
    ("one\ntwo\nthree", "one two three"),
    ("hard  \nbreak", "hard  \nbreak"),
    ("- item\n  continued\n- next\nlazy", "- item continued\n- next lazy"),
    ("1. first\n   more\n2) second", "1. first more\n2) second"),
    ("```py\nx = 1\ny = 2\n```\npara\nline", "```py\nx = 1\ny = 2\n```\npara line"),
    ("````\n```\nkeep\nme\n```\n````\nafter", "````\n```\nkeep\nme\n```\n````\nafter"),
    ("## Heading\nnext\nline\n### Sub", "## Heading\nnext line\n### Sub"),
    ("> [!NOTE]\n> a\n> b", "> [!NOTE]\n> a b"),
    ("| a | b |\n|---|---|\n| c | d |", "| a | b |\n|---|---|\n| c | d |"),
    ("text\n---\nmore", "text\n---\nmore"),
    ("para\n\n- list\n\nafter\nwrap", "para\n\n- list\n\nafter wrap"),
    ("unclosed\n```\na\nb", "unclosed\n```\na\nb"),
    ("##### deep\nline", "##### deep line"),
    ("a\r\nb", "a b"),
]


def _node() -> str | None:
    return str(NODE) if NODE.is_file() else shutil.which("node")


def _run(tmp_path: Path, payload: dict) -> dict:
    node = _node()
    if node is None:
        pytest.skip("no node.js runtime available")
    harness = tmp_path / "md_harness.mjs"
    harness.write_text(
        f"import {{ renderMarkdown, setMarkdown, slugify }} from {json.dumps(MD_JS.as_uri())};\n"
        f"import {{ reflow }} from {json.dumps(REFLOW_JS.as_uri())};\n"
        'import { readFileSync } from "node:fs";\n'
        "const p = JSON.parse(readFileSync(process.argv[2], 'utf8'));\n"
        "const node = {};\n"
        "const out = {\n"
        "  plain: p.corpus.map((s) => renderMarkdown(s)),\n"
        "  emptyOpts: p.corpus.map((s) => renderMarkdown(s, {})),\n"
        "  falseOpts: p.corpus.map((s) => renderMarkdown(s, { headingIds: false, idPrefix: 'x-' })),\n"
        "  viaSet: p.corpus.map((s) => { setMarkdown(node, s); return node.innerHTML; }),\n"
        "  undef: renderMarkdown(undefined),\n"
        "  withIds: p.corpus.map((s) => renderMarkdown(s, { headingIds: true })),\n"
        "  xss: p.xss.map((s) => renderMarkdown(s, { headingIds: true, idPrefix: '\\\"><img src=x onerror=1>' })),\n"
        "  slugs: p.slugs.map((s) => slugify(s)),\n"
        "  docs: p.docs.map((s) => renderMarkdown(s, { headingIds: true })),\n"
        "  pageDocs: p.docs.map((s) => renderMarkdown(reflow(s), { headingIds: true, idPrefix: 'doc-' })),\n"
        "  reflow: p.reflow.map((s) => reflow(s)),\n"
        "};\n"
        "console.log(JSON.stringify(out));\n", encoding="utf-8")
    data = tmp_path / "md_input.json"
    data.write_text(json.dumps(payload), encoding="utf-8")
    proc = subprocess.run([node, str(harness), str(data)], capture_output=True, text=True, encoding="utf-8",  # noqa: S603
                          timeout=120, check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.fixture(scope="module")
def rendered(tmp_path_factory) -> dict:
    docs = docs_index.discover()
    out = _run(tmp_path_factory.mktemp("md"), {"corpus": [src for src, _ in GOLDEN], "xss": XSS_HEADINGS,
                                                "slugs": SLUG_CASES, "docs": [d.text for d in docs],
                                                "reflow": [src for src, _ in REFLOW_CASES]})
    out["doc_objects"] = docs
    return out


_IDS = re.compile(r'<h([1-4]) id="([^"]*)">')


def test_without_the_option_the_html_is_byte_for_byte_unchanged(rendered):
    expected = [html for _, html in GOLDEN]
    assert rendered["plain"] == expected
    assert rendered["emptyOpts"] == expected
    assert rendered["falseOpts"] == expected  # headingIds false: idPrefix is ignored too
    assert rendered["viaSet"] == expected  # setMarkdown(node, src) - how the chat calls it
    assert rendered["undef"] == ""


def test_heading_ids_only_add_an_id_to_h1_h4(rendered):
    for (src, html), with_ids in zip(GOLDEN, rendered["withIds"], strict=True):
        assert _IDS.sub(r"<h\1>", with_ids) == html, src  # nothing else changes
        assert with_ids.count(' id="') == len(_IDS.findall(with_ids))
    dup = rendered["withIds"][[s for s, _ in GOLDEN].index("## Duplicate\n## Duplicate\n## Duplicate")]
    assert [m[1] for m in _IDS.findall(dup)] == ["duplicate", "duplicate-1", "duplicate-2"]
    assert "<h1 " not in rendered["withIds"][[s for s, _ in GOLDEN].index("##### not a heading\n###### also not")]


def test_heading_ids_cannot_inject_markup(rendered):
    for src, html in zip(XSS_HEADINGS, rendered["xss"], strict=True):
        ids = _IDS.findall(html)
        assert len(ids) == 1, (src, html)
        assert re.fullmatch(r"[\w-]+", ids[0][1]), ids  # letters, digits, "_" and "-" only
        assert ids[0][1].startswith("imgsrcxonerror1")  # the prefix is reduced to [A-Za-z0-9_-]
        tags = re.findall(r"<(/?[a-z0-9]+)", html)
        assert set(tags) <= {"h1", "/h1", "h2", "/h2", "h3", "/h3", "h4", "/h4", "code", "/code"}, (src, tags)
        assert "<img" not in html and "<script" not in html and "<iframe" not in html and "<svg" not in html
        assert not re.search(r"\son\w+=", re.sub(r"&[a-z#0-9]+;", "", html).split(">", 1)[0]), html


def test_python_and_javascript_slugs_agree(rendered):
    assert rendered["slugs"] == [docs_index.slugify(s) for s in SLUG_CASES]
    assert docs_index.slugify("1. Request + security model") == "1-request--security-model"
    assert docs_index.slugify("`docs.search` and **bold** _em_ [ref](https://x.y)") == "docssearch-and-bold-em-ref"
    assert docs_index.slugify("???") == "section"


def test_every_indexed_document_gets_the_same_anchors_in_python_and_in_the_browser(rendered):
    docs = rendered["doc_objects"]
    assert {d.slug for d in docs} >= {"readme", "dev-guide", "tools", "skill-authoring", "runtimes"}
    for doc, html in zip(docs, rendered["docs"], strict=True):
        js_ids = [m[1] for m in _IDS.findall(html)]
        py_ids = [h.anchor for h in docs_index.headings(doc.text)]
        assert js_ids == py_ids, doc.path
        assert len(js_ids) == len(set(js_ids)), doc.path
        chunk_anchors = {c.anchor for c in docs_index.chunk_markdown(doc.text)} - {""}
        assert chunk_anchors <= set(js_ids), doc.path  # every search hit lands on a real heading


def test_reflow_joins_soft_wraps_and_never_touches_code_headings_or_tables(rendered):
    assert rendered["reflow"] == [want for _, want in REFLOW_CASES]


def test_the_docs_page_rendering_keeps_every_anchor_of_the_index(rendered):
    """What /help renders (reflow + md.js, ids prefixed "doc-") has exactly the indexed anchors, in order."""
    for doc, html, plain in zip(rendered["doc_objects"], rendered["pageDocs"], rendered["docs"], strict=True):
        ids = [m[1] for m in _IDS.findall(html)]
        assert ids == ["doc-" + h.anchor for h in docs_index.headings(doc.text)], doc.path
        assert re.findall(r"<pre[^>]*>.*?</pre>", html, re.S) == re.findall(r"<pre[^>]*>.*?</pre>", plain, re.S)
        assert html.count("<br>") <= plain.count("<br>"), doc.path  # soft wraps joined, code blocks identical
