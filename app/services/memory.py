"""Long-term memory, the user's cognitive profile and scope (time-limited) memories.

* ``process_user_message`` runs on every user message: negation-aware regex detectors find emotions, health,
  likes/dislikes, goals, routines, relationships and facts about the user (not about other people), and store
  them as memories with embeddings. Near-duplicates are merged instead of piling up.
* **Emotional state is a scope memory**: a negative state ("I'm so tense") is valid for 6 hours. A later
  positive state in ANY chat ("feeling much better now") invalidates the open negative ones, with the reason
  and the source chat recorded - so "tell me what to do today" only uses moods that are still true.
* ``process_user_message`` is idempotent per user message: a retried or repeated call for the same message stores
  nothing twice (a marker on the message + a check of the memories that message already produced).
* ``remember`` enforces LIMITS['memories_total'] for every new row - the AI path as much as the Memory page.
* ``record_error`` stores every AI/job failure as an "error" memory (lessons the planner reads back); when the store
  is full the oldest unpinned error lesson makes room, so errors are never silently dropped.
* ``context_block`` = mood, sensitivities, relevant memories, lessons, plus cross-chat context: relevant earlier
  messages from the user's OTHER chats (hybrid search over message embeddings) and a "recent conversations" line.
  Messages of project chats are only visible inside that project. Bounded and token-capped.
* ``summarize_if_needed`` folds old messages into a rolling chat summary once the prompt budget is exceeded and
  embeds the summary, so long chats never overflow the context window and stay searchable.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import regex as re
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import LimitExceeded, enforce_count, serialize_inserts
from app.db.session import get_sessionmaker
from app.models.api_models import ApiChat
from app.models.chat import Chat, Message
from app.models.memory import MEMORY_KINDS, Memory
from app.services import api_scope, vectors

logger = logging.getLogger(__name__)

PROCESSED_KEY = "memory_processed"  # Message.meta flag: this user message's signals are stored
RELATED_MESSAGES = 4                # earlier messages from other chats in the context block
RELATED_MIN_SCORE = 0.5
RECENT_CHATS = 5                    # "recent conversations" line
RECENT_CHAT_DAYS = 30
_UNSET: Any = object()

SCOPE_HOURS = 6
SENSITIVE_CONDITIONS = ("ptsd", "ocd", "anxiety", "panic", "depression", "trauma", "bipolar", "adhd", "autism",
                        "insomnia", "eating disorder", "self-harm", "grief")

NEGATIVE_EMOTIONS = {
    "tense": (-0.6, 0.8), "stressed": (-0.7, 0.8), "anxious": (-0.7, 0.8), "nervous": (-0.5, 0.7),
    "overwhelmed": (-0.8, 0.8), "worried": (-0.6, 0.6), "angry": (-0.8, 0.9), "furious": (-0.9, 1.0),
    "frustrated": (-0.6, 0.7), "annoyed": (-0.4, 0.6), "sad": (-0.7, 0.3), "depressed": (-0.9, 0.2),
    "down": (-0.5, 0.3), "lonely": (-0.6, 0.3), "tired": (-0.4, 0.2), "exhausted": (-0.6, 0.2),
    "burnt out": (-0.8, 0.3), "burned out": (-0.8, 0.3), "scared": (-0.7, 0.8), "afraid": (-0.7, 0.8),
    "upset": (-0.6, 0.6), "hurt": (-0.6, 0.5), "bored": (-0.3, 0.2), "panicking": (-0.9, 1.0),
}
POSITIVE_EMOTIONS = {
    "happy": (0.8, 0.6), "great": (0.7, 0.6), "good": (0.5, 0.4), "better": (0.6, 0.4), "relaxed": (0.7, 0.2),
    "calm": (0.6, 0.2), "relieved": (0.7, 0.3), "excited": (0.8, 0.9), "fine": (0.3, 0.3), "okay": (0.2, 0.3),
    "awesome": (0.9, 0.7), "peaceful": (0.7, 0.1), "motivated": (0.7, 0.7), "energized": (0.7, 0.8),
}
_I_FEEL = r"\b(?:i\s*(?:am|'m|m|feel|feeling|felt|was|have\s+been|'ve\s+been|get|got|getting)|im|feeling)\s+" \
          r"(?:(?:so|very|really|super|kinda|kind of|a bit|a little|quite|extremely|totally|pretty|much|way)\s+)*"
_EMOTION_RE = re.compile(_I_FEEL + r"(?P<neg>not\s+|n't\s+|no\s+longer\s+)?(?P<word>"
                         + "|".join(sorted({*NEGATIVE_EMOTIONS, *POSITIVE_EMOTIONS}, key=len, reverse=True))
                         + r")\b", re.I)
_MOOD_BETTER = re.compile(r"\b(?:mood (?:is|has) (?:improved|better|lifted)|(?:i'?m|i am|feeling) (?:much |a lot )?"
                          r"better( now)?|(?:calmed|cooled) down|no longer (?:tense|stressed|anxious|worried))\b", re.I)
_HEALTH_RE = re.compile(r"\b(?:i\s*(?:have|'ve got|got|am having|'m having|suffer from|am suffering from|was "
                        r"diagnosed with|have been diagnosed with|live with)|i'?m|i am|my)\s+(?:a\s+|an\s+|bad\s+|"
                        r"terrible\s+|severe\s+|mild\s+)?(?P<cond>headache|migraine|fever|cold|flu|cough|sore throat|"
                        r"back pain|stomach ache|toothache|injury|injured|sick|ill|ptsd|ocd|anxiety|panic attacks?|"
                        r"depression|insomnia|asthma|diabetes|adhd|allergy|allergies|high blood pressure|covid)\b",
                        re.I)
_LIKE_RE = re.compile(r"\bi\s+(?:really\s+|absolutely\s+|totally\s+)?(?P<v>love|like|enjoy|adore|am into|'m into|"
                      r"prefer)\s+(?P<obj>[^.!?\n]{2,80})", re.I)
_DISLIKE_RE = re.compile(r"\bi\s+(?:really\s+|absolutely\s+)?(?P<v>hate|dislike|can'?t stand|don'?t like|do not like|"
                         r"detest|am not into|'m not into)\s+(?P<obj>[^.!?\n]{2,80})", re.I)
_GOAL_RE = re.compile(r"\b(?:my goal is to|i want to|i plan to|i'?m planning to|i am planning to|i hope to|"
                      r"i'?m trying to|i am trying to)\s+(?P<obj>[^.!?\n]{3,120})", re.I)
_ROUTINE_RE = re.compile(r"\b(?:every (?:morning|evening|night|day|week|monday|tuesday|wednesday|thursday|friday|"
                         r"saturday|sunday)|i usually|i always|i normally)\s+(?P<obj>[^.!?\n]{3,120})", re.I)
_REL_RE = re.compile(r"\bmy\s+(?P<rel>wife|husband|partner|girlfriend|boyfriend|son|daughter|mom|mother|dad|father|"
                     r"sister|brother|friend|best friend|boss|manager|colleague|cousin|grandma|grandpa|uncle|aunt)"
                     r"(?:'s name is|,| is called| named)?\s+(?P<name>[A-Z][a-z]{1,20})\b")
_FACT_RE = re.compile(r"\b(?:my name is|call me|i live in|i'?m from|i am from|i work (?:as|at|in)|i'?m a|i am a|"
                      r"i study|my birthday is|i was born (?:in|on))\s+(?P<obj>[^.!?\n]{2,80})", re.I)
_THIRD_PERSON = re.compile(r"\b(?:my|his|her|their)\s+(?:friend|brother|sister|mom|mother|dad|father|wife|husband|"
                           r"son|daughter|colleague|boss|partner)\s+(?:is|was|has|feels|got)\b", re.I)


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def extract_signals(text_value: str) -> list[dict[str, Any]]:
    """Profile signals about the USER in ``text_value`` (negations and third-person statements ignored)."""
    signals: list[dict[str, Any]] = []
    for sentence in re.split(r"(?<=[.!?\n])\s+", text_value or ""):
        s = sentence.strip()
        if not s or len(s) > 600:
            continue
        third = bool(_THIRD_PERSON.search(s))
        for m in _EMOTION_RE.finditer(s):
            word = m.group("word").lower()
            negated = bool(m.group("neg"))
            if word in NEGATIVE_EMOTIONS:
                if negated:  # "I'm not stressed" -> mildly positive
                    signals.append({"kind": "emotion", "label": f"not {word}", "valence": 0.3, "arousal": 0.3,
                                    "polarity": "positive", "text": s})
                else:
                    val, aro = NEGATIVE_EMOTIONS[word]
                    signals.append({"kind": "emotion", "label": word, "valence": val, "arousal": aro,
                                    "polarity": "negative", "text": s})
            elif word in POSITIVE_EMOTIONS and not negated:
                val, aro = POSITIVE_EMOTIONS[word]
                signals.append({"kind": "emotion", "label": word, "valence": val, "arousal": aro,
                                "polarity": "positive", "text": s})
            elif word in POSITIVE_EMOTIONS and negated:
                signals.append({"kind": "emotion", "label": f"not {word}", "valence": -0.4, "arousal": 0.4,
                                "polarity": "negative", "text": s})
        if _MOOD_BETTER.search(s) and not any(x.get("polarity") == "positive" for x in signals):
            signals.append({"kind": "emotion", "label": "better", "valence": 0.6, "arousal": 0.4,
                            "polarity": "positive", "text": s})
        if not third:
            for m in _HEALTH_RE.finditer(s):
                cond = m.group("cond").lower()
                signals.append({"kind": "health", "label": cond, "text": s,
                                "sensitive": any(c in cond for c in SENSITIVE_CONDITIONS)})
        for m in _LIKE_RE.finditer(s):
            obj = m.group("obj").strip(" ,;:")
            if not re.match(r"(?i)(to know|it when|that|this|you)\b", obj):
                signals.append({"kind": "like", "label": obj[:80], "text": s})
        for m in _DISLIKE_RE.finditer(s):
            signals.append({"kind": "dislike", "label": m.group("obj").strip(" ,;:")[:80], "text": s})
        for m in _GOAL_RE.finditer(s):
            signals.append({"kind": "goal", "label": m.group("obj").strip()[:120], "text": s})
        for m in _ROUTINE_RE.finditer(s):
            signals.append({"kind": "routine", "label": m.group(0).strip()[:120], "text": s})
        for m in _REL_RE.finditer(s):
            signals.append({"kind": "relationship", "label": f"{m.group('rel')}: {m.group('name')}", "text": s})
        for m in _FACT_RE.finditer(s):
            signals.append({"kind": "fact", "label": m.group(0).strip()[:120], "text": s})
    return signals


#: What an explicit "remember this: ..." is filed under when the text itself says which category it is
_SIGNAL_KIND_ORDER = ("health", "relationship", "goal", "routine", "dislike", "like", "fact")


def classify_kind(text_value: str) -> str:
    """The category for something the user asked to remember: the strongest signal in the text ("I love…" ->
    like, "my sister…" -> relationship, "my name is…" -> fact), else "other" - never a guessed "fact"."""
    found = {s["kind"] for s in extract_signals(text_value or "") if s.get("kind") != "emotion"}
    return next((k for k in _SIGNAL_KIND_ORDER if k in found), "other")


#: Near-duplicates of one kind merge at this cosine similarity (the same thing said in other words)
NEAR_DUPLICATE = 0.93
#: How many recent memories the exact-text check reads (content is encrypted: compared in Python)
EXACT_SCAN_ROWS = 1500
_NO_DEDUPE_KINDS = ("emotion", "summary")


def normalized(text_value: str) -> str:
    """Text as compared for duplicates: case, spacing, quotes and end punctuation do not make a new memory."""
    text_value = " ".join((text_value or "").casefold().split())
    return text_value.strip(" .!?,;:\"'\u201c\u201d\u2018\u2019")


def _merge_into(existing: Memory, content: str, importance: float) -> Memory:
    existing.hits = (existing.hits or 0) + 1
    existing.importance = min(1.0, max(existing.importance, importance) + 0.05)
    existing.content = content if len(content) > len(existing.content) else existing.content
    return existing


async def find_duplicate(session: AsyncSession, kind: str, content: str, vec: Any) -> Memory | None:
    """The memory this one repeats: the same text in any category (also when no embedding could be made - the
    CPU embedder timing out let identical memories pile up), else the same thing in other words in its category."""
    if kind in _NO_DEDUPE_KINDS:
        return None
    key = normalized(content)
    if key:
        rows = (await session.execute(
            select(Memory).where(Memory.invalidated_at.is_(None), Memory.kind.notin_(_NO_DEDUPE_KINDS))
            .order_by(Memory.id.desc()).limit(EXACT_SCAN_ROWS))).scalars().all()
        same = [m for m in rows if normalized(m.content) == key]
        if same:
            return next((m for m in same if m.kind == kind), same[0])
    if vec is not None:
        near = await vectors.nearest(session, Memory, vec, k=1,
                                     where=[Memory.kind == kind, Memory.invalidated_at.is_(None)])
        if near and near[0][1] >= NEAR_DUPLICATE:
            return near[0][0]
    return None


async def remember(kind: str, content: str, *, importance: float = 0.5, confidence: float = 0.7,
                   meta: dict[str, Any] | None = None, source: str = "chat", source_chat_id: int | None = None,
                   source_message_id: int | None = None, valid_hours: float | None = None,
                   db: AsyncSession | None = None, dedupe: bool = True, embedding: Any = _UNSET) -> Memory:
    """Store (or merge into a near-duplicate) one memory. A new row counts toward LIMITS['memories_total']: raises
    :class:`LimitExceeded` when the store is full. ``embedding``: a vector computed beforehand (None = none)."""
    if (scope := await api_scope.current(source_chat_id)) is not None:  # an API key's chat has its own memory
        return await api_scope.remember(scope, kind, content, importance=importance, confidence=confidence, meta=meta,
                                        source=source, source_message_id=source_message_id, valid_hours=valid_hours,
                                        dedupe=dedupe, embedding=None if embedding is _UNSET else embedding)
    if kind not in MEMORY_KINDS:
        kind = "other"  # outside every category: kept under "Others", not passed off as a fact about the user
    content = content.strip()[:4000]
    vec = await vectors.embed_document_bounded(content, title=MEMORY_KINDS[kind]) if embedding is _UNSET \
        else embedding
    own = db is None
    session = db or get_sessionmaker()()
    try:
        if dedupe and (existing := await find_duplicate(session, kind, content, vec)) is not None:
            _merge_into(existing, content, importance)
            # (a deferred column: reading it directly raises outside the async context and the merge was lost)
            if vec is not None and await existing.awaitable_attrs.embedding is None:
                existing.embedding = vec
            if own:
                await session.commit()
            return existing
        await enforce_count(session, Memory, "memories_total", what="memories")
        now = _now()
        mem = Memory(kind=kind, content=content, meta=meta or {}, importance=importance, confidence=confidence,
                     source=source, source_chat_id=source_chat_id, source_message_id=source_message_id,
                     valid_from=now if valid_hours else None,
                     valid_until=now + timedelta(hours=valid_hours) if valid_hours else None, embedding=vec)
        session.add(mem)
        if own:
            await session.commit()
        else:
            await session.flush()
        return mem
    finally:
        if own:
            await session.close()


async def invalidate_negative_emotions(db: AsyncSession, reason: str, chat_id: int | None) -> int:
    now = _now()
    rows = (await db.execute(select(Memory).where(Memory.kind == "emotion", Memory.invalidated_at.is_(None),
                                                  or_(Memory.valid_until.is_(None), Memory.valid_until > now))))
    count = 0
    for mem in rows.scalars():
        if (mem.meta or {}).get("polarity") == "negative":
            mem.invalidated_at = now
            mem.invalidation_reason = f"{reason} (chat #{chat_id})" if chat_id else reason
            count += 1
    return count


@dataclass
class _Planned:
    sig: dict[str, Any]
    kind: str
    content: str


def _plan(sig: dict[str, Any]) -> _Planned:
    kind = sig["kind"]
    if kind == "emotion":
        content = f"Felt {sig['label']}: \"{sig['text'][:200]}\""
    elif kind == "health":
        content = f"Health: {sig['label']} - \"{sig['text'][:200]}\""
    else:
        prefix = {"like": "Likes", "dislike": "Dislikes", "goal": "Goal", "routine": "Routine",
                  "relationship": "Relationship", "fact": "Fact"}.get(kind, kind)
        content = f"{prefix}: {sig['label']}"
    return _Planned(sig, kind if kind in MEMORY_KINDS else "other", content.strip()[:4000])


async def process_user_message(text_value: str, *, chat_id: int | None, message_id: int | None) -> list[dict[str, Any]]:
    """Extract and store profile signals; handle scope-memory invalidation. Returns what was stored.

    Idempotent per user message: the message gets a ``memory_processed`` marker in the same transaction as its
    memories (row-locked on PostgreSQL), and signals whose memory this message already produced are skipped - a
    retried chat turn never stores "tense" twice."""
    if (scope := await api_scope.current(chat_id)) is not None:
        return await api_scope.process_message(scope, text_value, message_id=message_id)
    signals = extract_signals(text_value)
    if not signals:
        return []
    plans = [_plan(sig) for sig in signals]
    # Embeddings first: no transaction (or row lock) is held while the embedding server works.
    vecs = await vectors.embed_documents_bounded([p.content for p in plans],
                                                 titles=[MEMORY_KINDS[p.kind] for p in plans])
    stored: list[dict[str, Any]] = []
    async with get_sessionmaker()() as db:
        # PostgreSQL: take the memories lock FIRST (before invalidating older moods or locking the message), the
        # same order every memory writer uses - concurrent turns then queue up instead of deadlocking.
        await serialize_inserts(db, Memory)
        msg: Message | None = None
        done: set[tuple[str, str]] = set()
        if message_id is not None:
            msg = await db.get(Message, int(message_id), with_for_update=True)
            if msg is not None and msg.content != text_value:
                msg = None  # another text under this id: not a repeat of that message, leave it unmarked
            if msg is not None and (msg.meta or {}).get(PROCESSED_KEY):
                return []
            rows = (await db.execute(select(Memory).where(Memory.source_message_id == int(message_id)))).scalars()
            done = {(m.kind, m.content) for m in rows}
        for plan, vec in zip(plans, vecs, strict=True):
            sig, kind = plan.sig, plan.kind
            if (kind, plan.content) in done:
                continue  # stored by an earlier run for this message
            try:
                if kind == "emotion":
                    meta = {"label": sig["label"], "valence": sig["valence"], "arousal": sig["arousal"],
                            "polarity": sig["polarity"], "intensity": round(abs(sig["valence"]), 2),
                            "trigger": sig["text"][:300], "detected_at": _now().isoformat()}
                    if sig["polarity"] == "positive":
                        n = await invalidate_negative_emotions(db, f"mood improved: '{sig['label']}'", chat_id)
                        meta["invalidated"] = n
                    await remember("emotion", plan.content, importance=0.7, meta=meta, source_chat_id=chat_id,
                                   source_message_id=message_id, valid_hours=SCOPE_HOURS, db=db, dedupe=False,
                                   embedding=vec)
                elif kind == "health":
                    await remember("health", plan.content, importance=0.8,
                                   meta={"condition": sig["label"], "sensitive": sig.get("sensitive", False)},
                                   source_chat_id=chat_id, source_message_id=message_id,
                                   valid_hours=None if sig.get("sensitive") else 72, db=db, embedding=vec)
                else:
                    await remember(kind, plan.content, importance=0.6, source_chat_id=chat_id,
                                   source_message_id=message_id, db=db, embedding=vec)
            except LimitExceeded:  # store what fits, say what did not
                logger.warning("memory store full - not every signal of message %s was kept", message_id)
                break
            done.add((kind, plan.content))
            stored.append({"kind": kind, "label": sig.get("label")})
        if msg is not None:
            msg.meta = {**(msg.meta or {}), PROCESSED_KEY: True}
        await db.commit()
    return stored


async def _drop_oldest_error() -> bool:
    """Make room for a new error lesson: the oldest unpinned one goes."""
    async with get_sessionmaker()() as db:
        oldest = (await db.execute(select(Memory.id).where(Memory.kind == "error", Memory.pinned.is_(False))
                                   .order_by(Memory.created_at, Memory.id).limit(1))).scalar()
        if oldest is None:
            return False
        await db.execute(delete(Memory).where(Memory.id == oldest))
        await db.commit()
    return True


async def record_error(*, where: str, error: str, context: dict[str, Any] | None = None) -> None:
    """Every AI mistake becomes an "error" memory (lessons the planner reads before acting). When the memory store is
    full, the oldest unpinned error lesson makes room - an error is never silently dropped."""
    if (scope := await api_scope.current((context or {}).get("chat_id"))) is not None:
        await api_scope.record_error(scope, where=where, error=error)
        return
    content = f"{where}: {error}"[:1500]
    meta = {"where": where, "error": error[:1000], **(context or {})}
    if where.startswith("tool:"):  # a failed tool call: the failure playbook learns what to do about this kind
        from app.services import playbook

        args, skill = meta.get("args"), meta.get("skill")
        await playbook.record_failure(tool=where[5:], error=error, args=args if isinstance(args, dict) else None,
                                      chat_id=meta.get("chat_id"), intent=f"skill:{skill}" if skill else "")
    try:
        try:
            await remember("error", content, importance=0.6, confidence=1.0, source="system", meta=meta)
        except LimitExceeded:
            if not await _drop_oldest_error():
                raise
            await remember("error", content, importance=0.6, confidence=1.0, source="system", meta=meta)
    except Exception:
        logger.warning("could not record AI error at %s", where, exc_info=True)


async def active_scope(db: AsyncSession) -> list[Memory]:
    now = _now()
    rows = await db.execute(select(Memory).where(Memory.valid_until.is_not(None), Memory.valid_until > now,
                                                 Memory.invalidated_at.is_(None))
                            .order_by(Memory.created_at.desc()).limit(20))
    return list(rows.scalars())


async def current_mood(db: AsyncSession) -> dict[str, Any] | None:
    for mem in await active_scope(db):
        if mem.kind == "emotion":
            meta = mem.meta or {}
            return {"label": meta.get("label"), "polarity": meta.get("polarity"), "valence": meta.get("valence"),
                    "since": mem.created_at.isoformat() if mem.created_at else None,
                    "until": mem.valid_until.isoformat() if mem.valid_until else None, "memory_id": mem.id}
    return None


async def sensitivities(db: AsyncSession) -> list[str]:
    """Conditions the user shared that call for protective handling (e.g. PTSD, OCD)."""
    rows = await db.execute(select(Memory).where(Memory.kind == "health", Memory.invalidated_at.is_(None)))
    found = []
    for mem in rows.scalars():
        cond = (mem.meta or {}).get("condition", "")
        if (mem.meta or {}).get("sensitive") or any(c in cond for c in SENSITIVE_CONDITIONS):
            found.append(cond)
    from app.services.settings_store import get_setting

    extra = await get_setting(db, "wellbeing.sensitivities", [])
    return sorted({*found, *(extra or [])})


async def recall(db: AsyncSession, query: str, *, k: int = 6, kinds: list[str] | None = None,
                 project_id: int | None = None, min_score: float = 0.0) -> list[Memory]:
    if (scope := await api_scope.current()) is not None:  # this key's memories + the permitted categories
        return await api_scope.recall(scope, query, k=k, kinds=kinds, min_score=min_score)
    now = _now()
    where = [Memory.invalidated_at.is_(None), or_(Memory.valid_until.is_(None), Memory.valid_until > now)]
    # Per-project memories ("remember: we use PostgreSQL" in a code project, source "project:<id>") are only
    # recalled inside that project, never in other chats.
    if project_id is None:
        where.append(or_(Memory.source.is_(None), Memory.source.notlike("project:%")))
    else:
        where.append(or_(Memory.source.is_(None), Memory.source.notlike("project:%"),
                         Memory.source == f"project:{project_id}"))
    if kinds:
        where.append(Memory.kind.in_(kinds))

    def boost(m: Memory) -> float:
        created = _aware(m.created_at) or now
        age_days = max(0.0, (now - created).total_seconds() / 86400)
        return 0.004 * m.importance + 0.003 / (1 + age_days) + (0.01 if m.pinned else 0.0)

    hits = await vectors.hybrid_search(db, Memory, query, task="memory", text_of=lambda m: m.content, k=k,
                                       where=where, recent_fallback=Memory.created_at.desc(), boost=boost,
                                       min_score=min_score)
    if min_score > 0:  # similarity floor (vector score); without vectors only lexical matches survive
        hits = [(m, sc) for m, sc in hits if sc >= min_score or sc == 0.0]
    out = [m for m, _ in hits]
    if out:
        await db.execute(update(Memory).where(Memory.id.in_([m.id for m in out])).values(hits=Memory.hits + 1))
    return out


async def profile(db: AsyncSession, per_kind: int = 50) -> dict[str, list[Memory]]:
    grouped: dict[str, list[Memory]] = {k: [] for k in MEMORY_KINDS}
    rows = await db.execute(select(Memory).order_by(Memory.importance.desc(), Memory.created_at.desc()).limit(2000))
    for mem in rows.scalars():
        bucket = grouped.setdefault(mem.kind, [])
        if len(bucket) < per_kind:
            bucket.append(mem)
    return grouped


def _one_line(value: str | None, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _ago(dt: datetime | None, now: datetime | None = None) -> str:
    dt = _aware(dt)
    if dt is None:
        return "earlier"
    seconds = max(0.0, ((now or _now()) - dt).total_seconds())
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    days = int(seconds // 86400)
    if days == 1:
        return "yesterday"
    if days < 14:
        return f"{days} days ago"
    return dt.strftime("%d %b %Y")


def _current_chat_id() -> int | None:
    """The chat of the job running this code (a chat turn) - its own history is already in the prompt."""
    try:
        from app.services.queue import current_job
    except ImportError:  # pragma: no cover - the queue is part of the app
        return None
    job = current_job()
    if job is None:
        return None
    raw = job.chat_id if job.chat_id is not None else (job.payload or {}).get("chat_id")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _visible_chats(project_id: int | None, exclude_chat_id: int | None) -> Any:
    """Chats whose messages a context may see: chats outside projects everywhere, a project's chats only inside
    that project. Never the chats of API keys: what an external app sends stays in its own chat."""
    scope = Chat.project_id.is_(None) if project_id is None else or_(Chat.project_id.is_(None),
                                                                      Chat.project_id == project_id)
    stmt = select(Chat.id).where(scope, Chat.id.not_in(select(ApiChat.chat_id)))
    if exclude_chat_id is not None:
        stmt = stmt.where(Chat.id != exclude_chat_id)
    return stmt


#: "what did you say about ...", "last time", "as we discussed": the user asks for what was said in another chat
_ASKS_WHAT_WAS_SAID = re.compile(
    r"\b(?:(?:did|have)\s+(?:you|we)|you\s+(?:said|told|wrote|suggested|recommended|made|gave|explained)|"
    r"we\s+(?:talked|discussed|spoke|agreed|decided|planned|had)|earlier|before|last\s+(?:time|week|month)|yesterday|"
    r"previous(?:ly)?|remember|recall|again|other\s+chat|the\s+other\s+day)\b", re.I)


def _worth_recalling(m: Message, *, own_answers: bool) -> bool:
    """One of Elvin's old answers only counts when the user asks what was said, or when it rested on a tool or a source.
    A made-up answer that comes back as "Earlier in ..." confirms itself: "You have no devices paired yet" was repeated
    from another chat although the look-up had just found two (live, 2026-12-20)."""
    if m.role == "user":
        return True
    meta = m.meta if isinstance(m.meta, dict) else {}
    return not meta.get("corrected") and (own_answers or bool(meta.get("tools") or meta.get("sources")))


async def related_messages(db: AsyncSession, query: str, *, exclude_chat_id: int | None = None,
                           project_id: int | None = None, k: int = RELATED_MESSAGES,
                           min_score: float = RELATED_MIN_SCORE, fresh: bool = False,
                           ) -> list[tuple[Message, Chat | None]]:
    """Earlier messages from the user's OTHER chats that are relevant to ``query`` (hybrid search over message
    embeddings; lexical only when the embedder is down). Bounded to ``k``; project scoping as above. ``fresh``: the
    answer rests on something just looked up, so only the user's own words are of interest."""
    if not (query or "").strip():
        return []
    own_answers = bool(_ASKS_WHAT_WAS_SAID.search(query))
    where = [Message.chat_id.in_(_visible_chats(project_id, exclude_chat_id)),
             Message.role.in_(("user", "assistant")), Message.status == "done"]
    hits = await vectors.hybrid_search(db, Message, query[:2000], task="chat", text_of=lambda m: m.content or "",
                                       k=k * 2, where=where, recent_fallback=Message.id.desc(), min_score=min_score,
                                       use_rerank=False)
    picked = [m for m, _score in hits if (m.content or "").strip() and _worth_recalling(m, own_answers=own_answers)
              and not (fresh and not own_answers and m.role != "user")][:k]
    if not picked:
        return []
    chats = {c.id: c for c in (await db.execute(select(Chat).where(
        Chat.id.in_({m.chat_id for m in picked})))).scalars()}
    return [(m, chats.get(m.chat_id)) for m in picked]


