"""web.search (DuckDuckGo HTML, regex-parsed) and web.fetch (reader text) - network mocked."""

# ruff: noqa: E501 - long fixture HTML and assertion lines
from __future__ import annotations

from app.services import safe_http
from app.services.browser import reader, websearch

DDG_HTML = """
<div class="serp__results"><div id="links" class="results">
<div class="result results_links results_links_deep result--ad">
  <div class="links_main links_deep result__body">
    <h2 class="result__title"><a rel="nofollow" class="result__a" href="https://duckduckgo.com/y.js?ad_domain=x">Sponsored thing</a></h2>
    <a class="result__snippet" href="#">Buy now!</a></div></div>
<div class="result results_links results_links_deep web-result ">
  <div class="links_main links_deep result__body">
    <h2 class="result__title">
      <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.github.com%2Fen%2Frepositories%2Fworking-with-files%2Fadding-a-file&amp;rut=abc">Adding a file to a <b>repository</b> - GitHub Docs</a>
    </h2>
    <div class="result__extras"><a class="result__url" href="#">docs.github.com</a></div>
    <a class="result__snippet" href="#">You can <b>upload</b> and commit an existing file to a repository on GitHub.</a>
  </div></div>
<div class="result results_links results_links_deep web-result ">
  <div class="links_main links_deep result__body">
    <h2 class="result__title"><a rel="nofollow" class="result__a" href="https://stackoverflow.com/q/1">Upload folder &amp; files?</a></h2>
    <a class="result__snippet" href="#">Drag the folder onto the page.</a></div></div>
<div class="result results_links web-result"><div class="result__body">
    <h2 class="result__title"><a class="result__a" href="https://www.googletagmanager.com/x">Tracker</a></h2></div></div>
</div></div>"""

DDG_LITE = """<table>
<tr><td><a rel="nofollow" href="https://example.com/a" class='result-link'>Example A</a></td></tr>
<tr><td class='result-snippet'>First <b>snippet</b></td></tr>
<tr><td><a rel="nofollow" href="https://example.org/b" class='result-link'>Example B</a></td></tr>
<tr><td class='result-snippet'>Second snippet</td></tr>
</table>"""

ARTICLE = """<!doctype html><html lang="en"><head><title>Ignored title</title>
<meta property="og:title" content="How to upload a folder"><meta name="author" content="Ann Writer">
<meta property="og:site_name" content="Docs Site"></head>
<body><nav class="navbar"><a href="/">Home</a><a href="/x">Menu item</a></nav>
<div class="cookie-banner">We use cookies. Accept?</div>
<aside class="sidebar">Related: buy stuff</aside>
<article><h1>How to upload a folder</h1>
<p>First, open the repository page and choose the option to add files, then drag the folder in.</p>
<p>Second, wait until every file has finished uploading, enter a commit message, and commit.</p>
<ul><li>Keep secrets out of the upload</li><li>Large files need Git LFS</li></ul>
<table><tr><th>Limit</th><th>Value</th></tr><tr><td>Files per upload</td><td>100</td></tr></table>
<script>alert('x')</script><form><input name="q"><button>Go</button></form>
</article><footer class="site-footer">Copyright</footer></body></html>"""


def test_parse_ddg_html_skips_ads_and_decodes_redirects():
    results = websearch.parse_ddg_html(DDG_HTML, 8)
    urls = [r["url"] for r in results]
    assert urls[0] == "https://docs.github.com/en/repositories/working-with-files/adding-a-file"
    assert "https://stackoverflow.com/q/1" in urls
    assert not any("y.js" in u for u in urls)
    assert results[0]["title"] == "Adding a file to a repository - GitHub Docs"
    assert results[0]["snippet"].startswith("You can upload and commit")
    assert results[1]["title"] == "Upload folder & files?"


def test_parse_ddg_lite():
    results = websearch.parse_ddg_lite(DDG_LITE, 8)
    assert [r["title"] for r in results] == ["Example A", "Example B"]
    assert results[0]["snippet"] == "First snippet"


async def test_web_search_uses_safe_http_and_filters_trackers(monkeypatch):
    calls = []

    async def fake_get(url, **kwargs):
        calls.append(url)
        return safe_http.SafeResponse(200, {"content-type": "text/html; charset=utf-8"}, DDG_HTML.encode(), url)

    monkeypatch.setattr(websearch, "safe_get", fake_get)
    res = await websearch.web_search("upload folder to github", 5)
    assert res["ok"] and calls[0].startswith("https://html.duckduckgo.com/html/?q=upload+folder+to+github")
    assert all("googletagmanager" not in r["url"] for r in res["results"])
    assert "DATA" in res["note"]


async def test_web_search_falls_back_to_lite_when_rate_limited(monkeypatch):
    async def fake_get(url, **kwargs):
        if "html.duckduckgo" in url:
            return safe_http.SafeResponse(200, {"content-type": "text/html"}, b'<div class="anomaly-modal">bots</div>', url)
        return safe_http.SafeResponse(200, {"content-type": "text/html"}, DDG_LITE.encode(), url)

    monkeypatch.setattr(websearch, "safe_get", fake_get)
    res = await websearch.web_search("example", 5)
    assert res["ok"] and res["results"][0]["url"] == "https://example.com/a"


async def test_web_search_reports_failure_honestly(monkeypatch):
    async def fake_get(url, **kwargs):
        return safe_http.SafeResponse(503, {}, b"", url)

    monkeypatch.setattr(websearch, "safe_get", fake_get)
    res = await websearch.web_search("anything", 5)
    assert res["ok"] is False and "search failed" in res["error"]
    assert (await websearch.web_search("   "))["ok"] is False


def test_reader_mode_keeps_the_article_only():
    data = reader.extract_readable(ARTICLE, "https://docs.example.com/upload")
    text = data["text"]
    assert data["title"] == "How to upload a folder" and data["byline"] == "Ann Writer" and data["site"] == "Docs Site"
    assert "# How to upload a folder" in text
    assert "drag the folder in" in text and "- Keep secrets out of the upload" in text
    assert "Files per upload | 100" in text
    for noise in ("Menu item", "We use cookies", "Related: buy stuff", "Copyright", "alert("):
        assert noise not in text
    win = reader.window(text, 0, 200)
    assert len(win["text"]) == 200 and win["next_offset"] == 200 and win["total_chars"] == len(text)
    assert reader.window(text, 10_000_000, 500)["next_offset"] is None


async def test_web_fetch_html_and_refusals(monkeypatch):
    async def fake_get(url, **kwargs):
        return safe_http.SafeResponse(200, {"content-type": "text/html"}, ARTICLE.encode(), url)

    monkeypatch.setattr(websearch, "safe_get", fake_get)
    res = await websearch.web_fetch("https://docs.example.com/upload", limit=300)
    assert res["ok"] and res["kind"] == "html" and res["title"] == "How to upload a folder"
    assert len(res["text"]) <= 300 and res["next_offset"] == 300

    async def binary(url, **kwargs):
        return safe_http.SafeResponse(200, {"content-type": "application/zip"}, b"PK\x03\x04", url)

    monkeypatch.setattr(websearch, "safe_get", binary)
    res = await websearch.web_fetch("https://files.example.com/a.zip")
    assert res["ok"] is False and "browser.download" in res["error"]


async def test_web_fetch_ssrf_refused():
    res = await websearch.web_fetch("http://127.0.0.1:8777/api/chats")
    assert res["ok"] is False and res["error"].startswith("refused")
    res = await websearch.web_fetch("http://[::1]/")
    assert res["ok"] is False
