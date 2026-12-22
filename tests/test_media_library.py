"""Media library: page, auth/CSRF, uploads (rights checkbox, magic bytes, ClamAV fail-closed), registering workspace
files and YouTube links, AJAX pagination + filters, file streaming with Range, thumbnails, edits, favourites, removal,
live sync events, YouTube result parsing (regex on a fixture page) and the thumbnail proxy."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from tests.conftest import api_headers
from tests.test_media_generation import capture_events, disable_llm, mp3_bytes, png_bytes, syncs


@pytest.fixture(autouse=True)
def _llm_down_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """No model in these tests (fast failures instead of network timeouts)."""
    disable_llm(monkeypatch)


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    return capture_events(monkeypatch)


def upload(client, data: bytes, name: str, *, rights: bool = True, tags: str = "", moods: str = "", title: str = ""):
    return client.post("/api/media/upload", files={"file": (name, data, "application/octet-stream")},
                       data={"rights": "true" if rights else "false", "tags": tags, "moods": moods, "title": title},
                       headers=api_headers(client))


# ------------------------------------------------------------------------------------------------ page + auth
def test_media_page_renders_with_disclaimer_and_reasons(auth_client):
    from app.routers.media import PAGE_PATH

    r = auth_client.get(PAGE_PATH, headers={"accept": "text/html"})
    assert r.status_code == 200
    html = r.text
    assert "Disclaimer" in html and "id=\"media-grid\"" in html and "js/pages/media.js" in html
    assert "FLUX is not installed" in html or "FLUX is switched off" in html  # the reason is shown
    assert 'style="' not in html  # strict CSP: no inline styles
    nav = auth_client.get("/chat", headers={"accept": "text/html"}).text
    assert f'href="{PAGE_PATH}"' in nav and 'href="/characters"' in nav


def test_media_page_lives_at_media_and_library_redirects(auth_client):
    from app.routers import media

    # The boilerplate's public "media" static folder is no longer mounted (EXTRA_STATIC_DIRS is empty).
    assert media._static_owns("/media") is False
    assert media.PAGE_PATH == "/media"
    assert auth_client.get("/media", headers={"accept": "text/html"}).status_code == 200
    r = auth_client.get("/library", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code in (301, 302, 303, 307, 308) and r.headers["location"].endswith("/media")


def test_media_api_requires_login_and_csrf(client):
    assert client.get("/api/media/items", headers={"accept": "application/json"}).status_code == 401
    assert client.get("/api/mood/current", headers={"accept": "application/json"}).status_code == 401
    from tests.conftest import login

    login(client)
    r = client.post("/api/media/upload", files={"file": ("a.png", png_bytes(), "image/png")}, data={"rights": "true"},
                    headers={"accept": "application/json"})
    assert r.status_code == 403  # no CSRF token


# ------------------------------------------------------------------------------------------------ uploads
def test_upload_requires_rights_and_real_media(auth_client):
    r = upload(auth_client, png_bytes(), "photo.png", rights=False)
    assert r.status_code == 422 and "permission" in r.json()["detail"]
    r = upload(auth_client, b"%PDF-1.7 not media", "doc.pdf")
    assert r.status_code == 415
    r = upload(auth_client, b"\x89PNG\r\n\x1a\n" + b"broken" * 20, "broken.png")
    assert r.status_code == 422  # magic bytes alone are not enough: the image must decode


def test_upload_image_and_music_then_stream(auth_client, events):
    tag = f"up{uuid.uuid4().hex[:8]}"
    r = upload(auth_client, png_bytes((300, 200)), "sunset.PNG", tags=tag, moods="calm,peaceful,Weird_mood")
    assert r.status_code == 200, r.text
    img = r.json()
    assert img["kind"] == "image" and img["source"] == "upload" and img["moods"] == ["calm", "peaceful", "weird-mood"]
    assert img["thumb"] and img["url"].endswith("/file") and img["mime"] == "image/png"
    r = upload(auth_client, mp3_bytes(20000), "song.mp3", tags=tag, title="My song")
    track = r.json()
    assert track["kind"] == "music" and track["title"] == "My song" and track["mime"] == "audio/mpeg"
    # Range requests (seeking in the player)
    part = auth_client.get(f"/api/media/items/{track['id']}/file", headers={"Range": "bytes=0-9"})
    assert part.status_code == 206 and len(part.content) == 10 and part.content.startswith(b"ID3")
    full = auth_client.get(f"/api/media/items/{track['id']}/file?download=1")
    assert full.status_code == 200 and "attachment" in full.headers["content-disposition"]
    thumb = auth_client.get(f"/api/media/items/{img['id']}/thumb")
    assert thumb.status_code == 200 and thumb.content.startswith(b"\xff\xd8\xff")
    assert auth_client.get(f"/api/media/items/{track['id']}/thumb").status_code == 404
    # stored in the right workspace folders, recorded as workspace files, synced live
    assert any(e["action"] == "create" for e in syncs(events, "media"))
    files = syncs(events, "file")
    assert {f["data"]["category"] for f in files} >= {"images", "music"}
    assert any(f["data"]["path"].startswith("images/") for f in files)


def test_upload_clamav_infected_and_unreachable(auth_client, monkeypatch):
    from app.core.config import get_settings
    from app.services.clamav import ClamAVUnavailable, ScanResult
    from app.services.media import library

    monkeypatch.setattr(get_settings(), "CLAMAV_ENABLED", True)
    monkeypatch.setattr(get_settings(), "CLAMAV_FAIL_OPEN", False)

    class Infected:
        async def scan_bytes(self, data):
            return ScanResult(clean=False, signature="Eicar-Test-Signature")

    monkeypatch.setattr(library, "get_clamav", lambda: Infected())
    r = upload(auth_client, png_bytes(), "eicar.png")
    assert r.status_code == 422 and "Eicar-Test-Signature" in r.json()["detail"]

    class Down:
        async def scan_bytes(self, data):
            raise ClamAVUnavailable("connection refused")

    monkeypatch.setattr(library, "get_clamav", lambda: Down())
    r = upload(auth_client, png_bytes(), "photo.png")
    assert r.status_code == 503  # fail closed

    class Clean:
        async def scan_bytes(self, data):
            return ScanResult(clean=True)

    monkeypatch.setattr(library, "get_clamav", lambda: Clean())
    r = upload(auth_client, png_bytes(), "clean.png")
    assert r.status_code == 200
    from app.services.media import common

    row = asyncio.run(common.get_file(r.json()["file_id"]))
    assert row.scan_status == "clean" and row.origin == "upload"


def test_upload_size_cap(auth_client, monkeypatch):
    from app.core.config import get_settings
    from app.services.media import common

    monkeypatch.setattr(get_settings(), "MAX_UPLOAD_SIZE_MB", 0.01)
    monkeypatch.setattr(common, "IMAGE_UPLOAD_MAX_MB", 0.01)
    r = upload(auth_client, mp3_bytes(40000), "big.mp3")
    assert r.status_code == 413


# ------------------------------------------------------------------------------------------------ register / links
def test_register_workspace_file_and_youtube_link(auth_client):
    from app.services.media import common

    row = asyncio.run(common.store_bytes(png_bytes(), folder="images", stem="from-files", ext="png", mime="image/png",
                                         origin="upload"))
    h = api_headers(auth_client)
    assert auth_client.post("/api/media/items", json={"file_id": row.id}, headers=h).status_code == 422  # rights
    r = auth_client.post("/api/media/items", json={"file_id": row.id, "rights": True, "moods": ["calm"]},
                         headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["kind"] == "image" and r.json()["file_id"] == row.id
    again = auth_client.post("/api/media/items", json={"file_id": row.id, "rights": True},
                             headers=api_headers(auth_client))
    assert again.status_code == 409
    assert auth_client.post("/api/media/items", json={"file_id": 999999, "rights": True},
                            headers=api_headers(auth_client)).status_code == 404
    vid = {"video_id": "abcDEF12345", "title": "Calm piano", "channel": "Relax", "duration": "1:00:00"}
    r = auth_client.post("/api/media/items", json={"youtube": vid, "moods": ["calm"]}, headers=api_headers(auth_client))
    link = r.json()
    assert r.status_code == 200 and link["source"] == "youtube" and link["kind"] == "video"
    assert link["embed_url"] == "https://www.youtube-nocookie.com/embed/abcDEF12345"
    assert link["thumb"] == "/api/media/youtube/thumb/abcDEF12345"
    dup = auth_client.post("/api/media/items", json={"youtube": vid, "moods": ["sleep"]},
                           headers=api_headers(auth_client)).json()
    assert dup["id"] == link["id"] and set(dup["moods"]) == {"calm", "sleep"}  # deduplicated, moods merged
    bad = {"video_id": "../../etc", "title": "x"}
    assert auth_client.post("/api/media/items", json={"youtube": bad},
                            headers=api_headers(auth_client)).status_code == 422


# ------------------------------------------------------------------------------------------------ list / edit
def test_pagination_filters_and_edits(auth_client, events):
    tag = f"pg{uuid.uuid4().hex[:8]}"
    ids = [upload(auth_client, png_bytes(color=(i * 40, 10, 10)), f"p{i}.png", tags=tag,
                  moods="focus" if i % 2 else "dreamy").json()["id"] for i in range(5)]
    h = api_headers(auth_client)
    page1 = auth_client.get(f"/api/media/items?tag={tag}&limit=2", headers=h).json()
    assert len(page1["items"]) == 2 and page1["next_offset"] == 2 and page1["total"] == 5
    page3 = auth_client.get(f"/api/media/items?tag={tag}&limit=2&offset=4", headers=h).json()
    assert len(page3["items"]) == 1 and page3["next_offset"] is None
    assert [i["id"] for i in page1["items"]] == ids[::-1][:2]  # newest first
    dreamy = auth_client.get(f"/api/media/items?tag={tag}&mood=dreamy", headers=h).json()
    assert dreamy["total"] == 3 and all("dreamy" in i["moods"] for i in dreamy["items"])
    music_only = auth_client.get(f"/api/media/items?tag={tag}&kind=music", headers=h).json()
    assert music_only["total"] == 0
    # edit, favourite, search by title
    r = auth_client.patch(f"/api/media/items/{ids[0]}", json={"title": f"Golden {tag}", "favorite": True,
                                                               "moods": ["happy", "happy", "uplifting"]},
                          headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["favorite"] is True and r.json()["moods"] == ["happy", "uplifting"]
    favs = auth_client.get(f"/api/media/items?favorite=true&q=golden {tag}", headers=h).json()
    assert [i["id"] for i in favs["items"]] == [ids[0]]
    assert any(e["action"] == "update" and e["id"] == ids[0] for e in syncs(events, "media"))
    # play counter is synced separately (no list reload) and removal keeps the file
    assert auth_client.post(f"/api/media/items/{ids[1]}/play", json={}, headers=api_headers(auth_client)).json()[
        "plays"] == 1
    assert syncs(events, "media_stats")[-1]["id"] == ids[1]
    assert not any(e["action"] == "play" for e in syncs(events, "media"))
    r = auth_client.delete(f"/api/media/items/{ids[1]}", headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["file_kept"] is True
    assert auth_client.get(f"/api/media/items/{ids[1]}", headers=h).status_code == 404
    assert auth_client.delete(f"/api/media/items/{ids[1]}", headers=api_headers(auth_client)).status_code == 404
    assert any(e["action"] == "delete" and e["id"] == ids[1] for e in syncs(events, "media"))
    assert auth_client.get("/api/media/items?limit=500", headers=h).json()["limit"] == 100  # capped


def test_missing_or_deleted_file_is_404(auth_client):
    from app.services import workspace
    from app.services.media import common

    item = upload(auth_client, png_bytes(), "gone.png").json()
    row = asyncio.run(common.get_file(item["file_id"]))
    path = workspace.resolve(row.path)
    content = path.read_bytes()
    path.unlink()
    try:
        assert auth_client.get(f"/api/media/items/{item['id']}/file").status_code == 404
    finally:  # put it back: a missing file locks the app at the next start (integrity check)
        path.write_bytes(content)


# ------------------------------------------------------------------------------------------------ YouTube
YT_FIXTURE = r"""<html><head><title>calm music - YouTube</title></head><body><script nonce="x">
var ytInitialData = {"contents":{"twoColumnSearchResultsRenderer":{"primaryContents":
{"sectionListRenderer":{"contents":[
{"itemSectionRenderer":{"contents":[
{"videoRenderer":{"videoId":"AAAAAAAAAA1",
 "thumbnail":{"thumbnails":[{"url":"https://i.ytimg.com/vi/AAAAAAAAAA1/hq.jpg","width":360}]},
 "title":{"runs":[{"text":"Calming Piano Music \u0026 Rain \u2013 Relax \"Deeply\""}],
   "accessibility":{"accessibilityData":{"label":"Calming Piano"}}},
 "longBylineText":{"runs":[{"text":"Soothing Relaxation","navigationEndpoint":{"browseEndpoint":{"browseId":"UC1"}}}]},
 "lengthText":{"accessibility":{"accessibilityData":{"label":"3 hours, 1 minute"}},"simpleText":"3:01:02"},
 "viewCountText":{"simpleText":"12,345,678 views"}}},
{"adSlotRenderer":{"title":{"runs":[{"text":"An ad"}]}}},
{"videoRenderer":{"videoId":"BBBBBBBBBB2","thumbnail":{"thumbnails":[]},
 "title":{"runs":[{"text":"Scary horror ambience for nightmares"}]},
 "ownerText":{"runs":[{"text":"Dark Channel"}]},"lengthText":{"simpleText":"10:00"}}},
{"videoRenderer":{"videoId":"CCCCCCCCCC3","title":{"runs":[{"text":"24/7 lofi radio"}]},
 "badges":[{"metadataBadgeRenderer":{"style":"BADGE_STYLE_TYPE_LIVE_NOW","label":"LIVE"}}],
 "ownerText":{"runs":[{"text":"Lofi Girl"}]}}},
{"videoRenderer":{"videoId":"AAAAAAAAAA1","title":{"runs":[{"text":"duplicate"}]}}},
{"videoRenderer":{"videoId":"DDDDDDDDDD4",
 "title":{"accessibility":{"accessibilityData":{"label":"x"}},"simpleText":"Guided Breathing - 5 Minutes"},
 "longBylineText":{"runs":[{"text":"Breathe"}]},"lengthText":{"simpleText":"5:12"}}}
]}}]}}}}};</script></body></html>"""


def test_youtube_results_parsed_with_regex():
    from app.services.media import youtube

    results = youtube.parse_results(YT_FIXTURE, limit=10)
    assert [r["video_id"] for r in results] == ["AAAAAAAAAA1", "BBBBBBBBBB2", "CCCCCCCCCC3", "DDDDDDDDDD4"]
    first = results[0]
    assert first["title"] == 'Calming Piano Music & Rain – Relax "Deeply"'
    assert first["channel"] == "Soothing Relaxation" and first["duration"] == "3:01:02"
    assert first["views"] == "12,345,678 views" and first["live"] is False
    assert first["url"] == "https://www.youtube.com/watch?v=AAAAAAAAAA1"
    assert first["embed_url"] == "https://www.youtube-nocookie.com/embed/AAAAAAAAAA1"
    assert results[2]["live"] is True and results[3]["title"] == "Guided Breathing - 5 Minutes"
    careful = youtube.filter_sensitive(results, careful=True)
    assert "BBBBBBBBBB2" not in [r["video_id"] for r in careful]
    assert youtube.parse_results("<html>no data</html>") == []


def test_youtube_search_endpoint(auth_client, monkeypatch):
    from app.services.media import youtube

    fetched: list[str] = []

    async def fake_fetch(url):
        fetched.append(url)
        return YT_FIXTURE

    monkeypatch.setattr(youtube, "_fetch", fake_fetch)
    youtube._CACHE.clear()
    h = api_headers(auth_client)
    r = auth_client.get("/api/media/youtube/search?q=calm piano&limit=5", headers=h)
    assert r.status_code == 200
    body = r.json()
    ids = [v["video_id"] for v in body["items"]]
    assert "CCCCCCCCCC3" not in ids and ids[0] == "AAAAAAAAAA1"  # live streams skipped
    assert fetched[0].startswith("https://www.youtube.com/results?search_query=calm+piano")
    auth_client.get("/api/media/youtube/search?q=calm piano&limit=5", headers=h)
    assert len(fetched) == 1  # cached
    by_mood = auth_client.get("/api/media/youtube/search?mood=tense", headers=h).json()
    assert "calming" in by_mood["query"]
    assert auth_client.get("/api/media/youtube/search", headers=h).status_code == 400

    async def down(url):
        raise OSError("network down")

    monkeypatch.setattr(youtube, "_fetch", down)
    youtube._CACHE.clear()
    assert auth_client.get("/api/media/youtube/search?q=rain", headers=h).status_code == 502


def test_youtube_thumbnail_proxy_validates_ids(auth_client, monkeypatch):
    from app.services.media import youtube

    h = {"accept": "application/json"}
    assert auth_client.get("/api/media/youtube/thumb/not-an-id", headers=h).status_code == 404
    assert auth_client.get("/api/media/youtube/thumb/..%2F..%2Fsecret", headers=h).status_code == 404

    async def fake_thumb(video_id):
        assert youtube.VIDEO_ID_RE.match(video_id)
        return b"\xff\xd8\xff\xe0fakejpeg"

    monkeypatch.setattr(youtube, "thumbnail", fake_thumb)
    r = auth_client.get("/api/media/youtube/thumb/AAAAAAAAAA1", headers=h)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"


def test_youtube_fetch_uses_ssrf_safe_client(monkeypatch):
    """The search goes through safe_http (never a raw client), so SSRF rules apply."""
    from app.services import safe_http
    from app.services.media import youtube

    seen: dict[str, str] = {}

    async def fake_safe_get(url, **kw):
        seen["url"] = url
        return safe_http.SafeResponse(200, {"content-type": "text/html; charset=utf-8"}, YT_FIXTURE.encode(), url)

    monkeypatch.setattr(safe_http, "safe_get", fake_safe_get)
    youtube._CACHE.clear()
    results = asyncio.run(youtube.search("rain sounds", limit=2))
    assert seen["url"].startswith("https://www.youtube.com/results?") and len(results) == 2
