"""Previews under a finished reply: a card for each web page it links to, a player for each video.

* **Which links** (:func:`links_of`): the ones in the text, in reading order, once each, never in code - but not the
  pages the Sources row lists already. YouTube, Vimeo and Dailymotion links are players (also a video the answer cites
  as a source, and the ones its tools found when the text names none), as are direct .mp4 / .webm files whose host
  hands out parts of a file. At most ``LIMIT_LINK_PREVIEWS_PER_MESSAGE``; the rest stay plain links.
* **How**: this server reads the page once and keeps the result (``link_previews`` table, encrypted). The browser only
  talks to this server until the user presses play. Every request goes through ``safe_http`` (public addresses only,
  checked again on each redirect) with a short timeout and a size cap, without cookies, referrer or anything about the
  user. A page that refuses automated access (401, 403, 429, a challenge page) gets no preview.
* **What is read without a click** (:func:`_background`): an address can carry data, and a mail or page that tricks the
  model could make it write one ("https://evil.example/?d=<what it knows>"). So a page is read on its own only when a
  tool or the user gave exactly this address in the chat, or when the chat holds no text from outside and the address
  has no query. Any other link waits for the user's click (``kind: "ask"``). Tracking parameters are never sent, and
  video sites only ever get the video's id.

Titles, descriptions and pictures come from the web: plain text for the page, and pictures are drawn again (WebP).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import io
import json
import logging
import warnings
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit
from weakref import WeakKeyDictionary

import httpx
import regex
from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.core.config import get_settings
from app.core.crypto import CryptoError, decrypt_bytes, encrypt_bytes
from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.chat import Message
from app.models.link_models import LinkPreview
from app.services import safe_http
from app.services.browser import blockpage
from app.services.web_sources import clean_text, clean_url, domain_of, url_key
from app.services.web_sources import public as public_sources

__all__ = ["NoPreview", "Video", "content_disposition", "for_reply", "key_of", "links_in", "links_of", "load_one",
           "metadata", "named_pages", "parse_video", "picture", "previewable", "read_file", "small_picture",
           "switched_on", "video_file"]

logger = logging.getLogger(__name__)

SETTING = "chat.link_previews"

MB = 1024 * 1024
PAGE_TIMEOUT_S = 8.0  # the whole request, redirects included
PAGE_BYTES = 4 * MB  # a longer page gets no preview; its details are looked for in the first HEAD_BYTES
HEAD_BYTES = 768 * 1024
TITLE_CHARS, TEXT_CHARS, SITE_CHARS = 160, 240, 60
#: How long a result is kept: what a page says, that it gives no preview, and that it could not be reached.
FOUND_FOR, NOTHING_FOR, TROUBLE_FOR = timedelta(days=7), timedelta(hours=6), timedelta(minutes=5)
IMAGE_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "AVIF")
IMAGE_SIDE, IMAGE_MIN_SIDE, IMAGE_MAX_PIXELS = 720, 40, 40_000_000
IMAGE_PURPOSE = "link_previews.image"
PROBE_BYTES, FIRST_PART, PART_BYTES = 64 * 1024, 512 * 1024, 4 * MB
MAX_START_S = 48 * 3600
#: Messages of the chat looked at to tell who gave an address; a longer chat counts as holding text from outside, and so
#: does a chat with a message of the user this long (a pasted mail or article).
MESSAGES_READ, PASTED_CHARS = 200, 600


class NoPreview(Exception):
    """This link stays a plain link; it may be asked again after ``again``."""

    def __init__(self, why: str, *, again: timedelta = NOTHING_FOR) -> None:
        super().__init__(why)
        self.again = again


# ------------------------------------------------------------------------------------------------ video addresses
@dataclass(frozen=True)
class Video:
    site: str  # "youtube" | "vimeo" | "dailymotion"
    id: str
    start: int = 0  # seconds
    tall: bool = False  # a YouTube short (9:16)
    token: str = ""  # the hash in the address of an unlisted Vimeo video

    @property
    def page(self) -> str:
        """The video's own page: what its site is asked about (nothing else of the link is passed on)."""
        if self.site == "youtube":
            return f"https://www.youtube.com/{'shorts/' if self.tall else 'watch?v='}{self.id}"
        if self.site == "vimeo":
            return f"https://vimeo.com/{self.id}" + (f"/{self.token}" if self.token else "")
        return f"https://www.dailymotion.com/video/{self.id}"

    @property
    def embed(self) -> str:
        """The site's official player. It starts at once: it is only loaded when the user presses play. Its host must
        be one of ``security_headers.VIDEO_PLAYERS`` (the content security policy of the pages)."""
        if self.site == "youtube":
            query = {"autoplay": 1, "playsinline": 1, "rel": 0, **({"start": self.start} if self.start else {})}
            return f"https://www.youtube-nocookie.com/embed/{self.id}?{urlencode(query)}"
        if self.site == "vimeo":  # the hash of an unlisted video comes first; dnt = do not track
            query = {**({"h": self.token} if self.token else {}), "autoplay": 1, "dnt": 1}
            start = f"#t={self.start}s" if self.start else ""
            return f"https://player.vimeo.com/video/{self.id}?{urlencode(query)}{start}"
        query = {"video": self.id, "autoplay": "true", **({"startTime": self.start} if self.start else {})}
        return f"https://geo.dailymotion.com/player.html?{urlencode(query)}"