async def recent_conversations(db: AsyncSession, *, exclude_chat_id: int | None = None,
                               project_id: int | None = None, limit: int = RECENT_CHATS,
                               days: int = RECENT_CHAT_DAYS) -> str:
    """One line: titles + one-line summaries of the most recently active other chats (what the user talked about
    lately). Empty when there are none."""
    now = _now()
    stmt = select(Chat).where(Chat.id.in_(_visible_chats(project_id, exclude_chat_id)), Chat.archived.is_(False),
                              Chat.last_message_at.is_not(None), Chat.last_message_at >= now - timedelta(days=days))
    chats = (await db.execute(stmt.order_by(Chat.last_message_at.desc(), Chat.id.desc()).limit(limit))).scalars()
    entries: list[str] = []
    for chat in chats:
        gist = ""
        if chat.summary:
            gist = next((ln.strip(" -*•\t") for ln in chat.summary.splitlines() if ln.strip(" -*•\t")), "")
        if not gist:
            last = (await db.execute(select(Message).where(Message.chat_id == chat.id, Message.role == "user")
                                     .order_by(Message.id.desc()).limit(1))).scalar()
            gist = last.content if last is not None else ""
        title = (chat.title or "").strip()
        head = f"“{_one_line(title, 40)}”" if title and title != "New chat" else "a chat"
        entries.append(f"{head} ({_ago(chat.last_message_at, now)})" + (f": {_one_line(gist, 90)}" if gist else ""))
    if not entries:
        return ""
    return _one_line("- Recent conversations in other chats: " + "; ".join(entries), 480)


