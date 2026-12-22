"""Videos and images on the Docs page: ``![Title](media/x.webm)`` embeds of docs/media files (app/services/
docs_media.py) - the Markdown rewrite (never inside code), ``GET /help/media/<name>`` (login, exact content types,
inline + nosniff, Range for seeking, no traversal / symlink escape / disguised files) and the page wiring
(rewritten payload, help-media.js with the CSP nonce)."""
# ruff: noqa: F811 - the docs_root fixture is imported from tests/test_help_docs.py

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app.services import docs_index, docs_media
from tests.conftest import NONCE_ATTR_RE, NONCE_HEADER_RE, api_headers
from tests.test_help_docs import docs_root  # noqa: F401 - pytest fixture, injected by name

ROOT = Path(__file__).resolve().parents[1]
HELP_MEDIA_JS = ROOT / "app" / "static" / "js" / "pages" / "help-media.js"
MD_JS = ROOT / "app" / "static" / "js" / "core" / "md.js"
REFLOW_JS = ROOT / "app" / "static" / "js" / "pages" / "help-reflow.js"
NODE = ROOT / ".venv" / "Lib" / "site-packages" / "playwright" / "driver" / "node.exe"

# Tiny files that start with the right magic bytes.
WEBM = b"\x1a\x45\xdf\xa3" + b"\x9f\x42\x86\x81\x01" + bytes(range(64))
MP4 = b"\x00\x00\x00\x18ftypmp42" + bytes(48)
GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00" + bytes(16)
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + bytes(24)
PNG = b"\x89PNG\r\n\x1a\n" + bytes(24)
JPEG = b"\xff\xd8\xff\xe0" + bytes(24)
FILES = {"demo.webm": WEBM, "clip.mp4": MP4, "anim.gif": GIF, "still.webp": WEBP, "shot.png": PNG,
         "photo.jpg": JPEG, "photo2.jpeg": JPEG, "sub/deep/nested.webm": WEBM,
         ".hidden.webm": WEBM, "notes.txt": b"plain text", "fake.webm": b"<html>not a video</html>",
         "a/b/c/four.webm": WEBM}
SECRET = b"SECRET_KEY=SECRET-ENV-TOKEN"