SITE_NAMES = {"youtube": "YouTube", "vimeo": "Vimeo", "dailymotion": "Dailymotion"}
#: Where each site tells the title, author and picture of a video (its public oEmbed address).
OEMBED = {"youtube": "https://www.youtube.com/oembed", "vimeo": "https://vimeo.com/api/oembed.json",
          "dailymotion": "https://www.dailymotion.com/services/oembed"}
_YOUTUBE_ID = regex.compile(r"[A-Za-z0-9_-]{11}")
_NOT_A_VIDEO = frozenset({"videoseries", "live_stream"})  # /embed/videoseries?list=... has 11 letters too
_VIMEO_PATH = regex.compile(r"/(?:video/|channels/[\w-]+/|groups/[\w-]+/videos/|(?:album|showcase)/\d+/video/|"
                            r"ondemand/[\w-]+/|manage/videos/)?(?P<id>\d{1,12})(?:/(?P<token>[0-9a-f]{6,20}))?/?")
_VIMEO_TOKEN = regex.compile(r"[0-9a-f]{6,20}")
_DAILYMOTION_PATH = regex.compile(r"/(?:[a-z]{2}/)?(?:embed/)?video/(?P<id>[A-Za-z0-9]{4,20})(?:_[^/]*)?/?")
_DAILYMOTION_ID = regex.compile(r"[A-Za-z0-9]{4,20}")


def seconds(value: Any) -> int:
    """``90``, ``90s``, ``1m30s``, ``1h2m3s`` or ``1:30`` as seconds (0: from the start)."""
    text = str(value or "").strip().lower()
    if m := regex.fullmatch(r"(\d{1,6})(?:\.\d+)?s?", text):
        total = int(m[1])
    elif text and (m := regex.fullmatch(r"(?:(\d{1,3})h)?(?:(\d{1,4})m)?(?:(\d{1,6})s)?", text)):
        total = int(m[1] or 0) * 3600 + int(m[2] or 0) * 60 + int(m[3] or 0)
    elif m := regex.fullmatch(r"(?:(\d{1,2}):)?(\d{1,3}):(\d{2})", text):
        total = int(m[1] or 0) * 3600 + int(m[2]) * 60 + int(m[3])
    else:
        return 0
    return total if total <= MAX_START_S else 0


