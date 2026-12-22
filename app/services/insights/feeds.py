"""News / scam / market-news feeds: RSS + Atom through safe_http + feedparser, stored as NewsItem.

* Sensible public default feeds per category, overridable with ``NEWS_FEEDS`` / ``SCAM_FEEDS`` / ``MARKET_FEEDS``
  (comma separated URLs, optionally ``Name|https://...``).
* Dedupe by normalised URL (tracking parameters and fragments removed) against the database and within a run.
* Embeddings for semantic search (NULL when the embedding server is down - lexical search still works).
* After each category is stored every device is told (``sync(user, "news", "bulk")``) so new items show instantly.
* Old items are pruned after ``NEWS_RETENTION_DAYS`` (default 120).
* Local + Global: when the user's location is known (:mod:`app.services.location`) every category also gets a
  location-aware Google News RSS search (``hl``/``gl``/``ceid`` of the country, the place as the query). Its items
  carry the tag ``@region:<CC>`` (``region`` in :func:`item_dict`); everything else is "global". ``LOCAL_FEEDS=false``
  turns the local feeds off.
"""

from __future__ import annotations

import asyncio
import calendar
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

import regex as re
from sqlalchemy import String, cast, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import env
from app.db.session import get_sessionmaker
from app.models.insights import NewsItem
from app.services import vectors
from app.services.insights import net
from app.services.insights.common import Reporter, iso, one_line, safe_url, strip_html, utcnow
from app.services.realtime import sync

logger = logging.getLogger(__name__)

CATEGORIES = ("news", "scam", "market")
MAX_PER_FEED = 40
FEED_CONCURRENCY = 4