def _fit(lines: list[str], budget_tokens: int, used: int, out: list[str]) -> int:
    """Append the lines that still fit (~4 characters per token); returns the tokens used."""
    for line in dict.fromkeys(lines):
        if line in out:
            continue
        cost = len(line) // 4 + 1
        if used + cost > budget_tokens:
            continue
        out.append(line)
        used += cost
    return used


async def wishes_block(db: AsyncSession, chat_id: int | None = None) -> str:
    """Only the user's standing instructions ("always call me Captain"): all that small talk needs to know."""
    from app.services import lessons

    if await api_scope.current(chat_id) is not None:  # an API key's chat has no part in the user's own wishes
        return ""
    return "\n".join(lessons.standing_lines(await lessons.standing_instructions(db)))


async def context_block(db: AsyncSession, query: str, *, budget_tokens: int = 900,
                        project_id: int | None = None, chat_id: int | None = None, fresh: bool = False) -> str:
    """Compact text for the system prompt: the user's standing instructions (always), current mood, sensitivities,
    relevant memories, lessons (incl. the user's corrections, app/services/lessons.py), then cross-chat context -
    relevant earlier messages from the user's other chats and the recently active chats.

    ``chat_id`` (default: the chat of the running chat-turn job) is left out of the cross-chat part; messages of
    project chats are only visible inside that project. Everything stays within ``budget_tokens`` (the memories
    keep ~70% when there is cross-chat context). ``fresh``: tools have just looked something up for this answer."""
    from app.services import lessons

    if chat_id is None:
        chat_id = _current_chat_id()
    if (scope := await api_scope.current(chat_id)) is not None:
        return await api_scope.context_block(scope, query, budget_tokens=budget_tokens)
    core: list[str] = lessons.standing_lines(await lessons.standing_instructions(db))  # always, whatever the question
    mood = await current_mood(db)
    if mood:
        core.append(f"- Current mood (valid until {mood['until'][:16] if mood['until'] else '?'}): {mood['label']}")
    sens = await sensitivities(db)
    if sens:
        core.append(f"- Handle with care (user shared): {', '.join(sens)}")
    standing = set(core)
    for mem in await recall(db, query, k=8, project_id=project_id):
        if (mem.meta or {}).get("standing") or mem.kind == "error":
            continue  # standing instructions are listed above; lessons below
        core.append(f"- [{MEMORY_KINDS.get(mem.kind, mem.kind)}] {mem.content[:240]}")
    errors = await recall(db, query, k=3, kinds=["error"], project_id=project_id, min_score=0.55)
    for mem in errors:  # user corrections keep question + reply + correction; system errors are scrubbed
        if (mem.meta or {}).get("where") != lessons.CORRECTION_WHERE:
            continue  # a tool that failed another day ("No device matches localhost") is nothing to tell the user
        line = lessons.lesson_line(mem)
        if line not in standing:
            core.append(line)
    cross: list[str] = []
    try:  # own read-only session: a hiccup here can never poison the caller's transaction
        async with get_sessionmaker()() as other:
            # (an answer about what a tool just did ended in offers about other chats: "Shall I add the milk as well?")
            recent = "" if fresh else await recent_conversations(other, exclude_chat_id=chat_id, project_id=project_id)
            if recent:
                cross.append(recent)
            for msg, chat in await related_messages(other, query, exclude_chat_id=chat_id, project_id=project_id,
                                                    fresh=fresh):
                where = f"“{_one_line(chat.title, 40)}”" if chat is not None and chat.title else "another chat"
                who = "User" if msg.role == "user" else "Elvin"
                cross.append(f"- [Earlier in {where}, {_ago(msg.created_at)}] {who}: {_one_line(msg.content, 200)}")
    except Exception:  # cross-chat context is a bonus: never block the answer
        logger.warning("cross-chat context unavailable", exc_info=True)
    out: list[str] = []
    used = _fit(core, int(budget_tokens * 0.7) if cross else budget_tokens, 0, out)
    _fit(cross, budget_tokens, used, out)
    return "\n".join(out)