def parse_video(url: str) -> Video | None:
    """The video a link points at: every common form of YouTube (watch, youtu.be, shorts, live, embed, mobile, music),
    Vimeo (channels, groups, albums, unlisted, player) and Dailymotion (video, dai.ly, player) links."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".").removeprefix("www.")
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    query = dict(reversed(parse_qsl(parts.query)))  # the first of a doubled parameter counts
    start = next((s for s in (seconds(query.get(k)) for k in ("t", "start", "time_continue", "startTime")) if s), 0)
    start = start or seconds(dict(parse_qsl(parts.fragment)).get("t"))
    path = [unquote(p) for p in parts.path.split("/") if p]

    if host in ("youtu.be", "youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com"):
        kind = "youtu.be" if host == "youtu.be" else (path[0].lower() if path else "")
        if kind == "youtu.be":
            found = path[0] if path else ""
        elif kind == "watch":
            found = query.get("v") or (path[1] if len(path) > 1 else "")
        elif kind in ("shorts", "live", "embed", "v", "e") and len(path) > 1:
            found = path[1]
        else:
            return None
        if not _YOUTUBE_ID.fullmatch(found) or found in _NOT_A_VIDEO:
            return None
        return Video("youtube", found, start, tall=kind == "shorts")
    if host in ("vimeo.com", "player.vimeo.com"):
        m = _VIMEO_PATH.fullmatch(parts.path)
        if m is None or (host == "player.vimeo.com" and not parts.path.startswith("/video/")):
            return None
        token = m["token"] or query.get("h") or ""
        return Video("vimeo", m["id"], start, token=token if _VIMEO_TOKEN.fullmatch(token) else "")
    if host in ("dailymotion.com", "m.dailymotion.com", "geo.dailymotion.com", "dai.ly"):
        if host == "dai.ly":
            found = path[0] if len(path) == 1 else ""
        elif host == "geo.dailymotion.com":
            found = query.get("video", "") if regex.fullmatch(r"/player(?:/\w+)?\.html", parts.path) else ""
        else:
            m = _DAILYMOTION_PATH.fullmatch(parts.path)
            found = m["id"] if m else ""
        return Video("dailymotion", found, start) if _DAILYMOTION_ID.fullmatch(found) else None
    return None


# ------------------------------------------------------------------------------------------------ which links
_CODE = regex.compile(r"(?ms)^[ \t]*(?P<f>`{3,}|~{3,}).*?(?:^[ \t]*(?P=f)[`~]*[ \t]*$|\Z)|`[^`\n]+`")
_URL_CHAR = r"[^\s()<>\"\[\]|`]"
_URL = regex.compile(rf"https?://(?:{_URL_CHAR}|\({_URL_CHAR}*\)){{3,2000}}", regex.I)
_CITED = regex.compile(r"\[(\d{1,2})\](?!\()")
_TRACKING = regex.compile(r"(?:utm_\w+|gclid|fbclid|msclkid|igshid|mc_[ce]id|ref_src)(?:=.*)?", regex.I)
#: Addresses that end like this are files, not pages. (Anything else that turns out to be no web page gets no card.)
_FILES = frozenset({
    "7z", "aac", "apk", "avi", "avif", "bmp", "bz2", "csv", "deb", "dmg", "doc", "docm", "docx", "epub", "exe",
    "flac", "gif", "gz", "heic", "ico", "ics", "iso", "jar", "jpeg", "jpg", "m4a", "m4v", "mkv", "mobi", "mov",
    "mp3", "mpeg", "mpg", "msi", "odp", "ods", "odt", "ogg", "ogv", "pdf", "pkg", "png", "pps", "ppsx", "ppt",
    "pptx", "psd", "rar", "rpm", "rtf", "svg", "tar", "tgz", "tif", "tiff", "torrent", "tsv", "vcf", "wav", "webp",
    "whl", "wma", "wmv", "xls", "xlsm", "xlsx", "xz", "zip"})
_VIDEO_FILES = frozenset({"mp4", "webm"})


def _ending(url: str) -> str:
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


async def switched_on(db: AsyncSession) -> bool:
    """Settings -> Links and videos (and the limit: 0 = no previews)."""
    from app.services.settings_store import get_setting

    return bool(await get_setting(db, SETTING, True)) and LIMITS["link_previews_per_message"] > 0


def links_in(text: Any) -> list[str]:
    """The web addresses in a message, in order, as the chat turns them into links (never in code)."""
    found = (clean_url(m.group(0).rstrip(".,;:!?'*_~")) for m in _URL.finditer(_CODE.sub(" ", str(text or ""))))
    return [url for url in dict.fromkeys(found) if url]


#: "docs.python.org/3/library/json.html" in a sentence: an address without https:// - no mail address, no "ASP.NET"
_NAMED = regex.compile(r"(?<![\w@./:-])(?!(?:asp|vb|ado|ml)\.net\b)(?:[a-z0-9][a-z0-9-]{0,40}\.){1,4}"
                       r"(?:com|org|net|edu|gov|int|info|io|dev|app|ai|wiki|news|uk|de|fr|es|it|in|eu|us|ca|au|jp|ch|at|"
                       r"nl|be|pt|se|no|dk|fi|pl|br|lk|nz|ie)\b(?![@-])(?:/[^\s<>\"')\]]*)?", regex.I)


def named_pages(text: Any) -> list[str]:
    """The pages a request names, as full addresses: its links, and addresses written without ``https://``."""
    bare = (f"https://{m.group(0).rstrip('.,;:!?')}" for m in _NAMED.finditer(_CODE.sub(" ", str(text or ""))))
    return [url for url in dict.fromkeys([*links_in(text), *(clean_url(url) for url in bare)]) if url]


