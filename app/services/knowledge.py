"""Knowledge base: techniques the app learns (scams, manipulation, phishing, spam, site flows...) with provenance
and trust, shared by every skill (e-mail/social guard, scam checker, planner).

* :func:`learn` stores a technique. Built-in seeds are active; trusted-feed items are active when trust >= 0.7;
  user-taught items become active after the user confirms them (approval dialog); AI-inferred items stay pending
  until reviewed on the Knowledge page. Near-duplicates (embedding similarity >= 0.90 in the same domain) are merged
  instead of piling up.
* :func:`match` = regex patterns + phrases + semantic similarity -> matched techniques with scores::

      [{"id", "domain", "title", "severity", "score", "trust", "matched": {"phrases": [...], "patterns": [...],
        "semantic": 0.71}, "description"}]

  Scores are heuristics (0..1), never proof: callers show them as "looks like …" and keep the user in control.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import regex
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.core.config import env
from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.memory import KnowledgeItem
from app.services import api_scope, vectors
from app.services.activity import log_activity
from app.services.approvals import approval_executor, create_approval
from app.services.bg import spawn
from app.services.realtime import sync
from app.services.startup import on_startup

logger = logging.getLogger(__name__)

__all__ = ["KnowledgeError", "bounded", "bounded_search", "ensure_seeded", "item_dict", "learn", "match", "search",
           "set_status"]

DOMAIN_RE = regex.compile(r"^[a-z][a-z0-9-]{1,31}$")
SOURCE_KINDS = ("builtin", "trusted_feed", "user", "ai")
SEVERITIES = ("low", "medium", "high", "critical")
STATUSES = ("pending", "active", "rejected")
ACTIVE_TRUST = 0.7
MIN_MATCH_TRUST = 0.5
DEDUPE_SIMILARITY = 0.90
INDICATOR_KEYS = ("phrases", "patterns", "examples", "signals", "steps")
DEFAULT_TRUST = {"builtin": 0.9, "trusted_feed": 0.8, "user": 0.8, "ai": 0.4}
#: Organisations whose scam/fraud advice is trusted for automatic activation.
TRUSTED_SOURCES = ("ftc.gov", "consumer.ftc.gov", "reportfraud.ftc.gov", "ic3.gov", "fbi.gov", "cisa.gov",
                   "consumerfinance.gov", "ncsc.gov.uk", "actionfraud.police.uk", "citizensadvice.org.uk",
                   "scamwatch.gov.au", "cyber.gov.au", "getsafeonline.org", "apwg.org", "antiphishing.org",
                   "europol.europa.eu", "bsi.bund.de", "antifraudcentre-centreantifraude.ca", "aarp.org",
                   "which.co.uk", "cert.govt.nz", "netsafe.org.nz")


#: Upper bound for an embedding on a request/job path (the embedder may take seconds per text on CPU).
EMBED_TIMEOUT_S = env("SKILLS_EMBED_TIMEOUT_S", 8.0, float)
BACKGROUND_EMBED_TIMEOUT_S = 120.0


class KnowledgeError(ValueError):
    """Invalid knowledge input; the message is safe to show."""


async def bounded(coro: Awaitable[Any], timeout: float = EMBED_TIMEOUT_S, what: str = "embedding") -> Any:
    """``await coro`` for at most ``timeout`` seconds; None when it takes longer (callers fall back)."""
    try:
        return await asyncio.wait_for(coro, timeout)
    except TimeoutError:
        logger.info("%s took longer than %.0fs - using the fallback", what, timeout)
        return None


async def bounded_search(db: AsyncSession, model: Any, query: str, *, task: str, text_of: Callable[[Any], str],
                         k: int = 8, where: Sequence[Any] = (), recent_fallback: Any = None,
                         timeout: float = EMBED_TIMEOUT_S) -> list[tuple[Any, float]]:
    """Hybrid search (vector candidates + BM25 fused with RRF) whose query embedding is bounded by ``timeout``.
    Rows without an embedding yet (just created, embedder busy) are still found lexically. Returns
    ``[(row, score)]`` best first; the score is the cosine similarity when a vector was available."""
    vec = await bounded(vectors.embed_query(query, task), timeout, f"{task} query embedding")
    candidates: list[tuple[Any, float]] = []
    if vec is not None:
        candidates = list(await vectors.nearest(db, model, vec, k=max(40, k * 4), where=where))
    stmt = select(model).options(defer(model.embedding))
    for clause in where:
        stmt = stmt.where(clause)
    if vec is not None:
        stmt = stmt.where(model.embedding.is_(None))
    order = recent_fallback if recent_fallback is not None else model.id.desc()
    seen = {row.id for row, _ in candidates}
    for row in (await db.execute(stmt.order_by(order).limit(100 if vec is not None else 300))).scalars():
        if row.id not in seen:
            candidates.append((row, 0.0))
    if not candidates:
        return []
    lex = vectors.lexical_scores(query, [text_of(r) for r, _ in candidates])
    rankings = [sorted(range(len(candidates)), key=lambda i: lex[i], reverse=True)]
    if vec is not None:
        rankings.insert(0, sorted(range(len(candidates)), key=lambda i: candidates[i][1], reverse=True))
    fused = vectors.rrf(rankings)
    ranked = sorted((i for i in fused if lex[i] > 0 or candidates[i][1] > 0), key=lambda i: fused[i], reverse=True)
    return [(candidates[i][0], candidates[i][1] if vec is not None else fused[i]) for i in ranked[:k]]


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime | None) -> str | None:
    """ISO 8601 with an explicit UTC offset (SQLite returns naive datetimes)."""
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


def trusted_source(ref: str | None) -> bool:
    if not ref:
        return False
    try:
        host = (urlsplit(ref).hostname or "").lower()
    except ValueError:
        return False
    return any(host == d or host.endswith("." + d) for d in TRUSTED_SOURCES)


def _clean_list(values: Any, *, max_items: int = 50, max_len: int = 300) -> list[str]:
    if isinstance(values, str):
        values = [v for v in regex.split(r"[\n;]+", values)]
    if not isinstance(values, (list, tuple)):
        return []
    out: list[str] = []
    for v in values:
        if not isinstance(v, str):
            continue
        v = " ".join(v.split())[:max_len]
        if v and v.lower() not in {x.lower() for x in out}:
            out.append(v)
        if len(out) >= max_items:
            break
    return out


def clean_indicators(raw: dict[str, Any] | None) -> tuple[dict[str, list[str]], list[str]]:
    """Normalise indicators; regex patterns must pass the ReDoS checks. Returns (indicators, rejected_patterns)."""
    from app.skills.integrity import regex_problem

    raw = raw if isinstance(raw, dict) else {}
    out = {key: _clean_list(raw.get(key), max_len=200 if key == "patterns" else 300) for key in INDICATOR_KEYS}
    out["phrases"] = [p.lower() for p in out["phrases"] if len(p) >= 3]
    good, rejected = [], []
    for p in out["patterns"]:
        problem = regex_problem(p)
        if problem:
            rejected.append(f"/{p[:60]}/: {problem}")
        else:
            good.append(p)
    out["patterns"] = good
    return out, rejected


def item_text(item: KnowledgeItem) -> str:
    ind = item.indicators or {}
    return (f"{item.title}. {item.description}\nPhrases: {', '.join(ind.get('phrases') or [])}\n"
            f"Signals: {', '.join(ind.get('signals') or [])}")[:6000]


def item_dict(item: KnowledgeItem) -> dict[str, Any]:
    return {"id": item.id, "domain": item.domain, "skill": item.skill, "title": item.title,
            "description": item.description, "indicators": item.indicators or {}, "source_kind": item.source_kind,
            "source_ref": item.source_ref, "trust": round(float(item.trust), 3), "status": item.status,
            "severity": item.severity, "times_matched": item.times_matched,
            "last_matched_at": _iso(item.last_matched_at), "created_at": _iso(item.created_at),
            "updated_at": _iso(item.updated_at)}


def _merge_lists(a: list[str] | None, b: list[str] | None, limit: int = 50) -> list[str]:
    out = list(a or [])
    seen = {x.lower() for x in out}
    for x in b or []:
        if x.lower() not in seen:
            out.append(x)
            seen.add(x.lower())
    return out[:limit]


async def learn(domain: str, title: str, description: str, indicators: dict[str, Any] | None = None,
                source_kind: str = "user", source_ref: str | None = None, trust: float | None = None, *,
                severity: str = "medium", skill: str | None = None, chat_id: int | None = None,
                user_id: int | None = None, request_confirmation: bool = True, activate: bool = False,
                db: AsyncSession | None = None) -> dict[str, Any]:
    """Store (or merge) a technique. See the module docstring for the activation rules."""
    domain = (domain or "").strip().lower()
    title = " ".join((title or "").split())
    description = (description or "").strip()
    if not DOMAIN_RE.match(domain):
        raise KnowledgeError("domain must be 2-32 lowercase letters, digits or dashes (e.g. scam, manipulation)")
    if not 3 <= len(title) <= 200:
        raise KnowledgeError("title must be 3-200 characters")
    if not 10 <= len(description) <= 4000:
        raise KnowledgeError("description must be 10-4000 characters")
    if source_kind not in SOURCE_KINDS:
        raise KnowledgeError(f"source_kind must be one of {', '.join(SOURCE_KINDS)}")
    if severity not in SEVERITIES:
        severity = "medium"
    if source_ref:
        source_ref = source_ref.strip()[:500]
    ind, rejected = clean_indicators(indicators)
    if trust is None:
        trust = DEFAULT_TRUST[source_kind]
        if source_kind == "trusted_feed" and not trusted_source(source_ref):
            trust = 0.5
    trust = max(0.0, min(1.0, float(trust)))
    if activate or source_kind == "builtin" or (source_kind == "trusted_feed" and trust >= ACTIVE_TRUST):
        status = "active"  # activate=True: the user created it directly on the Knowledge page (explicit consent)
    else:
        status = "pending"
    vec = await bounded(vectors.embed_document(f"{title}. {description}\n{', '.join(ind['phrases'])}",
                                               title=domain), what="knowledge embedding")
    own = db is None
    session = db or get_sessionmaker()()
    try:
        merged_into: KnowledgeItem | None = None
        same_domain = [KnowledgeItem.domain == domain, KnowledgeItem.status != "rejected"]
        if vec is not None:
            near = await vectors.nearest(session, KnowledgeItem, vec, k=1, where=same_domain)
            if near and near[0][1] >= DEDUPE_SIMILARITY:
                merged_into = near[0][0]
        if merged_into is None:  # same title in the same domain is a duplicate too (works without embeddings)
            merged_into = (await session.execute(select(KnowledgeItem).where(
                *same_domain, func.lower(KnowledgeItem.title) == title.lower()).limit(1))).scalar_one_or_none()
        if merged_into is not None:
            existing = merged_into
            if existing.status == "active" and status != "active":
                return {"ok": True, "id": existing.id, "status": existing.status, "merged": False,
                        "duplicate_of": existing.id, "rejected_patterns": rejected,
                        "message": f"Already known as “{existing.title}”."}
            existing.indicators = {k: _merge_lists((existing.indicators or {}).get(k), ind.get(k))
                                   for k in INDICATOR_KEYS}
            if len(description) > len(existing.description or ""):
                existing.description = description
            existing.trust = max(existing.trust, trust)
            if SEVERITIES.index(severity) > SEVERITIES.index(existing.severity or "medium"):
                existing.severity = severity
            if status == "active" and existing.status == "pending":
                existing.status = "active"
            if own:
                await session.commit()
            else:
                await session.flush()
            result = {"ok": True, "id": existing.id, "status": existing.status, "merged": True,
                      "rejected_patterns": rejected, "message": f"Merged into “{existing.title}”."}
            action, data = "update", item_dict(existing)
        else:
            count = int((await session.execute(select(func.count()).select_from(KnowledgeItem))).scalar_one())
            if count >= LIMITS["knowledge_items"]:
                raise KnowledgeError(f"limit reached: at most {LIMITS['knowledge_items']} knowledge items")
            item = KnowledgeItem(domain=domain, skill=skill, title=title, description=description, indicators=ind,
                                 source_kind=source_kind, source_ref=source_ref, trust=trust, status=status,
                                 severity=severity, embedding=vec)
            session.add(item)
            if own:
                await session.commit()
            else:
                await session.flush()
            result = {"ok": True, "id": item.id, "status": status, "merged": False, "rejected_patterns": rejected}
            action, data = "create", item_dict(item)
    finally:
        if own:
            await session.close()

    ask = action == "create" and source_kind == "user" and request_confirmation and status != "active"

    async def side_effects() -> int | None:
        """Live sync, terminal line and (user-taught) confirmation dialog - only after the row is committed."""
        await sync(user_id, "knowledge", action, result["id"], data)
        if vec is None:
            spawn(backfill_embeddings(), "knowledge-embed-backfill")
        if action == "create" and source_kind != "builtin":
            await log_activity(f"Learned a {domain} technique: “{title}” ({source_kind}, {status})",
                               source="knowledge")
        if not ask:
            return None
        appr = await create_approval(
            "knowledge.confirm", f"Remember this {domain} technique?",
            f"**{title}**\n\n{description[:1500]}\n\nOnce confirmed, the guards use it to flag messages, e-mails "
            "and posts that match it.",
            payload={"item_id": result["id"]},
            preview={"items": [f"phrase: {p}" for p in ind["phrases"][:10]] + [f"pattern: {p}"
                                                                                for p in ind["patterns"][:5]]},
            risk="low", chat_id=chat_id, skill=skill or "knowledge-teacher", ttl_s=7 * 24 * 3600, user_id=user_id)
        return appr.id

    if own:
        approval_id = await side_effects()
        if approval_id:
            result["approval_id"] = approval_id
    else:
        # The caller owns the transaction: run the side effects once it commits (never while it holds the lock).
        def _after_commit(_session: Any) -> None:
            spawn(side_effects(), "knowledge-learn-side-effects")

        event.listen(session.sync_session, "after_commit", _after_commit, once=True)
        if ask:
            result["approval_pending"] = True
    if result.get("merged"):
        return result
    if ask:
        result["message"] = "Saved - it becomes active once you confirm it in the dialog."
    elif status == "pending":
        result["message"] = "Saved for review on the Knowledge page (AI-inferred or low-trust source)."
    else:
        result["message"] = "Saved and active."
    return result


async def set_status(item_id: int, status: str, *, user_id: int | None = None) -> dict[str, Any]:
    if status not in STATUSES:
        raise KnowledgeError("status must be pending, active or rejected")
    async with get_sessionmaker()() as db:
        item = await db.get(KnowledgeItem, item_id)
        if item is None:
            raise LookupError("knowledge item not found")
        item.status = status
        if status == "active" and item.trust < MIN_MATCH_TRUST:
            item.trust = MIN_MATCH_TRUST
        await db.commit()
        data = item_dict(item)
    await sync(user_id, "knowledge", "update", item_id, data)
    return data


@approval_executor("knowledge.confirm")
async def _confirm(db: AsyncSession, approval: Any) -> dict[str, Any]:
    item_id = int((approval.payload or {}).get("item_id", 0))
    data = await set_status(item_id, "active")
    return {"ok": True, "item_id": item_id, "status": data["status"]}


# --------------------------------------------------------------------------- matching
_COMPILED: dict[int, tuple[tuple[str, ...], list[Any]]] = {}


def _patterns_for(item: KnowledgeItem) -> list[Any]:
    raw = tuple((item.indicators or {}).get("patterns") or [])
    cached = _COMPILED.get(item.id)
    if cached and cached[0] == raw:
        return cached[1]
    compiled = []
    for p in raw:
        try:
            compiled.append(regex.compile(p, regex.I))
        except regex.error:
            continue
    if len(_COMPILED) > 20000:
        _COMPILED.clear()
    _COMPILED[item.id] = (raw, compiled)
    return compiled


def _normalise(text: str) -> str:
    return " ".join(regex.sub(r"[’‘`]", "'", text.lower()).split())


def _phrase_hits(norm: str, phrases: list[str]) -> list[str]:
    hits = []
    for phrase in phrases:
        p = _normalise(phrase)
        if not p:
            continue
        idx = norm.find(p)
        while idx != -1:
            before = norm[idx - 1] if idx > 0 else " "
            after = norm[idx + len(p)] if idx + len(p) < len(norm) else " "
            if not (before.isalnum() or after.isalnum()):
                hits.append(phrase)
                break
            idx = norm.find(p, idx + 1)
    return hits


async def match(text: str, domains: list[str] | None = None, *, k: int = 5, min_score: float = 0.35,
                semantic: bool = True, record: bool = True) -> list[dict[str, Any]]:
    """Known techniques that ``text`` matches (best first). Only active items with enough trust are used."""
    if not await api_scope.allowed("knowledge"):  # the chat of an API key without it
        return []
    await ensure_seeded()
    text = (text or "")[:20000]
    if not text.strip():
        return []
    norm = _normalise(text)
    where = [KnowledgeItem.status == "active", KnowledgeItem.trust >= MIN_MATCH_TRUST]
    if domains:
        where.append(KnowledgeItem.domain.in_([d.lower() for d in domains]))
    scores: dict[int, dict[str, Any]] = {}
    vec = None
    if semantic:  # embed before opening the session: never hold a transaction while the embedder works
        vec = await bounded(vectors.embed_query(text[:2000], task="knowledge"), min(EMBED_TIMEOUT_S, 6.0),
                            "knowledge match embedding")
    async with get_sessionmaker()() as db:
        stmt = select(KnowledgeItem)
        for clause in where:
            stmt = stmt.where(clause)
        items = (await db.execute(stmt.limit(LIMITS["knowledge_items"]))).scalars().all()
        by_id = {i.id: i for i in items}
        deadline = time.monotonic() + 2.0
        for item in items:
            phrases = _phrase_hits(norm, (item.indicators or {}).get("phrases") or [])
            patterns = []
            if time.monotonic() < deadline:
                for pat in _patterns_for(item):
                    try:
                        if pat.search(text, timeout=0.05):
                            patterns.append(pat.pattern)
                    except TimeoutError:
                        continue
            if phrases or patterns:
                scores[item.id] = {"phrases": phrases, "patterns": patterns, "semantic": 0.0}
        if vec is not None and items:
            for item, sim in await vectors.nearest(db, KnowledgeItem, vec, k=10, where=where):
                if sim >= 0.5:
                    scores.setdefault(item.id, {"phrases": [], "patterns": [], "semantic": 0.0})
                    scores[item.id]["semantic"] = round(float(sim), 3)
                    by_id.setdefault(item.id, item)
        results = []
        for item_id, hit in scores.items():
            item = by_id[item_id]
            parts = []
            if hit["phrases"]:
                parts.append(min(0.85, 0.4 + 0.15 * (len(hit["phrases"]) - 1)))
            if hit["patterns"]:
                parts.append(min(0.95, 0.6 + 0.15 * (len(hit["patterns"]) - 1)))
            if hit["semantic"]:
                parts.append(min(0.8, max(0.0, (hit["semantic"] - 0.5) * 1.6)))
            miss = 1.0
            for p in parts:
                miss *= 1.0 - p
            score = (1.0 - miss) * (0.6 + 0.4 * float(item.trust))
            if score < min_score:
                continue
            results.append({"id": item.id, "domain": item.domain, "title": item.title, "severity": item.severity,
                            "score": round(score, 3), "trust": round(float(item.trust), 3), "matched": hit,
                            "description": item.description[:400], "source_kind": item.source_kind})
        results.sort(key=lambda r: r["score"], reverse=True)
        results = results[:k]
        if record and results:
            now = _now()
            for r in results:
                item = by_id[r["id"]]
                item.times_matched += 1
                item.last_matched_at = now
            await db.commit()
    return results


async def search(query: str, domain: str | None = None, k: int = 5, *,
                 include_pending: bool = False) -> list[dict[str, Any]]:
    if not await api_scope.allowed("knowledge"):
        return []
    await ensure_seeded()
    where = [KnowledgeItem.status != "rejected"] if include_pending else [KnowledgeItem.status == "active"]
    if domain:
        where.append(KnowledgeItem.domain == domain.lower())
    async with get_sessionmaker()() as db:
        hits = await bounded_search(db, KnowledgeItem, query, task="knowledge", text_of=item_text,
                                    k=max(1, min(20, k)), where=where)
        return [{**item_dict(item), "score": round(float(score), 4)} for item, score in hits]


async def context_for(text: str, domains: list[str] | None = None, *, k: int = 3) -> str:
    """Short text block of matched/relevant techniques for an LLM prompt."""
    hits = await match(text, domains, k=k, record=False)
    if not hits:
        found = await search(text, k=k)
        return "\n".join(f"- [{h['domain']}] {h['title']}: {h['description'][:200]}" for h in found)
    return "\n".join(f"- [{h['domain']}] {h['title']} (match {h['score']:.2f}): {h['description'][:200]}"
                     for h in hits)


# --------------------------------------------------------------------------- built-in seeds
SEEDS: list[dict[str, Any]] = [
    {"domain": "scam", "title": "Urgency pressure", "severity": "high",
     "description": "Creates artificial time pressure so the victim acts before thinking or checking: deadlines, "
                    "threats of suspension, 'last chance'. Legitimate organisations rarely demand action within "
                    "minutes or hours.",
     "phrases": ["act now", "urgent action required", "immediately", "within 24 hours", "last chance",
                 "expires today", "account will be suspended", "final notice", "respond immediately"],
     "patterns": [r"\b(?:within|in)\s+\d{1,2}\s*(?:hours?|hrs?|minutes?|mins?)\b",
                  r"\b(?:act|respond|reply|pay|verify)\s+(?:now|immediately|today|right away)\b"],
     "signals": ["deadline in hours", "threat of loss if no action"]},
    {"domain": "scam", "title": "Authority impersonation", "severity": "high",
     "description": "Pretends to be a bank, the police, a tax office, a government agency, a big tech company or the "
                    "victim's boss/CEO to gain instant trust and compliance. Real authorities do not ask for "
                    "payments, codes or passwords by message.",
     "phrases": ["this is the police", "tax department", "irs", "hmrc", "fraud department of your bank",
                 "microsoft support", "apple support", "arrest warrant", "legal action will be taken",
                 "government agency", "ceo here"],
     "patterns": [r"\b(?:officer|agent|inspector)\s+[A-Z][a-z]+\b.{0,40}\b(?:warrant|arrest|fine)\b",
                  r"\bfrom\s+(?:the\s+)?(?:irs|hmrc|fbi|police|tax\s+office|social\s+security)\b"],
     "signals": ["unexpected contact from an authority", "request to keep it confidential"]},
    {"domain": "manipulation", "title": "Gaslighting", "severity": "high",
     "description": "Makes the target doubt their own memory, perception or sanity by denying things that happened, "
                    "trivialising feelings and rewriting events.",
     "phrases": ["that never happened", "you're imagining things", "you are imagining things",
                 "you're too sensitive", "you're crazy", "you're remembering it wrong", "i never said that",
                 "you're overreacting", "nobody will believe you"],
     "patterns": [r"\byou(?:'re| are)\s+(?:crazy|insane|delusional|making\s+(?:it|things)\s+up)\b"],
     "signals": ["denial of documented events", "attacks the target's memory"]},
    {"domain": "manipulation", "title": "Love bombing", "severity": "medium",
     "description": "Overwhelms with intense affection, flattery and promises very early to create dependency, "
                    "often followed by requests, control or money demands.",
     "phrases": ["soulmate", "never felt this way", "you're perfect", "meant to be", "love at first sight",
                 "i can't live without you", "you're the only one who understands me"],
     "patterns": [r"\b(?:soul\s?mate|meant\s+to\s+be)\b.{0,80}\b(?:money|send|help\s+me|gift)\b"],
     "signals": ["intense affection after a short time", "affection followed by requests"]},
    {"domain": "manipulation", "title": "Guilt tripping", "severity": "medium",
     "description": "Uses guilt and obligation to push the target into doing something: reminders of past favours, "
                    "suggestions that refusing means not caring.",
     "phrases": ["after all i've done for you", "you owe me", "if you really loved me", "i guess i'm not important",
                 "i sacrificed everything", "you never do anything for me"],
     "patterns": [r"\bif\s+you\s+(?:really|truly)\s+(?:loved|cared\s+about)\s+me\b"],
     "signals": ["obligation framing", "emotional debt"]},
    {"domain": "scam", "title": "Fake invoice / payment request", "severity": "high",
     "description": "A fake bill, overdue invoice or changed bank details designed to get a payment sent to the "
                    "scammer. Often impersonates a known supplier or service.",
     "phrases": ["invoice attached", "overdue payment", "payment failed", "update your billing",
                 "unpaid invoice", "new bank details", "remittance advice", "outstanding balance"],
     "patterns": [r"\b(?:our|new)\s+bank\s+(?:details|account)\s+(?:have|has)\s+changed\b",
                  r"\binvoice\s*#?\s*\d{3,}\b.{0,60}\b(?:overdue|due\s+today|unpaid)\b"],
     "signals": ["changed payment details", "unexpected invoice"]},
    {"domain": "scam", "title": "Tech-support scam", "severity": "high",
     "description": "Claims your device is infected or hacked and pushes you to call a number, install remote-access "
                    "software (AnyDesk, TeamViewer) or pay for a fake fix.",
     "phrases": ["your computer is infected", "virus detected", "call this number", "remote access",
                 "anydesk", "teamviewer", "your device has been hacked", "windows defender alert"],
     "patterns": [r"\bcall\s+(?:us\s+)?(?:now\s+)?(?:at\s+)?\+?\d[\d\s().-]{7,}\d\b",
                  r"\b(?:install|download)\s+(?:anydesk|teamviewer|ultraviewer|quick\s?support)\b"],
     "signals": ["pop-up with a phone number", "remote access request"]},
    {"domain": "scam", "title": "OTP / verification-code theft", "severity": "critical",
     "description": "Tricks the victim into sharing a one-time password or verification code, which lets the "
                    "scammer take over accounts or approve payments. No legitimate service asks you to read a code "
                    "back.",
     "phrases": ["share the code", "verification code", "one-time password", "otp", "read me the code",
                 "sent you a code by mistake", "send me the 6 digit code"],
     "patterns": [r"\b(?:send|share|tell|give|forward)\s+(?:me\s+)?(?:the|your|that)\s+(?:\d-digit\s+)?"
                  r"(?:code|otp|pin)\b"],
     "signals": ["request for a code you just received"]},
    {"domain": "scam", "title": "Advance-fee fraud", "severity": "high",
     "description": "Promises a large sum (inheritance, lottery, business deal, unclaimed funds) that requires a "
                    "small upfront fee, tax or transfer charge first.",
     "phrases": ["inheritance", "beneficiary", "transfer fee", "unclaimed funds", "processing fee",
                 "million dollars", "next of kin", "release the funds"],
     "patterns": [r"\b(?:usd|us\$|\$|£|€)\s?\d{1,3}(?:[,.]\d{3}){2,}\b.{0,120}\b(?:fee|charge|tax)\b"],
     "signals": ["large windfall", "fee before payout"]},
    {"domain": "scam", "title": "Crypto pump / fake investment", "severity": "high",
     "description": "Guaranteed or enormous returns on crypto or trading schemes, presales, 'signals' groups or "
                    "pump-and-dump coins; withdrawals are blocked once money is in.",
     "phrases": ["guaranteed returns", "double your bitcoin", "100x", "presale", "risk-free investment",
                 "trading signals", "to the moon", "withdraw anytime", "investment opportunity"],
     "patterns": [r"\b\d{2,4}\s?%\s+(?:daily|weekly|monthly)\s+(?:returns?|profit|roi)\b",
                  r"\b(?:double|triple)\s+your\s+(?:money|crypto|bitcoin|investment)\b"],
     "signals": ["unrealistic returns", "pressure to invest quickly"]},
    {"domain": "phishing", "title": "Phishing link", "severity": "critical",
     "description": "A link to a fake login page that steals credentials: look-alike domains, URL shorteners, "
                    "'verify your account' prompts and mismatched sender names.",
     "phrases": ["verify your account", "click the link below", "login to confirm", "confirm your identity",
                 "unusual sign-in activity", "your account has been locked", "reset your password now"],
     "patterns": [r"https?://(?:bit\.ly|tinyurl\.com|t\.co|goo\.gl|is\.gd|cutt\.ly|rb\.gy|shorturl\.at)/\S+",
                  r"https?://[^\s/]*(?:paypa1|micr0soft|app1e|g00gle|amaz0n|faceb00k|netf1ix)[^\s]*",
                  r"https?://\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}[/:]"],
     "signals": ["look-alike domain", "login request via link"]},
    {"domain": "scam", "title": "Job / task scam", "severity": "high",
     "description": "Easy remote jobs with high pay for liking videos, rating products or 'tasks', usually recruited "
                    "via WhatsApp/Telegram, that later require deposits or 'training fees'.",
     "phrases": ["work from home", "earn $500 a day", "no experience needed", "pay for training",
                 "task-based job", "like youtube videos", "telegram recruiter", "daily commission"],
     "patterns": [r"\bearn\s+(?:\$|£|€|usd\s?)?\d{2,5}\s*(?:per|a|/)\s*(?:day|hour)\b"],
     "signals": ["unsolicited job offer", "deposit required to start"]},
    {"domain": "scam", "title": "Sextortion", "severity": "critical",
     "description": "Claims to have compromising images or webcam recordings and demands payment (often crypto). "
                    "Usually a bluff, sometimes citing an old leaked password to seem credible.",
     "phrases": ["i recorded you", "webcam", "compromising video", "your password is", "i hacked your device",
                 "send it to all your contacts", "pay in bitcoin"],
     "patterns": [r"\b(?:recorded|filmed)\s+you\b.{0,120}\b(?:bitcoin|btc|pay)\b"],
     "signals": ["threat to share intimate content", "crypto payment demand"]},
    {"domain": "scam", "title": "Romance scam money request", "severity": "high",
     "description": "An online partner who has never met you in person asks for money: stuck abroad, medical "
                    "emergency, customs fees, travel tickets or gift cards.",
     "phrases": ["stuck abroad", "need money for a ticket", "customs fee", "medical emergency",
                 "i will pay you back", "western union", "my account is frozen"],
     "patterns": [r"\b(?:send|wire|transfer)\s+(?:me\s+)?(?:some\s+)?money\b.{0,80}\b(?:ticket|hospital|customs|"
                  r"visa)\b"],
     "signals": ["never met in person", "money request after affection"]},
    {"domain": "scam", "title": "Gift-card payment demand", "severity": "high",
     "description": "Asks to pay a bill, fine or favour with gift cards (iTunes, Google Play, Steam, Amazon) and to "
                    "send the codes. Real businesses and authorities never accept gift cards as payment.",
     "phrases": ["buy gift cards", "itunes cards", "google play cards", "steam cards", "scratch the code",
                 "send me the card numbers"],
     "patterns": [r"\b(?:buy|purchase|get)\s+(?:\d+\s+)?(?:itunes|google\s+play|steam|amazon|apple)\s+"
                  r"(?:gift\s+)?cards?\b"],
     "signals": ["gift cards as payment"]},
    {"domain": "scam", "title": "Prize / lottery scam", "severity": "medium",
     "description": "You 'won' a prize, lottery or giveaway you never entered, and must pay a small fee or share "
                    "personal details to claim it.",
     "phrases": ["you've won", "you have won", "claim your prize", "lottery winner", "winner selected",
                 "congratulations you won", "claim your reward"],
     "patterns": [r"\byou(?:'ve| have)\s+(?:been\s+selected|won)\b.{0,80}\b(?:fee|claim|details)\b"],
     "signals": ["prize without entering"]},
    {"domain": "scam", "title": "Parcel delivery scam", "severity": "high",
     "description": "Fake courier messages (USPS, DHL, FedEx, Royal Mail, DPD) saying a parcel is held and asking "
                    "for a redelivery or customs fee through a link.",
     "phrases": ["your parcel is held", "redelivery fee", "customs charge", "package could not be delivered",
                 "update delivery address", "missed delivery"],
     "patterns": [r"\b(?:usps|dhl|fedex|royal\s+mail|dpd|ups|evri)\b.{0,100}\bhttps?://"],
     "signals": ["small fee for delivery", "courier link from unknown number"]},
    {"domain": "scam", "title": "'Safe account' bank scam", "severity": "critical",
     "description": "A fake bank or police caller says your account is compromised and asks you to move money to a "
                    "'safe account' they control.",
     "phrases": ["safe account", "move your money", "your account is compromised", "transfer your savings",
                 "protect your funds"],
     "patterns": [r"\b(?:move|transfer)\s+(?:all\s+)?(?:your\s+)?(?:money|funds|savings)\s+to\s+(?:a\s+)?"
                  r"(?:new|safe|secure)\s+account\b"],
     "signals": ["instruction to move money for safety"]},
    {"domain": "scam", "title": "'Hi Mum' family emergency scam", "severity": "high",
     "description": "A message from an unknown number claiming to be a child or relative with a new phone who "
                    "urgently needs money for a bill.",
     "phrases": ["hi mum", "hi mom", "hi dad", "this is my new number", "lost my phone", "can you pay a bill for me",
                 "i'll explain later"],
     "patterns": [r"\bhi\s+(?:mum|mom|dad|mama|papa)\b.{0,80}\bnew\s+(?:number|phone)\b"],
     "signals": ["new number claiming to be family", "urgent payment"]},
    {"domain": "scam", "title": "Fake charity", "severity": "medium",
     "description": "Appeals after disasters or for sick children that pressure you to donate quickly through "
                    "untraceable methods (crypto, gift cards, wire transfers).",
     "phrases": ["donate now", "disaster relief", "every second counts", "donate in bitcoin", "help the victims"],
     "patterns": [r"\bdonat(?:e|ion)s?\b.{0,80}\b(?:bitcoin|crypto|gift\s+cards?|wire)\b"],
     "signals": ["untraceable donation method"]},
    {"domain": "scam", "title": "Marketplace overpayment", "severity": "high",
     "description": "A buyer 'accidentally' overpays (fake payment) and asks you to refund the difference, or sends "
                    "a fake escrow/courier link.",
     "phrases": ["i sent too much", "refund the difference", "courier will pick up", "escrow link",
                 "payment is pending until you"],
     "patterns": [r"\b(?:overpaid|sent\s+(?:you\s+)?too\s+much)\b.{0,80}\b(?:refund|send\s+back|return)\b"],
     "signals": ["overpayment then refund request"]},
    {"domain": "manipulation", "title": "False scarcity / FOMO", "severity": "low",
     "description": "Claims that something is almost gone or everyone is buying it, to cut off careful "
                    "comparison.",
     "phrases": ["only 2 left", "limited spots", "offer ends in", "everyone is buying", "selling out fast",
                 "don't miss out"],
     "patterns": [r"\bonly\s+\d{1,2}\s+(?:left|remaining|spots?)\b"],
     "signals": ["countdown", "scarcity claim"]},
    {"domain": "manipulation", "title": "Isolation tactic", "severity": "high",
     "description": "Tries to cut the target off from friends, family or advisers so nobody can warn them: secrecy "
                    "requests and attacks on the target's support network.",
     "phrases": ["don't tell anyone", "keep this between us", "your friends don't understand you",
                 "your family is against us", "this is our secret"],
     "patterns": [r"\b(?:don'?t|do\s+not)\s+(?:tell|inform|show)\s+(?:anyone|your\s+(?:family|bank|friends))\b"],
     "signals": ["secrecy demand"]},
    {"domain": "manipulation", "title": "Emotional blackmail", "severity": "high",
     "description": "Threats of self-harm, abandonment or punishment to control the target's choices.",
     "phrases": ["if you leave i'll hurt myself", "you'll regret this", "you'll be sorry",
                 "i'll make your life hell", "it will be your fault"],
     "patterns": [r"\bif\s+you\s+(?:leave|go|don'?t)\b.{0,60}\b(?:i'?ll|i\s+will)\s+(?:hurt|kill|ruin)\b"],
     "signals": ["threat tied to a demand"]},
    {"domain": "manipulation", "title": "DARVO (deny, attack, reverse victim and offender)", "severity": "medium",
     "description": "When confronted, the person denies, attacks the accuser and casts themselves as the real "
                    "victim.",
     "phrases": ["i'm the real victim", "you're the one attacking me", "how dare you accuse me",
                 "you're abusing me by asking"],
     "patterns": [r"\bi'?m\s+the\s+(?:real\s+)?victim\s+here\b"],
     "signals": ["role reversal when confronted"]},
    {"domain": "spam", "title": "Promotional spam / ads", "severity": "low",
     "description": "Unsolicited advertising and promotions: discount blasts, 'exclusive deals', affiliate "
                    "offers.",
     "phrases": ["limited time offer", "exclusive deal", "buy now", "% off", "unsubscribe", "special promotion",
                 "free shipping", "act fast"],
     "patterns": [r"\b\d{1,2}\s?%\s+off\b", r"\b(?:promo|coupon|discount)\s+code\b"],
     "signals": ["mass marketing"]},
    {"domain": "lying", "title": "Deception cues in messages", "severity": "low",
     "description": "Weak signals that a message may be dishonest: excessive assurances, vague details that change, "
                    "refusal to verify. Never proof on its own - combine with other evidence.",
     "phrases": ["trust me", "to be honest", "i swear", "believe me", "why would i lie",
                 "i can't video call", "my camera is broken"],
     "patterns": [r"\b(?:can'?t|cannot|won'?t)\s+(?:video\s+)?(?:call|meet|verify)\b.{0,60}\b(?:because|right\s+now)"
                  r"\b"],
     "signals": ["avoids verification", "inconsistent story"]},
    {"domain": "phishing", "title": "Credential harvest by attachment", "severity": "high",
     "description": "An attachment (HTML, ZIP, 'secure document', voicemail) that opens a fake login page or asks "
                    "to enable macros.",
     "phrases": ["secure document", "enable macros", "enable content", "voicemail attached",
                 "shared a document with you", "view document"],
     "patterns": [r"\.(?:html?|zip|iso|docm|xlsm)\b.{0,60}\b(?:open|view|enable)\b"],
     "signals": ["unexpected shared file"]},
]


_SEEDED: set[int] = set()


async def ensure_seeded() -> int:
    """Insert the built-in techniques once (idempotent; also called lazily by match/search). Embeddings are bounded:
    when the embedder is slow the rows are stored without vectors and embedded later in the background."""
    loop_id = id(asyncio.get_running_loop())
    if loop_id in _SEEDED:
        return 0
    async with get_sessionmaker()() as db:
        existing = {(d, t) for d, t in (await db.execute(
            select(KnowledgeItem.domain, KnowledgeItem.title).where(KnowledgeItem.source_kind == "builtin"))).all()}
    missing = [s for s in SEEDS if (s["domain"], s["title"]) not in existing]
    vecs: list[Any] = []
    added = 0
    if missing:
        vecs = await bounded(vectors.embed_documents(
            [f"{s['title']}. {s['description']}\n{', '.join(s['phrases'])}" for s in missing],
            [s["domain"] for s in missing]), 10.0, "knowledge seed embeddings") or [None] * len(missing)
        async with get_sessionmaker()() as db:
            present = {(d, t) for d, t in (await db.execute(
                select(KnowledgeItem.domain, KnowledgeItem.title)
                .where(KnowledgeItem.source_kind == "builtin"))).all()}
            for seed, vec in zip(missing, vecs, strict=True):
                if (seed["domain"], seed["title"]) in present:
                    continue  # another task seeded it meanwhile
                db.add(KnowledgeItem(domain=seed["domain"], title=seed["title"], description=seed["description"],
                                     indicators={"phrases": seed["phrases"], "patterns": seed["patterns"],
                                                 "signals": seed.get("signals", []), "examples": [], "steps": []},
                                     source_kind="builtin", source_ref="Elvin Ace built-in knowledge",
                                     trust=DEFAULT_TRUST["builtin"], status="active", severity=seed["severity"],
                                     embedding=vec))
                added += 1
            await db.commit()
    _SEEDED.add(loop_id)
    if added:
        await sync(None, "knowledge", "bulk", None, {"seeded": added})
        if any(v is None for v in vecs):
            spawn(backfill_embeddings(), "knowledge-embed-backfill")
    return added


_BACKFILLING: set[int] = set()


async def backfill_embeddings(batch: int = 20) -> int:
    """Embed knowledge items that were stored without a vector (embedder slow/down). Never holds a DB session
    while embedding; one run per event loop at a time."""
    loop_id = id(asyncio.get_running_loop())
    if loop_id in _BACKFILLING:
        return 0
    _BACKFILLING.add(loop_id)
    done = 0
    try:
        while True:
            async with get_sessionmaker()() as db:
                rows = (await db.execute(select(KnowledgeItem).options(defer(KnowledgeItem.embedding))
                                         .where(KnowledgeItem.embedding.is_(None)).order_by(KnowledgeItem.id)
                                         .limit(batch))).scalars().all()
                todo = [(r.id, item_text(r), r.domain) for r in rows]
            if not todo:
                return done
            progress = False
            for item_id, text_value, domain in todo:
                vec = await bounded(vectors.embed_document(text_value, title=domain), BACKGROUND_EMBED_TIMEOUT_S,
                                    "knowledge backfill embedding")
                if vec is None:
                    continue
                async with get_sessionmaker()() as db:
                    item = await db.get(KnowledgeItem, item_id)
                    if item is not None:
                        item.embedding = vec
                        await db.commit()
                        done += 1
                        progress = True
            if not progress:
                return done
    finally:
        _BACKFILLING.discard(loop_id)


@on_startup
async def _seed_on_startup(settings: Any) -> None:
    try:
        n = await ensure_seeded()
        if n:
            await log_activity(f"Knowledge base: {n} built-in scam/manipulation techniques added", source="knowledge")
    except Exception:
        logger.exception("knowledge seeding failed")
