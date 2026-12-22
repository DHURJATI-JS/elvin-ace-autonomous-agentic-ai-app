"""YouTube search without an API key: the public results page is fetched through ``safe_http`` (SSRF-safe, size and
time capped) and parsed with regular expressions.

The page embeds its data as JSON (``ytInitialData``); every result is a ``"videoRenderer":{"videoId":"<11 chars>"``
object followed by its ``"title":{"runs":[{"text":...}]}``, ``"lengthText"`` and ``"ownerText"``. We cut the page
into one window per renderer and read those fields with regexes (JSON string escapes decoded with ``json.loads``).
Results become embeddable links (``youtube-nocookie.com/embed/<id>``); thumbnails are proxied through the app
(``/api/media/youtube/thumb/<id>``) so the strict CSP (img-src 'self') still holds and YouTube never sees the
browser.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from urllib.parse import urlencode

import regex as re

from app.core.config import get_settings
from app.services import safe_http
from app.services.media.common import youtube_urls

logger = logging.getLogger(__name__)

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_RENDERER = re.compile(r'"videoRenderer"\s*:\s*\{\s*"videoId"\s*:\s*"([A-Za-z0-9_-]{11})"')
_STR = r'"((?:[^"\\]|\\.){1,400})"'
_NEST = r"(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*?"  # skips sibling objects up to two levels deep
_TITLE_RUNS = re.compile(r'"title"\s*:\s*\{\s*"runs"\s*:\s*\[\s*\{\s*"text"\s*:\s*' + _STR)
_TITLE_SIMPLE = re.compile(r'"title"\s*:\s*\{' + _NEST + r'"simpleText"\s*:\s*' + _STR)
_LENGTH = re.compile(r'"lengthText"\s*:\s*\{' + _NEST + r'"simpleText"\s*:\s*"([0-9:]{1,9})"')
_OWNER = re.compile(r'"(?:ownerText|longBylineText|shortBylineText)"\s*:\s*\{\s*"runs"\s*:\s*\[\s*\{\s*"text"'
                    r'\s*:\s*' + _STR)
_VIEWS = re.compile(r'"viewCountText"\s*:\s*\{\s*"simpleText"\s*:\s*' + _STR)
_LIVE = re.compile(r'BADGE_STYLE_TYPE_LIVE_NOW|"style"\s*:\s*"LIVE"')
# Fallback for page variants without videoRenderer objects: any watch link with a title nearby.
_GENERIC = re.compile(r'"url"\s*:\s*"/watch\?v=([A-Za-z0-9_-]{11})')
#: Words that should not be offered to someone who shared PTSD / anxiety / panic (careful content filter).
SENSITIVE_BLOCK = re.compile(r"\b(?:horror|scary|terror\w*|war|battle|gun\w*|shoot\w*|explosion\w*|siren\w*|"
                             r"scream\w*|violent|violence|creepy|haunted|jump ?scare|thunder\w*|storm\w*|"
                             r"intense|aggressive|nightmare\w*|trauma\w*|disturbing|graphic)\b", re.I)
CACHE_TTL_S = 600
_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
HEADERS = {"Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-US,en;q=0.9",
           # skip the EU consent interstitial (it has no results)
           "Cookie": "CONSENT=YES+cb.20240101-00-p0.en+FX+000; SOCS=CAI"}


class YouTubeError(RuntimeError):
    pass


def _decode(raw: str) -> str:
    try:
        return " ".join(json.loads(f'"{raw}"').split())
    except ValueError:
        return " ".join(raw.replace('\\"', '"').split())


def parse_results(html: str, limit: int = 10) -> list[dict[str, Any]]:
    """Videos from a YouTube results page: [{"video_id", "title", "channel", "duration", "views", ...urls}]."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    starts = [(m.start(), m.group(1)) for m in _RENDERER.finditer(html or "")]
    for index, (pos, video_id) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(html)
        window = html[pos:min(end, pos + 12000)]
        if video_id in seen:
            continue
        title_m = _TITLE_RUNS.search(window) or _TITLE_SIMPLE.search(window)
        if not title_m:
            continue
        title = _decode(title_m.group(1))
        if not title:
            continue
        seen.add(video_id)
        length = _LENGTH.search(window)
        owner = _OWNER.search(window)
        views = _VIEWS.search(window)
        out.append({"video_id": video_id, "title": title[:200],
                    "channel": _decode(owner.group(1))[:120] if owner else "",
                    "duration": length.group(1) if length else "",
                    "views": _decode(views.group(1))[:40] if views else "",
                    "live": bool(_LIVE.search(window)) and not length,
                    **youtube_urls(video_id)})
        if len(out) >= limit:
            return out
    if out:
        return out
    for m in _GENERIC.finditer(html or ""):  # fallback page layout
        video_id = m.group(1)
        if video_id in seen:
            continue
        window = html[max(0, m.start() - 3000):m.start() + 3000]
        title_m = _TITLE_RUNS.search(window) or _TITLE_SIMPLE.search(window)
        if not title_m:
            continue
        seen.add(video_id)
        out.append({"video_id": video_id, "title": _decode(title_m.group(1))[:200], "channel": "", "duration": "",
                    "views": "", "live": False, **youtube_urls(video_id)})
        if len(out) >= limit:
            break
    return out