def address(url: str) -> str:
    """What is asked for at a link's site: the link without its fragment and its tracking parameters."""
    parts = urlsplit(url)
    query = "&".join(part for part in parts.query.split("&") if part and not _TRACKING.fullmatch(part))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _same(url: str) -> str:
    """What makes two links the same preview."""
    video = parse_video(url)
    return f"{video.site}:{video.id}:{video.token}" if video else url_key(url)


def _link_artifacts(meta: dict[str, Any]) -> list[str]:
    artifacts = meta.get("artifacts")
    urls = (clean_url(a.get("url")) for a in (artifacts if isinstance(artifacts, list) else [])
            if isinstance(a, dict) and a.get("type") == "link")
    return [url for url in urls if url]


def links_of(text: str, meta: dict[str, Any]) -> list[str]:
    """The links of a reply that may get a preview, once each and in order (see the module docstring)."""
    sources = public_sources(meta.get("sources"))
    listed = {_same(s["url"]) for s in sources}
    found: dict[str, str] = {}
    for url in links_in(text):
        if parse_video(url) or _same(url) not in listed:
            found.setdefault(_same(url), url)
    cited = {int(n) for n in _CITED.findall(_CODE.sub(" ", text or ""))}
    for source in sources:  # the answer cites a video by its number: that video is what was asked for
        if source["n"] in cited and parse_video(source["url"]):
            found.setdefault(_same(source["url"]), source["url"])
    if not any(parse_video(url) for url in found.values()):
        for url in _link_artifacts(meta):  # "show me a video about ...": found by a tool, not repeated in the text
            if parse_video(url):
                found.setdefault(_same(url), url)
    return list(found.values())


def previewable(url: str) -> bool:
    """A page or video on the public web: not a file, not this app, not a name or address on the local network."""
    from app.services.browser.extension_bridge import is_app_origin

    try:
        _scheme, host, _port = safe_http.check_url_syntax(url)
    except safe_http.UnsafeURL:
        return False
    try:
        if not safe_http.ip_is_public(ip_address(host.strip("[]"))):
            return False
    except ValueError:  # a name: one without a dot is on the local network
        if "." not in host:
            return False
    return _ending(url) not in _FILES and not is_app_origin(url)


async def _background(db: AsyncSession, msg: Message) -> tuple[set[str], bool]:
    """``(addresses the user or a tool gave in this chat so far, does the chat hold text from outside)``."""
    from app.skills.tools import FLOWS

    rows = (await db.execute(select(Message.role, Message.content, Message.meta)
                             .where(Message.chat_id == msg.chat_id, Message.id <= msg.id)
                             .order_by(Message.id.desc()).limit(MESSAGES_READ + 1))).all()
    given: set[str] = set()
    outside = len(rows) > MESSAGES_READ
    for role, content, saved in rows:
        meta = saved if isinstance(saved, dict) else {}
        if role == "user":
            given.update(address(url) for url in links_in(content))
            outside = outside or len(content or "") > PASTED_CHARS or any(
                meta.get(k) for k in ("attachments", "folders", "images", "image_file_ids", "page"))
            continue
        given.update(address(s["url"]) for s in public_sources(meta.get("sources")))
        given.update(address(url) for url in _link_artifacts(meta))
        tools = meta["tools"] if isinstance(meta.get("tools"), list) else []
        # a tool whose result holds more than its own arguments (or that nothing is known about) brings in other text
        outside = outside or bool(meta.get("skill")) or any(
            str(name) not in FLOWS or FLOWS[str(name)].source is not None for name in tools)
    return given, outside


# ------------------------------------------------------------------------------------------------ reading the web
async def _fetch(url: str, accept: str, *, max_bytes: int, timeout: float = PAGE_TIMEOUT_S,
                 headers: dict[str, str] | None = None) -> safe_http.SafeResponse:
    """One request through the SSRF guard: no cookies, no referrer, nothing about the user. Raises NoPreview."""
    try:
        async with asyncio.timeout(timeout):
            return await safe_http.safe_get(url, headers={"Accept": accept, **(headers or {})}, timeout=timeout,
                                            max_bytes=max_bytes)
    except safe_http.UnsafeURL as exc:  # a private address, a blocked port, an answer over the size cap ...
        again = TROUBLE_FOR if str(exc).startswith("cannot resolve") else NOTHING_FOR
        raise NoPreview(str(exc), again=again) from exc
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, OSError, ValueError) as exc:
        raise NoPreview(type(exc).__name__, again=TROUBLE_FOR) from exc