DEFAULT_FEEDS: dict[str, list[tuple[str, str]]] = {
    "news": [
        ("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml"),
        ("NPR News", "https://feeds.npr.org/1001/rss.xml"),
        ("The Guardian - World", "https://www.theguardian.com/world/rss"),
        ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ],
    "scam": [
        ("FBI IC3 public alerts", "https://www.ic3.gov/PSA/RSS"),
        ("Malwarebytes Labs", "https://www.malwarebytes.com/blog/feed/index.xml"),
        ("Krebs on Security", "https://krebsonsecurity.com/feed/"),
        ("ESET WeLiveSecurity", "https://www.welivesecurity.com/en/rss/feed/"),
        ("KnowBe4 security awareness", "https://blog.knowbe4.com/rss.xml"),
        ("UK NCSC news", "https://www.ncsc.gov.uk/api/1/services/v1/news-rss-feed.xml"),
    ],
    "market": [
        ("CNBC Markets", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
        ("MarketWatch top stories", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
        ("Investing.com news", "https://www.investing.com/rss/news.rss"),
    ],
}
ENV_KEYS = {"news": "NEWS_FEEDS", "scam": "SCAM_FEEDS", "market": "MARKET_FEEDS"}
REGIONS = ("local", "global")
REGION_TAG = "@region:"
GOOGLE_NEWS_SEARCH = "https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={ceid}"
#: Local queries per category ({place}: '"City" OR "Country"' or '"Country"'; {country}: '"Country"').
LOCAL_QUERIES = {
    "news": "{place} when:3d",
    "scam": "(scam OR scams OR fraud OR phishing OR fraudsters) {place} when:30d",
    "market": '("stock market" OR "stock exchange" OR shares OR economy OR "exchange rate") {country} when:7d',
}
#: Feeds whose scam reports teach the knowledge base (all default scam feeds are trusted security sources).
TRUSTED_SCAM_TRUST = 0.75

_TRACKING = re.compile(r"^(utm_\w+|fbclid|gclid|dclid|mc_cid|mc_eid|ocid|cmpid|at_medium|at_campaign|at_custom\d*|"
                       r"rss|cmp|ito|itm_\w+|mbid|smid|xtor|_ga|yptr|guccounter|guce_\w+)$", re.I)


class FeedError(RuntimeError):
    pass


def feeds_for(category: str) -> list[dict[str, str]]:
    """Configured feeds for a category: env override (CSV) or the defaults."""
    if category not in CATEGORIES:
        raise ValueError(f"unknown category {category!r}")
    raw = env(ENV_KEYS[category], None, list)
    feeds: list[dict[str, str]] = []
    if raw:
        for entry in raw:
            name, _, url = entry.partition("|") if "|" in entry else ("", "", entry)
            url = safe_url(url.strip())
            if not url:
                logger.warning("%s: ignoring invalid feed URL %r", ENV_KEYS[category], entry[:120])
                continue
            feeds.append({"name": one_line(name, 120) or urlsplit(url).netloc, "url": url})
    if not feeds:
        feeds = [{"name": n, "url": u} for n, u in DEFAULT_FEEDS[category]]
    return feeds


def region_tag(country: str) -> str:
    return f"{REGION_TAG}{country.upper()}"


def local_feeds_for(category: str, loc: dict[str, Any] | None) -> list[dict[str, str]]:
    """The location-aware feed of a category ([] when the location is unknown or LOCAL_FEEDS is off)."""
    if category not in CATEGORIES or not loc or not loc.get("country") or not env("LOCAL_FEEDS", True, bool):
        return []
    cc = str(loc["country"]).upper()
    if not re.fullmatch(r"[A-Z]{2}", cc):
        return []
    name = one_line(loc.get("country_name") or cc, 80).replace('"', "")
    city = one_line(loc.get("city") or "", 80).replace('"', "")
    place = f'"{city}" OR "{name}"' if city and city.lower() != name.lower() else f'"{name}"'
    query = LOCAL_QUERIES[category].format(place=place, country=f'"{name}"')
    url = GOOGLE_NEWS_SEARCH.format(q=quote_plus(query), hl=f"en-{cc}", gl=cc, ceid=f"{cc}:en")
    label = {"news": "local news", "scam": "scam alerts", "market": "markets & economy"}[category]
    return [{"name": f"Google News - {label} ({name})", "url": url, "region": cc}]


def region_clause(region: str | None, country: str | None) -> Any:
    """SQL filter for the Local / Global sections (the region tag lives in the JSON ``tags`` list)."""
    tags = cast(NewsItem.tags, String)
    if region == "local" and country:
        return tags.like(f'%"{region_tag(country)}"%')
    if region == "global":
        return or_(NewsItem.tags.is_(None), tags.notlike(f'%"{REGION_TAG}%'))
    return None


def normalize_url(url: str | None) -> str | None:
    """Canonical article URL used for dedupe: lower-case scheme/host, no fragment, no tracking parameters."""
    url = safe_url((url or "").strip())
    if not url:
        return None
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING.match(k)]
    host = parts.netloc.lower()
    if host.endswith(":443") and parts.scheme.lower() == "https":
        host = host[:-4]
    out = urlunsplit((parts.scheme.lower(), host, parts.path or "/", urlencode(query), ""))
    return out if len(out) <= 800 else None


def _entry_time(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(key)
        if value:
            try:
                dt = datetime.fromtimestamp(calendar.timegm(value), UTC)
            except (OverflowError, ValueError, TypeError):
                continue
            # clamp obviously wrong dates (far future) to "now"
            now = utcnow()
            return min(dt, now + timedelta(hours=12))
    return None


def parse_feed(content: bytes | str, *, category: str, feed_url: str, feed_name: str | None = None,
               limit: int = MAX_PER_FEED) -> list[dict[str, Any]]:
    """Parse RSS/Atom bytes into item dicts (newest first). Never fetches anything itself."""
    import io

    import feedparser

    if isinstance(content, str):
        content = content.encode("utf-8")
    # Always hand feedparser a stream: given str/bytes it may treat the content as a URL or a local file path.
    parsed = feedparser.parse(io.BytesIO(content), sanitize_html=False, resolve_relative_uris=False)
    entries = list(parsed.get("entries") or [])
    if not entries:
        if parsed.get("bozo"):
            raise FeedError(f"not a valid RSS/Atom feed ({str(parsed.get('bozo_exception'))[:120]})")
        return []
    feed_title = one_line(feed_name or (parsed.get("feed") or {}).get("title") or urlsplit(feed_url).netloc, 200)
    items: list[dict[str, Any]] = []
    for entry in entries:
        link = entry.get("link")
        if not link:
            for candidate in entry.get("links") or []:
                if candidate.get("href"):
                    link = candidate["href"]
                    break
        url = normalize_url(link)
        title = one_line(strip_html(entry.get("title") or "", 400), 400)
        if not url or not title:
            continue
        summary_html = entry.get("summary") or entry.get("description") or ""
        if not summary_html and entry.get("content"):
            summary_html = (entry["content"][0] or {}).get("value", "")
        tags = []
        for t in entry.get("tags") or []:
            term = one_line(t.get("term") or t.get("label") or "", 40)
            if term.startswith("@"):
                continue  # "@region:" tags are ours - a feed never sets them
            if term and term.lower() not in {x.lower() for x in tags}:
                tags.append(term)
        items.append({"category": category, "feed": feed_title, "title": title, "url": url,
                      "summary": strip_html(summary_html, 1200), "published_at": _entry_time(entry),
                      "tags": tags[:8]})
    items.sort(key=lambda i: i["published_at"] or datetime.min.replace(tzinfo=UTC), reverse=True)
    return items[:limit]


async def fetch_feed(feed: dict[str, str], category: str) -> list[dict[str, Any]]:
    resp = await net.fetch(feed["url"], headers={"Accept": "application/rss+xml, application/atom+xml, "
                                                           "application/xml;q=0.9, text/xml;q=0.9, */*;q=0.5"})
    if resp.status_code != 200:
        raise FeedError(f"HTTP {resp.status_code}")
    head = resp.content[:400].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        raise FeedError("the feed answered with a web page, not RSS/Atom")
    items = parse_feed(resp.content, category=category, feed_url=feed["url"], feed_name=feed.get("name"))
    if feed.get("region"):
        tag = region_tag(feed["region"])
        for item in items:
            item["tags"] = [tag, *[t for t in item["tags"] if t != tag]][:8]
    return items


async def store_items(db: AsyncSession, items: list[dict[str, Any]]) -> list[NewsItem]:
    """Insert items whose URL is new. Returns the new rows (flushed, not committed)."""
    unique: dict[str, dict[str, Any]] = {}
    for item in items:
        kept = unique.setdefault(item["url"], item)
        if kept is not item:  # the same story in a global and a local feed: keep the region tag
            kept["tags"] = list(dict.fromkeys([*[t for t in item["tags"] if t.startswith(REGION_TAG)],
                                               *kept["tags"]]))[:8]
    if not unique:
        return []
    existing: set[str] = set()
    urls = list(unique)
    for i in range(0, len(urls), 400):
        rows = (await db.execute(select(NewsItem.url).where(NewsItem.url.in_(urls[i:i + 400])))).scalars().all()
        existing.update(rows)
    fresh = [item for url, item in unique.items() if url not in existing]
    if not fresh:
        return []
    vecs = await vectors.embed_documents([f"{i['title']}\n{i['summary']}"[:2000] for i in fresh],
                                         [i["title"] for i in fresh])
    rows = [NewsItem(category=i["category"], feed=i["feed"][:200], title=i["title"][:400], url=i["url"],
                     summary=i["summary"], published_at=i["published_at"], tags=i["tags"], embedding=v,
                     fetched_at=utcnow())
            for i, v in zip(fresh, vecs, strict=True)]
    try:
        async with db.begin_nested():
            db.add_all(rows)
            await db.flush()
        return rows
    except IntegrityError:
        # A concurrent run inserted some of the same URLs: insert one by one, skipping duplicates.
        stored: list[NewsItem] = []
        for row in rows:
            fresh_row = NewsItem(category=row.category, feed=row.feed, title=row.title, url=row.url,
                                 summary=row.summary, published_at=row.published_at, tags=row.tags,
                                 embedding=row.embedding, fetched_at=row.fetched_at)
            try:
                async with db.begin_nested():
                    db.add(fresh_row)
                    await db.flush()
                stored.append(fresh_row)
            except IntegrityError:
                continue
        return stored


async def prune_old(db: AsyncSession) -> int:
    days = max(7, int(env("NEWS_RETENTION_DAYS", 120, int)))
    cutoff = utcnow() - timedelta(days=days)
    res = await db.execute(delete(NewsItem).where(NewsItem.fetched_at < cutoff))
    return int(res.rowcount or 0)


def item_dict(n: NewsItem) -> dict[str, Any]:
    tags = [str(t) for t in (n.tags or [])]
    region = next((t[len(REGION_TAG):] for t in tags if t.startswith(REGION_TAG)), None)
    return {"id": n.id, "category": n.category, "feed": n.feed, "title": n.title, "url": n.url,
            "host": urlsplit(n.url).netloc.removeprefix("www."), "summary": n.summary,
            "published_at": iso(n.published_at), "fetched_at": iso(n.fetched_at),
            "tags": [t for t in tags if not t.startswith("@")], "region": region}


async def _location() -> dict[str, Any]:
    try:
        from app.services import location

        return await location.get_location()
    except Exception:
        logger.exception("feeds: location unavailable")
        return {}


async def update_feeds(rep: Reporter, categories: list[str] | tuple[str, ...] = CATEGORIES, *,
                       progress_span: tuple[float, float] = (0.0, 0.7)) -> dict[str, Any]:
    """Fetch every configured feed of ``categories``, store new items, tell every device. Returns stats.

    Result: {"categories": {cat: {"new": n, "feeds": k}}, "errors": [...], "new_items": {cat: [ids]}}"""
    cats = [c for c in categories if c in CATEGORIES] or list(CATEGORIES)
    jobs: list[tuple[str, dict[str, str]]] = [(c, f) for c in cats for f in feeds_for(c)]
    loc = await _location()
    local_jobs = [(c, f) for c in cats for f in local_feeds_for(c, loc)]
    jobs.extend(local_jobs)
    total = max(1, len(jobs))
    sem = asyncio.Semaphore(FEED_CONCURRENCY)
    done = 0
    lo, hi = progress_span
    results: dict[str, list[dict[str, Any]]] = {c: [] for c in cats}
    errors: list[dict[str, str]] = []

    async def one(category: str, feed: dict[str, str]) -> None:
        nonlocal done
        async with sem:
            try:
                items = await fetch_feed(feed, category)
                results[category].extend(items)
                msg = f"{feed['name']}: {len(items)} item(s)"
                level = "info"
            except Exception as exc:  # noqa: BLE001 - one bad feed never stops the others
                msg = f"{feed['name']} failed: {str(exc)[:160] or type(exc).__name__}"
                level = "warn"
                errors.append({"category": category, "feed": feed["name"], "url": feed["url"],
                               "error": str(exc)[:200] or type(exc).__name__})
            done += 1
            await rep.log(msg, level)
            await rep.progress(lo + (hi - lo) * done / total, f"Feeds {done}/{total}")

    await rep.step(f"Fetching {len(jobs)} feed(s): {', '.join(cats)}"
                   + (f" (incl. local feeds for {loc.get('country_name')})" if local_jobs else
                      " (global only - set your location in Settings for local sections)"))
    await asyncio.gather(*(one(c, f) for c, f in jobs))
    stats: dict[str, Any] = {"categories": {}, "errors": errors, "new_items": {}, "feeds_total": len(jobs),
                             "local": {"country": loc.get("country"), "feeds": len(local_jobs)}}
    for category in cats:
        async with get_sessionmaker()() as db:
            new_rows = await store_items(db, results[category])
            await db.commit()
            ids = [r.id for r in new_rows]
            local_ids = [r.id for r in new_rows if any(str(t).startswith(REGION_TAG) for t in r.tags or [])]
            total_count = (await db.execute(select(func.count()).select_from(NewsItem)
                                            .where(NewsItem.category == category))).scalar_one()
        stats["categories"][category] = {"new": len(ids), "fetched": len(results[category]),
                                         "total": int(total_count)}
        stats["new_items"][category] = ids
        stats.setdefault("local_new_items", {})[category] = local_ids
        await sync(rep.user_id, "news", "bulk", None, {"category": category, "new": len(ids)})
        if ids:
            await rep.log(f"{category}: {len(ids)} new item(s) stored", "ok")
    async with get_sessionmaker()() as db:
        pruned = await prune_old(db)
        await db.commit()
    stats["pruned"] = pruned
    return stats


async def list_items(db: AsyncSession, category: str, *, q: str = "", offset: int = 0, limit: int = 20,
                     region: str | None = None, country: str | None = None) -> tuple[list[NewsItem], bool]:
    """Newest first, or best semantic/lexical matches for ``q`` (still paginated). ``region`` "local" (with the
    ``country`` code) or "global" picks a section; anything else lists both."""
    if category not in CATEGORIES:
        raise ValueError("unknown category")
    where: list[Any] = [NewsItem.category == category]
    clause = region_clause(region, country)
    if clause is not None:
        where.append(clause)
    q = one_line(q, 200)
    if q:
        k = min(offset + limit + 1, 300)
        hits = await vectors.hybrid_search(db, NewsItem, q, task="news", k=k,
                                           text_of=lambda r: f"{r.title} {r.summary}", where=where,
                                           recent_fallback=NewsItem.fetched_at.desc())
        rows = [r for r, _ in hits]
        return rows[offset:offset + limit], len(rows) > offset + limit
    order = func.coalesce(NewsItem.published_at, NewsItem.fetched_at).desc()
    rows = (await db.execute(select(NewsItem).where(*where)
                             .order_by(order, NewsItem.id.desc()).offset(offset).limit(limit + 1))).scalars().all()
    return list(rows[:limit]), len(rows) > limit


async def latest(db: AsyncSession, category: str, limit: int = 8, *, region: str | None = None,
                 country: str | None = None) -> list[dict[str, Any]]:
    rows, _ = await list_items(db, category, limit=limit, region=region, country=country)
    return [item_dict(r) for r in rows]