def filter_sensitive(results: list[dict[str, Any]], careful: bool) -> list[dict[str, Any]]:
    if not careful:
        return results
    return [r for r in results if not SENSITIVE_BLOCK.search(f"{r.get('title', '')} {r.get('channel', '')}")]


async def _fetch(url: str) -> str:
    resp = await safe_http.safe_get(url, headers=HEADERS, timeout=15.0, max_bytes=8 * 1024 * 1024)
    if resp.status_code != 200:
        raise YouTubeError(f"YouTube answered HTTP {resp.status_code}")
    return resp.text


async def search(query: str, *, limit: int = 6, careful: bool = False) -> list[dict[str, Any]]:
    """Search YouTube (videos only, live streams skipped). Raises YouTubeError when YouTube cannot be reached."""
    q = " ".join((query or "").split())[:120]
    if not q:
        return []
    key = f"{q.lower()}|{careful}"
    cached = _CACHE.get(key)
    if cached and time.monotonic() - cached[0] < CACHE_TTL_S:
        return cached[1][:limit]
    url = "https://www.youtube.com/results?" + urlencode({"search_query": q, "sp": "EgIQAQ==", "hl": "en"})
    try:
        html = await _fetch(url)
    except safe_http.UnsafeURL as exc:
        raise YouTubeError(f"YouTube is not reachable ({exc})") from exc
    except Exception as exc:  # httpx errors, timeouts
        raise YouTubeError(f"YouTube is not reachable ({exc.__class__.__name__})") from exc
    results = [r for r in parse_results(html, limit=limit * 3) if not r["live"]]
    results = filter_sensitive(results, careful)
    _CACHE[key] = (time.monotonic(), results)
    if len(_CACHE) > 200:
        for stale in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:100]:
            _CACHE.pop(stale, None)
    return results[:limit]


def _thumb_dir() -> Any:
    return get_settings().DATA_DIR / "cache" / "yt-thumbs"


async def thumbnail(video_id: str) -> bytes:
    """The video's medium thumbnail (cached on disk). Raises YouTubeError / ValueError."""
    if not VIDEO_ID_RE.match(video_id or ""):
        raise ValueError("invalid video id")
    target = _thumb_dir() / f"{video_id}.jpg"
    if target.is_file():
        return await asyncio.to_thread(target.read_bytes)
    try:
        resp = await safe_http.safe_get(f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg", timeout=10.0,
                                        max_bytes=512 * 1024)
    except Exception as exc:
        raise YouTubeError(f"thumbnail not reachable ({exc.__class__.__name__})") from exc
    if resp.status_code != 200 or not resp.content.startswith(b"\xff\xd8\xff"):
        raise YouTubeError("no thumbnail")
    target.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(target.write_bytes, resp.content)
    return resp.content