@pytest.fixture
def media_root(tmp_path, monkeypatch) -> Path:
    """A private project tree with docs/media files (and secrets next to it); ``docs_index.ROOT`` points at it."""
    media = tmp_path / "docs" / "media"
    for rel, data in FILES.items():
        (media / rel).parent.mkdir(parents=True, exist_ok=True)
        (media / rel).write_bytes(data)
    (tmp_path / ".env").write_bytes(SECRET)
    (tmp_path / "README.md").write_text("# Readme\n\nSECRET-README\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "escape.webm").write_bytes(WEBM)
    monkeypatch.setattr(docs_index, "ROOT", tmp_path)
    return tmp_path


# ------------------------------------------------------------------------------------------------ rewrite
@pytest.mark.parametrize("src,expected", [
    ("![Demo](media/demo.webm)", "[Demo](/help/media/demo.webm?embed=1)"),
    ("![Demo](./media/demo.webm)", "[Demo](/help/media/demo.webm?embed=1)"),
    ("![Demo](docs/media/demo.webm)", "[Demo](/help/media/demo.webm?embed=1)"),
    ("![Demo](./docs/media/demo.webm)", "[Demo](/help/media/demo.webm?embed=1)"),
    ("![A clip](media/clip.mp4)", "[A clip](/help/media/clip.mp4?embed=1)"),
    ("![Spinner](media/anim.gif)", "[Spinner](/help/media/anim.gif?embed=1)"),
    ("![Still](media/still.webp)", "[Still](/help/media/still.webp?embed=1)"),
    ("![Shot](media/shot.png) ![Photo](media/photo.JPG) ![P2](media/p.jpeg)",
     "[Shot](/help/media/shot.png?embed=1) [Photo](/help/media/photo.JPG?embed=1) [P2](/help/media/p.jpeg?embed=1)"),
    ("![](media/sub/deep/nested.webm)", "[nested.webm](/help/media/sub/deep/nested.webm?embed=1)"),
    ("![  ](media/demo.webm)", "[demo.webm](/help/media/demo.webm?embed=1)"),
    ("See ![Demo](media/demo.webm) here.", "See [Demo](/help/media/demo.webm?embed=1) here."),
    ("- ![Item](media/demo.webm)\n> ![Quote](media/demo.webm)",
     "- [Item](/help/media/demo.webm?embed=1)\n> [Quote](/help/media/demo.webm?embed=1)"),
])
def test_rewrite_turns_media_embeds_into_embed_links(src, expected):
    assert docs_media.rewrite(src) == expected


@pytest.mark.parametrize("src", [
    "```\n![Demo](media/demo.webm)\n```",
    "````md\n```\n![Demo](media/demo.webm)\n```\n![Still code](media/demo.webm)\n````",
    "```\nnever closed\n\n![Demo](media/demo.webm)\n",
    "Write `![Demo](media/demo.webm)` in README.md.",
    "Write `see the\n![Demo](media/demo.webm)` - a code span over a soft wrap.",
    "## ![Heading](media/demo.webm)",
    "![t](media/notes.txt) ![t](media/x.svg) ![t](media/x.html) ![t](media/x.webm.exe)",
    "![t](media/../README.md) ![t](media/../.env.webm) ![t](media/sub/../demo.webm) ![t](../media/demo.webm)",
    "![t](https://example.com/media/demo.webm) ![t](http://example.com/x.webm) ![t](//example.com/media/demo.webm)",
    "![t](/media/demo.webm) ![t](/help/media/demo.webm) ![t](media/) ![t](media/.hidden.webm)",
    "![t](media/a/b/c/four.webm) ![t](media/a%2fb.webm) ![t](media\\demo.webm) ![t](C:/media/demo.webm)",
    "![t](media/demo.webm#t=5) ![t](media/demo.webm?x=1) ![t](media/con.webm) ![t](docs/docs/media/demo.webm)",
    "[Demo](media/demo.webm) is a link, not an embed; ![Demo] (media/demo.webm) neither.",
])
def test_rewrite_leaves_code_headings_and_anything_else_alone(src):
    assert docs_media.rewrite(src) == src


def test_rewrite_keeps_the_rest_of_the_document_byte_for_byte():
    doc = ("# Title\r\n\r\nIntro with `code` and a [link](/help/guide).\r\n\r\n```bash\r\n![x](media/demo.webm)\r\n"
           "```\r\n\r\n![Demo](media/demo.webm)\r\n\r\n| a | ![b](media/shot.png) |\r\n|---|---|\r\n")
    out = docs_media.rewrite(doc)
    assert out == doc.replace("\r\n![Demo](media/demo.webm)", "\r\n[Demo](/help/media/demo.webm?embed=1)").replace(
        "![b](media/shot.png)", "[b](/help/media/shot.png?embed=1)")
    assert "```bash\r\n![x](media/demo.webm)\r\n```" in out  # fenced code is untouched
    plain = "# Plain\n\nNo embeds here: [a](/x), `![code](media/demo.webm)`.\n"
    assert docs_media.rewrite(plain) == plain and docs_media.rewrite("") == ""


# ------------------------------------------------------------------------------------------------ resolve
def test_resolve_accepts_real_media_files_with_their_types(media_root):
    media = media_root / "docs" / "media"
    expected = {"demo.webm": "video/webm", "clip.mp4": "video/mp4", "anim.gif": "image/gif",
                "still.webp": "image/webp", "shot.png": "image/png", "photo.jpg": "image/jpeg",
                "photo2.jpeg": "image/jpeg", "sub/deep/nested.webm": "video/webm"}
    for name, ctype in expected.items():
        found = docs_media.resolve(name)
        assert found is not None, name
        assert found[0] == (media / name).resolve() and found[1] == ctype
    assert docs_media.media_dir() == media  # follows docs_index.ROOT at call time


@pytest.mark.parametrize("name", [
    "", "/", "missing.webm", "notes.txt", "fake.webm", ".hidden.webm", "a/b/c/four.webm", "sub", "sub/",
    "../README.md", "../.env", "..", "../outside/escape.webm", "sub/../demo.webm", "./demo.webm", "sub//nested.webm",
    "..\\README.md", "sub\\deep\\nested.webm", "/etc/passwd", "/demo.webm", "C:/Windows/win.ini", "C:demo.webm",
    "demo.webm/", "demo.webm.", "demo.webm:stream", "demo.webm::$DATA", "%2e%2e/README.md", "demo.webm\x00.png",
    "NUL.webm", "con.mp4", "x" * 200 + ".webm",
])
def test_resolve_refuses_anything_else(media_root, name):
    assert docs_media.resolve(name) is None


def test_resolve_refuses_files_over_the_size_cap(media_root, monkeypatch):
    monkeypatch.setattr(docs_media, "MAX_BYTES", len(WEBM) - 1)
    assert docs_media.resolve("demo.webm") is None
    monkeypatch.setattr(docs_media, "MAX_BYTES", len(WEBM))
    assert docs_media.resolve("demo.webm") is not None


def test_resolve_refuses_links_that_lead_out_of_the_folder(media_root):
    media = media_root / "docs" / "media"
    made = []
    try:
        os.symlink(media_root / "outside" / "escape.webm", media / "link.webm")
        made.append("link.webm")
        os.symlink(media_root / "outside", media / "linkdir", target_is_directory=True)
        made.append("linkdir/escape.webm")
    except (OSError, NotImplementedError):
        if sys.platform == "win32":  # symlinks need Developer Mode on Windows; a junction needs no rights
            import _winapi

            _winapi.CreateJunction(str(media_root / "outside"), str(media / "junction"))
            made.append("junction/escape.webm")
    if not made:
        pytest.skip("this OS cannot create symlinks or junctions here")
    for name in made:
        assert (media / name).exists() and docs_media.resolve(name) is None, name


# ------------------------------------------------------------------------------------------------ the route
@pytest.mark.parametrize("name,ctype", [
    ("demo.webm", "video/webm"), ("clip.mp4", "video/mp4"), ("anim.gif", "image/gif"), ("still.webp", "image/webp"),
    ("shot.png", "image/png"), ("photo.jpg", "image/jpeg"), ("photo2.jpeg", "image/jpeg"),
    ("sub/deep/nested.webm", "video/webm"),
])
def test_media_route_serves_the_file_inline_with_its_exact_type(auth_client, media_root, name, ctype):
    r = auth_client.get(f"/help/media/{name}", params={"embed": "1"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == ctype and r.content == FILES[name]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-disposition"] == f'inline; filename="{name.rsplit("/", 1)[-1]}"'
    assert r.headers["cache-control"] == "private, max-age=3600" and r.headers["accept-ranges"] == "bytes"
    assert "content-encoding" not in r.headers  # never gzipped


def test_media_route_answers_range_requests_so_videos_can_seek(auth_client, media_root):
    r = auth_client.get("/help/media/demo.webm", headers={"Range": "bytes=4-11"})
    assert r.status_code == 206 and r.content == WEBM[4:12]
    assert r.headers["content-range"] == f"bytes 4-11/{len(WEBM)}" and r.headers["content-type"] == "video/webm"
    tail = auth_client.get("/help/media/demo.webm", headers={"Range": "bytes=-5"})
    assert tail.status_code == 206 and tail.content == WEBM[-5:]
    assert auth_client.get("/help/media/demo.webm", headers={"Range": "bytes=999999-"}).status_code == 416


def test_media_route_needs_login(client, media_root):
    r = client.get("/help/media/demo.webm", follow_redirects=False, headers={"accept": "text/html"})
    assert r.status_code in (302, 303) and "/auth/login" in r.headers["location"]
    r = client.get("/help/media/demo.webm", follow_redirects=False, headers={"accept": "application/json"})
    assert r.status_code == 401 and r.content != WEBM


@pytest.mark.parametrize("path", [
    "/help/media/../README.md", "/help/media/..%2fREADME.md", "/help/media/..%2f..%2f.env", "/help/media/%2e%2e/.env",
    "/help/media/%2e%2e%2f.env", "/help/media/..%5c.env", "/help/media/..%5c..%5cREADME.md", "/help/media/%5c.env",
    "/help/media//etc/passwd", "/help/media/C:%5cWindows%5cwin.ini", "/help/media/C:/Windows/win.ini",
    "/help/media/.hidden.webm", "/help/media/notes.txt", "/help/media/fake.webm", "/help/media/missing.webm",
    "/help/media/sub", "/help/media/sub/", "/help/media/a/b/c/four.webm", "/help/media/outside/escape.webm",
    "/help/media/..%2foutside%2fescape.webm", "/help/media/demo.webm%00.png", "/help/media/",
])
def test_media_route_refuses_traversal_and_disguised_files(auth_client, media_root, path):
    r = auth_client.get(path, headers={"accept": "application/json"})
    assert r.status_code == 404, (path, r.status_code)
    assert b"SECRET" not in r.content and r.content not in (WEBM, b"plain text", b"<html>not a video</html>")


# ------------------------------------------------------------------------------------------------ the page
def _payload(html: str) -> dict:
    m = re.search(r'<script id="help-doc" type="application/json" nonce="[^"]+">(.*?)</script>', html, re.S)
    assert m, "no document payload"
    return json.loads(m.group(1))


def test_docs_page_embeds_media_and_loads_the_media_script_with_the_nonce(auth_client, docs_root):
    media = docs_root / "docs" / "media"
    media.mkdir(parents=True, exist_ok=True)
    (media / "demo.webm").write_bytes(WEBM)
    doc = ("# Clips\n\n![Demo](media/demo.webm)\n\nREADME style: ![Shot](docs/media/shot.png)\n\n"
           "```md\n![Demo](media/demo.webm)\n```\n")
    (docs_root / "docs" / "CLIPS.md").write_text(doc, encoding="utf-8", newline="\n")
    r = auth_client.get("/help/clips", headers={"accept": "text/html"})
    assert r.status_code == 200
    markdown = _payload(r.text)["markdown"]
    assert markdown == ("# Clips\n\n[Demo](/help/media/demo.webm?embed=1)\n\nREADME style: "
                        "[Shot](/help/media/shot.png?embed=1)\n\n```md\n![Demo](media/demo.webm)\n```\n")
    nonce = NONCE_HEADER_RE.search(r.headers["content-security-policy"]).group(1)
    assert set(NONCE_ATTR_RE.findall(r.text)) == {nonce}
    scripts = re.findall(r'<script type="module" src="/static/js/pages/(help(?:-media)?\.js)\?v=\w+" nonce="([^"]+)">',
                         r.text)
    assert scripts == [("help.js", nonce), ("help-media.js", nonce)]  # the media script runs after help.js
    csp = r.headers["content-security-policy"]
    assert "media-src 'self' blob:" in csp and "img-src 'self' data:" in csp
    api = auth_client.get("/api/help/docs/clips", headers=api_headers(auth_client)).json()
    assert api["markdown"] == doc  # the API keeps the document as written
    video = auth_client.get("/help/media/demo.webm", params={"embed": "1"})
    assert video.status_code == 200 and video.content == WEBM


def _node() -> str | None:
    return str(NODE) if NODE.is_file() else shutil.which("node")


def test_md_js_renders_the_rewritten_embeds_as_the_links_help_media_js_upgrades(tmp_path):
    """The page pipeline (reflow + md.js) gets the rewritten Markdown: each embed must come out as a same-origin
    link with ``?embed=1`` - alone in its paragraph when it stood alone - and code must stay code."""
    node = _node()
    if node is None:
        pytest.skip("no node.js runtime available")
    src = docs_media.rewrite("# Clips\n\n![Demo & co](media/demo.webm)\n\nSee ![Shot](docs/media/shot.png) here,\n"
                             "wrapped.\n\n```\n![Code](media/demo.webm)\n```\n\nInline `![Code](media/a.gif)`.\n")
    (tmp_path / "doc.md").write_text(src, encoding="utf-8", newline="\n")
    harness = tmp_path / "harness.mjs"
    harness.write_text(
        f"import {{ renderMarkdown }} from {json.dumps(MD_JS.as_uri())};\n"
        f"import {{ reflow }} from {json.dumps(REFLOW_JS.as_uri())};\n"
        'import { readFileSync } from "node:fs";\n'
        "const src = readFileSync(process.argv[2], 'utf8');\n"
        "console.log(JSON.stringify(renderMarkdown(reflow(src), { headingIds: true, idPrefix: 'doc-' })));\n",
        encoding="utf-8")
    proc = subprocess.run([node, str(harness), str(tmp_path / "doc.md")], capture_output=True, text=True,  # noqa: S603
                          encoding="utf-8", timeout=120, check=False)
    assert proc.returncode == 0, proc.stderr
    html = json.loads(proc.stdout)
    attrs = 'target="_blank" rel="noopener noreferrer nofollow"'
    assert f'<p><a href="/help/media/demo.webm?embed=1" {attrs}>Demo &amp; co</a></p>' in html
    assert f'<p>See <a href="/help/media/shot.png?embed=1" {attrs}>Shot</a> here, wrapped.</p>' in html
    assert '<pre data-lang=""><code>![Code](media/demo.webm)</code></pre>' in html
    assert "<p>Inline <code>![Code](media/a.gif)</code>.</p>" in html


def test_media_script_is_served_and_builds_elements_with_dom_apis_only(auth_client):
    source = HELP_MEDIA_JS.read_text(encoding="utf-8")
    assert source.startswith("/*! Elvin Ace - help-media.js")
    assert not re.search(r"\.innerHTML\b|\.outerHTML\b|insertAdjacentHTML|document\.write|\beval\s*\(|new Function",
                         source)
    assert 'setAttribute("style"' not in source and ".style." not in source
    for needle in ('"controls", "muted", "playsinline"', 'preload = "metadata"', '"aria-label"', 'loading = "lazy"',
                   'searchParams.has("embed")', 'createElement("figure")', 'createElement("figcaption")'):
        assert needle in source, needle
    r = auth_client.get("/static/js/pages/help-media.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]
    node = _node()
    if node is None:
        return
    for text in (source, r.text):  # the source and the (minified) copy the browser gets both parse
        check = subprocess.run([node, "--input-type=module", "--check"], input=text, capture_output=True,  # noqa: S603
                               text=True, encoding="utf-8", timeout=60, check=False)
        assert check.returncode == 0, check.stderr


def test_the_classes_the_media_script_uses_exist_in_the_compiled_css():
    css = (ROOT / "app" / "static" / "css" / "tailwind.css").read_text(encoding="utf-8")
    source = HELP_MEDIA_JS.read_text(encoding="utf-8")
    classes = {c for line in re.findall(r'className = "([^"]+)"', source) for c in line.split()}
    assert {"aspect-video", "rounded-xl", "border-line", "text-ink-faint", "mt-1.5"} <= classes
    for c in classes:
        assert re.search(r"\." + re.escape(c.replace(".", "\\.")) + r"[{,:\s]", css), c