def metadata(page: bytes, url: str, charset: str = "") -> dict[str, str]:
    """``{"title", "site", "text", "image"}`` of a web page: its Open Graph tags, else its Twitter tags, else plain
    HTML. Everything is one line of plain text; the picture's address is absolute http(s), or empty."""
    import lxml.html
    from lxml import etree

    head = page[:HEAD_BYTES]
    if not charset and (m := regex.search(rb"<meta[^>]{0,200}?charset\s*=\s*[\"']?\s*([\w-]{2,30})", head[:4096],
                                          regex.I)):
        charset = m[1].decode("ascii", "replace")
    try:
        text = head.decode(charset or "utf-8", errors="replace")
    except LookupError:
        text = head.decode("utf-8", errors="replace")
    data = {"title": "", "site": domain_of(url), "text": "", "image": ""}
    try:
        doc = lxml.html.document_fromstring(text.encode("utf-8", "replace"),
                                            parser=lxml.html.HTMLParser(encoding="utf-8"))
    except (etree.LxmlError, ValueError):
        return data
    tags: dict[str, str] = {}
    for tag in doc.iter("meta"):
        name = (tag.get("property") or tag.get("name") or "").strip().lower()
        if name and (tag.get("content") or "").strip():
            tags.setdefault(name, tag.get("content"))

    def first(limit: int, *names: str) -> str:
        return next((value for name in names if (value := clean_text(tags.get(name), limit))), "")

    image = next((tags[name] for name in ("og:image:secure_url", "og:image", "og:image:url", "twitter:image",
                                          "twitter:image:src") if name in tags), "")
    if not image:
        image = next((link.get("href") or "" for link in doc.iter("link")
                      if (link.get("rel") or "").lower() == "image_src"), "")
    data["title"] = first(TITLE_CHARS, "og:title", "twitter:title") or clean_text(doc.findtext(".//title"), TITLE_CHARS)
    data["site"] = first(SITE_CHARS, "og:site_name", "application-name") or data["site"]
    data["text"] = first(TEXT_CHARS, "og:description", "twitter:description", "description")
    if image:
        with contextlib.suppress(ValueError):  # "http://[..." is no address
            data["image"] = clean_url(urljoin(url, image.strip())) or ""
    return data


async def _read_page(url: str) -> dict[str, Any]:
    resp = await _fetch(url, "text/html,application/xhtml+xml", max_bytes=PAGE_BYTES)
    kind = resp.headers.get("content-type", "").lower()
    if resp.status_code >= 400:
        raise NoPreview(f"HTTP {resp.status_code}", again=TROUBLE_FOR if resp.status_code >= 500 else NOTHING_FOR)
    if "html" not in kind:
        raise NoPreview("not a web page")
    charset = regex.search(r"charset=[\"']?([\w-]+)", kind)
    data = await asyncio.to_thread(metadata, resp.content, resp.url, charset[1] if charset else "")
    data["domain"] = domain_of(resp.url)  # always shown: the page can give itself any name
    if blockpage.detect(resp.url, status=resp.status_code, title=data["title"]):
        raise NoPreview("the site refuses automated access")
    if not data["title"]:
        raise NoPreview("the page has no title")
    return {"kind": "page", **data}


async def _refused(video: Video) -> bool:
    """Does the site refuse its player to this network? (Dailymotion answers "Forbidden" in some regions.)"""
    try:
        resp = await _fetch(video.embed, "text/html", max_bytes=PAGE_BYTES)
    except NoPreview:
        return False
    return resp.status_code in (401, 403, 451)