# =============================================================================== what there is about a topic
#: A memory that only sounds like the topic is listed from this similarity on.
ABOUT_MIN = 0.62


def _all_text(m: Memory) -> str:
    meta = m.meta or {}
    return " ".join([m.content, *(str(meta[k]) for k in ("label", "condition", "trigger", "where") if meta.get(k))])


async def find_about(db: AsyncSession, topic: str, *, limit: int = 200) -> tuple[list[tuple[Memory, str, float]], int]:
    """The memories that mention ``topic`` (score 1.0) or are about it, best first, each with the reason; and how many
    there are in all. For "forget everything about X" on the Memory page and in the chat; nothing is deleted here."""
    from app.services.data_tables import stems

    topic = " ".join(topic.split())
    words = set(stems(" ".join(vectors.tokens(topic) or [topic])))  # "likes" and "like" are the same
    found: dict[int, tuple[Memory, str, float]] = {}
    last_id = 0
    while words:  # over the decrypted text: encrypted columns cannot be searched in SQL
        batch = (await db.execute(select(Memory).where(Memory.id > last_id).order_by(Memory.id).limit(1000))
                 ).scalars().all()
        if not batch:
            break
        last_id = batch[-1].id
        found |= {m.id: (m, f"mentions “{topic}”", 1.0) for m in batch if words <= set(stems(_all_text(m)))}
    for m, score in await vectors.hybrid_search(db, Memory, topic, task="memory", text_of=lambda m: m.content, k=40):
        if m.id not in found and score >= ABOUT_MIN:
            found[m.id] = (m, f"about “{topic}” (similarity {score:.2f})", float(score))
    ranked = sorted(found.values(), key=lambda x: (-x[2], -(x[0].id or 0)))
    return ranked[:limit], len(ranked)