async def _read_video(video: Video) -> tuple[dict[str, Any], timedelta]:
    """Title, author and picture of a video, from its site's public oEmbed address."""
    data: dict[str, Any] = {"kind": "player", "site": SITE_NAMES[video.site], "title": "", "author": "", "image": "",
                            "tall": video.tall}
    try:
        ask = urlencode({"url": video.page, "format": "json", "maxwidth": 960})  # the width of the picture, too
        resp = await _fetch(f"{OEMBED[video.site]}?{ask}", "application/json", max_bytes=MB // 4)
    except NoPreview as why:
        return data, why.again  # it can still be played, only its title is missing for now
    if resp.status_code in (400, 404, 410):
        raise NoPreview("there is no such video")
    if resp.status_code in (401, 403):  # its owner does not let other sites play it: an ordinary card
        return await _read_page(video.page), FOUND_FOR
    try:
        facts = json.loads(resp.content) if resp.status_code == 200 else None
    except ValueError:
        facts = None
    if not isinstance(facts, dict):
        return data, TROUBLE_FOR
    width, height = facts.get("width"), facts.get("height")
    if isinstance(width, int) and isinstance(height, int):
        data["tall"] = video.tall or height > width > 0
    data.update(title=clean_text(facts.get("title"), TITLE_CHARS), image=clean_url(facts.get("thumbnail_url")) or "",
                author=clean_text(facts.get("author_name"), SITE_CHARS))
    if video.site == "dailymotion" and await _refused(video):  # a card that leads to its page, not a refused frame
        return {**data, "kind": "page", "domain": domain_of(video.page), "text": data["author"]}, NOTHING_FOR
    return data, FOUND_FOR


# ------------------------------------------------------------------------------------------------ direct video files
async def _part(url: str, start: int, end: int) -> tuple[bytes, int]:
    """``(the bytes start..end of a file, its full size)``. Raises NoPreview when its host does not hand out parts."""
    resp = await _fetch(url, "video/*", max_bytes=end - start + 1, timeout=20.0,
                        headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"})
    m = regex.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", resp.headers.get("content-range", "").strip())
    if resp.status_code != 206 or m is None or not resp.content or int(m[1]) != start \
            or len(resp.content) != int(m[2]) - start + 1:
        raise NoPreview(f"its host does not hand out parts of the file (HTTP {resp.status_code})")
    return resp.content, int(m[3])


def _video_type(data: bytes) -> str | None:
    """mp4 or WebM by content (the name and the host's own type can say anything)."""
    if data[4:8] == b"ftyp":
        return "video/mp4"
    return "video/webm" if data.startswith(b"\x1aE\xdf\xa3") and b"webm" in data[:128] else None


async def _read_file(url: str) -> dict[str, Any]:
    start, size = await _part(url, 0, PROBE_BYTES - 1)
    mime = _video_type(start)
    if mime is None:
        raise NoPreview("not an mp4 or WebM video")
    if size > LIMITS["link_preview_video_mb"] * MB:
        raise NoPreview("the video is too large")
    name = regex.sub(r"[\\/:*?\"<>|]+", "_", clean_text(unquote(urlsplit(url).path.rsplit("/", 1)[-1]), 120))
    return {"kind": "file", "title": name, "site": domain_of(url), "size": size, "mime": mime}


async def video_file(key: str) -> dict[str, Any] | None:
    """``{"url", "size", "mime", "title"}`` of a direct video that was previewed (None: there is none)."""
    async with get_sessionmaker()() as db:
        row = await db.get(LinkPreview, key)
        if row is None or (row.data or {}).get("kind") != "file":
            return None
        return {**row.data, "url": row.url}


async def read_file(url: str, start: int, end: int, size: int) -> AsyncIterator[bytes]:
    """The bytes ``start..end`` of a direct video, part by part: each one is a guarded request of its own."""
    at, step = start, FIRST_PART  # a small first part: playing starts quickly
    while at <= end:
        data, now = await _part(url, at, min(at + step, end + 1) - 1)
        if now != size:
            raise NoPreview("the file changed")
        yield data
        at, step = at + len(data), PART_BYTES


# ------------------------------------------------------------------------------------------------ pictures
def small_picture(data: bytes) -> bytes:
    """``data`` drawn again as a small WebP. Only real pictures get through (told by their content), within the pixel
    limit, and only their pixels are kept. Raises NoPreview."""
    from PIL import Image, ImageOps

    Image.init()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(data), formats=[f for f in IMAGE_FORMATS if f in Image.OPEN])
            if img.width * img.height > IMAGE_MAX_PIXELS or min(img.size) < IMAGE_MIN_SIDE:
                raise NoPreview("the picture is too large or too small")
            img.draft("RGB", (IMAGE_SIDE, IMAGE_SIDE))
            img = ImageOps.exif_transpose(img)
            img.thumbnail((IMAGE_SIDE, IMAGE_SIDE))
            clear = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
            out = io.BytesIO()
            img.convert("RGBA" if clear else "RGB").save(out, "WEBP", quality=80)
    except NoPreview:
        raise
    except Exception as exc:  # Pillow raises many kinds of errors on broken or hostile files
        raise NoPreview(f"not a picture ({type(exc).__name__})") from exc
    return out.getvalue()


async def _read_picture(address: str) -> bytes:
    resp = await _fetch(address, "image/avif,image/webp,image/*", timeout=12.0,
                        max_bytes=max(1, LIMITS["link_preview_image_mb"]) * MB)
    kind = resp.headers.get("content-type", "").lower()
    if resp.status_code != 200 or not kind.startswith(("image/", "application/octet-stream", "binary/")):
        raise NoPreview(f"no picture (HTTP {resp.status_code}, {kind[:40] or 'no type'})",
                        again=TROUBLE_FOR if resp.status_code >= 500 else NOTHING_FOR)
    return await asyncio.to_thread(small_picture, resp.content)


async def picture(key: str) -> bytes | None:
    """The preview's picture as WebP, fetched and checked the first time it is shown (None: it has none)."""
    async with get_sessionmaker()() as db:
        row = (await db.execute(select(LinkPreview).options(undefer(LinkPreview.image))
                                .where(LinkPreview.key == key))).scalar_one_or_none()
        if row is None:
            return None
        address = (row.data or {}).get("image")
        if row.image:
            try:
                return decrypt_bytes(row.image, IMAGE_PURPOSE)
            except CryptoError:
                logger.warning("a saved preview picture cannot be read: it is fetched again")
    if not address:
        return None
    data: bytes | None = None
    try:
        data = await _read_picture(address)
    except NoPreview as why:
        logger.debug("no preview picture from %s: %s", domain_of(address), why)
        if why.again != NOTHING_FOR:
            return None  # tried again when it is shown the next time
    async with _one_writer(), get_sessionmaker()() as db:
        row = await db.get(LinkPreview, key)
        if row is not None and (row.data or {}).get("image") == address:
            if data is None:
                row.data = {**row.data, "image": ""}  # not offered again
            else:
                row.image = encrypt_bytes(data, IMAGE_PURPOSE)
            await db.commit()
    return data


# ------------------------------------------------------------------------------------------------ the saved results
_running: dict[str, asyncio.Task[dict[str, Any]]] = {}
_saving: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


def _one_writer() -> asyncio.Lock:
    """The previews and pictures of a reply arrive together; they are saved one after another."""
    return _saving.setdefault(asyncio.get_running_loop(), asyncio.Lock())


def key_of(url: str) -> str:
    """The name of a link's preview: a keyed hash, so a saved row does not give the address away."""
    secret = hashlib.sha256(b"elvin-ace/link-previews/v1|" + get_settings().secret_key.encode("utf-8")).digest()
    return hmac.new(secret, _same(url).encode("utf-8"), hashlib.sha256).hexdigest()[:40]


def _fresh(row: LinkPreview) -> bool:
    until = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=UTC)  # SQLite has no zones
    return until > datetime.now(UTC)


async def _store(key: str, url: str, data: dict[str, Any], keep: timedelta) -> dict[str, Any]:
    until = datetime.now(UTC) + keep
    async with _one_writer(), get_sessionmaker()() as db:
        row = await db.get(LinkPreview, key)
        if row is None:
            db.add(LinkPreview(key=key, url=url, data=data, expires_at=until))
            cap = max(1, LIMITS["link_previews_cached"])
            if int((await db.execute(select(func.count()).select_from(LinkPreview))).scalar_one()) > cap:
                oldest = (await db.execute(select(LinkPreview.key).where(LinkPreview.key != key)
                                           .order_by(LinkPreview.updated_at.desc()).offset(cap - 1))).scalars()
                await db.execute(delete(LinkPreview).where(LinkPreview.key.in_(list(oldest))))
        else:
            if not data and keep == TROUBLE_FOR and row.data:
                data = row.data  # what was read before is still the best there is
            elif data.get("image") != (row.data or {}).get("image"):
                row.image = None
            row.url, row.data, row.expires_at = url, data, until
        await db.commit()
    return data


async def _make(key: str, link: str) -> dict[str, Any]:
    url, video, keep = address(link), parse_video(link), FOUND_FOR
    data: dict[str, Any] = {}
    try:
        if video is not None:
            data, keep = await _read_video(video)
        elif _ending(url) in _VIDEO_FILES:
            data = await _read_file(url)
        else:
            data = await _read_page(url)
    except NoPreview as why:
        logger.debug("no preview for a link to %s: %s", domain_of(url), why)
        keep = why.again
    except Exception:  # a preview is a help, it must never break a chat
        logger.warning("link preview failed for %s", domain_of(url), exc_info=True)
        keep = TROUBLE_FOR
    try:
        return await _store(key, url, data, keep)
    except SQLAlchemyError:  # e.g. another process saved the same page at the same moment: it is shown all the same
        logger.warning("a link preview could not be saved", exc_info=True)
        return data


async def _load(key: str, url: str) -> dict[str, Any]:
    """Read the page now. Several devices that show the same chat share one request."""
    task = _running.get(key)
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = asyncio.create_task(_make(key, url))
        _running[key] = task
        task.add_done_callback(lambda done: _running.pop(key, None) if _running.get(key) is done else None)
    return await asyncio.shield(task)


# ------------------------------------------------------------------------------------------------ for the chat page
def _public(key: str, url: str, data: dict[str, Any]) -> dict[str, Any] | None:
    """What the chat page gets: ``kind`` "page" (a card), "player" (a site's video) or "file" (a direct video)."""
    kind, video = data.get("kind"), parse_video(url)
    if not kind or (kind == "player" and video is None):
        return None
    out = {"key": key, "url": url, "kind": kind, "title": data.get("title") or "", "site": data.get("site") or "",
           "domain": data.get("domain") or domain_of(url), "text": data.get("text") or "",
           "image": f"/api/link-previews/{key}/image" if data.get("image") else ""}
    if kind == "player" and video is not None:
        out.update(embed=video.embed, video=video.id, start=video.start, tall=bool(data.get("tall")) or video.tall,
                   author=data.get("author") or "", title=out["title"] or f"{out['site']} video")
    elif kind == "file":
        out.update(src=f"/api/link-previews/{key}/video", size=data.get("size") or 0)
    return out


async def _reply(chat_id: int, message_id: int) -> tuple[list[str], dict[str, LinkPreview], set[str], bool] | None:
    """The links of a finished reply with what is saved about them, and :func:`_background`."""
    async with get_sessionmaker()() as db:
        msg = await db.get(Message, message_id)
        if msg is None or msg.chat_id != chat_id or msg.role != "assistant" or msg.status not in ("done", "stopped"):
            return None
        cap = LIMITS["link_previews_per_message"]
        links = [url for url in links_of(msg.content, msg.meta or {}) if previewable(url)][:cap] if cap else []
        if not links:
            return [], {}, set(), False
        rows = (await db.execute(select(LinkPreview).where(LinkPreview.key.in_([key_of(u) for u in links])))).scalars()
        saved = {row.key: row for row in rows}
        given, outside = await _background(db, msg)
        db.expunge_all()
        return links, saved, given, outside


async def for_reply(chat_id: int, message_id: int) -> list[dict[str, Any]] | None:
    """The previews of a reply, in order (None: no such finished reply). ``kind: "ask"``: nothing was read yet, the
    user decides (see the module docstring)."""
    reply = await _reply(chat_id, message_id)
    if reply is None:
        return None
    links, saved, given, outside = reply

    async def one(url: str) -> dict[str, Any] | None:
        key = key_of(url)
        row = saved.get(key)
        if row is not None and _fresh(row):
            return _public(key, url, row.data or {})
        plain = address(url)
        if parse_video(url) or plain in given or not (outside or urlsplit(plain).query):
            return _public(key, url, await _load(key, url))
        if row is not None and row.data:
            return _public(key, url, row.data)  # the user asked for it before
        return {"key": key, "url": url, "kind": "ask", "site": domain_of(url)}

    return [item for item in await asyncio.gather(*(one(url) for url in links)) if item]


async def load_one(chat_id: int, message_id: int, key: str) -> dict[str, Any] | None:
    """The user asked for the preview of this link of the reply (None: the reply has no such link, or it gives none)."""
    reply = await _reply(chat_id, message_id)
    url = next((u for u in (reply[0] if reply else []) if key_of(u) == key), None)
    if reply is None or url is None:
        return None
    row = reply[1].get(key)
    return _public(key, url, (row.data or {}) if row is not None and _fresh(row) else await _load(key, url))


def content_disposition(name: str) -> str:
    """``inline`` with the file's own name, for "save as" and the app's download link."""
    plain = regex.sub(r"[^A-Za-z0-9._ -]", "_", name or "video")
    return f"inline; filename=\"{plain}\"; filename*=UTF-8''{quote(name or 'video', safe='')}"
