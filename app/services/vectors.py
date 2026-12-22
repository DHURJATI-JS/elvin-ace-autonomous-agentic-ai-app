"""Embeddings + accurate retrieval for every semantic search in the app.

* Model: whatever serves ``LLM_BASE_URL``'s ``/v1/embeddings`` (Qwen3-Embedding by default, EmbeddingGemma as
  fallback). Query formatting follows the model: Qwen3 uses task instructions (``Instruct: ...\\nQuery: ...``),
  documents get none; EmbeddingGemma uses its own prompts.
* Vectors are L2-normalised and Matryoshka-truncated to EMBEDDING_DIM, stored as vector/halfvec with HNSW
  (m=24, ef_construction=128) and searched with ``hnsw.ef_search = 120`` for high recall.
* Hybrid ranking: the vector candidates (top 40) are re-scored with a lexical BM25-style score on the decrypted
  text and fused with Reciprocal Rank Fusion, plus optional recency/importance boosts. Text columns are
  encrypted, so lexical scoring happens on the small decrypted candidate set, never via an index on plaintext.
* If the embedding server is down, writes keep a NULL vector (backfilled later) and searches fall back to
  lexical ranking over recent rows - the app never breaks because of embeddings.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Sequence
from typing import Any

import regex as re
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.document import EMBEDDING_DIM

logger = logging.getLogger(__name__)

TASKS: dict[str, str] = {
    "search": "Given a web search query, retrieve relevant passages that answer the query",
    "memory": "Given a user's message, retrieve stored personal memories, preferences and facts about the user that "
              "are relevant to answering it",
    "skill": "Given a user's request, retrieve the skill (a tool procedure) that can accomplish the request",
    "file": "Given a search query, retrieve file passages whose content answers or matches the query",
    "knowledge": "Given a message, retrieve known scam, manipulation, spam or domain techniques that the message "
                 "matches",
    "chat": "Given a question, retrieve earlier conversation messages that are relevant to it",
    "news": "Given a topic, retrieve news articles about it",
    "dedupe": "Retrieve text that states the same thing as the given text",
}

_WORD = re.compile(r"[\p{L}\p{N}][\p{L}\p{N}'_-]*")
_STOP = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "from", "has", "have", "he", "her", "his",
    "i", "in", "is", "it", "its", "me", "my", "of", "on", "or", "our", "she", "that", "the", "their", "them",
    "they", "this", "to", "was", "we", "were", "what", "when", "where", "which", "who", "why", "will", "with",
    "you", "your", "do", "does", "did", "can", "could", "would", "should", "about", "into", "than", "then",
    "so", "if", "not", "no", "yes",
})

_embed_down_until = 0.0
#: llama-server's refusal of an input longer than its context: "request (2287 tokens) exceeds the available context
#: size (2048 tokens)" - the request was wrong, the server is fine
_TOO_LONG = re.compile(r"\((\d+) tokens\) exceeds the available context size \((\d+) tokens\)")


def _style() -> str:
    model = (get_settings().LLM_EMBEDDING_MODEL or "").lower()
    if "gemma" in model:
        return "gemma"
    return "qwen3"


def format_query(query: str, task: str = "search") -> str:
    query = " ".join(query.split())[:2000]
    if _style() == "gemma":
        return f"task: search result | query: {query}"
    return f"Instruct: {TASKS.get(task, TASKS['search'])}\nQuery: {query}"


def format_document(text_value: str, title: str | None = None) -> str:
    body = text_value.strip()[:8000]
    if _style() == "gemma":
        return f"title: {title or 'none'} | text: {body}"
    return f"{title}\n\n{body}" if title else body


def _normalize(vec: Sequence[float]) -> list[float]:
    v = list(vec[:EMBEDDING_DIM])
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _refusal(exc: BaseException) -> tuple[int | None, str]:
    """(HTTP status the embedder answered, its message) - LLMError keeps both only on the SDK error it wraps."""
    cause = exc.__cause__ or exc
    return getattr(cause, "status_code", None), str(cause)


async def _raw_embed(texts: list[str], *, _shortened: bool = False) -> list[list[float]] | None:
    global _embed_down_until
    s = get_settings()
    if not s.EMBEDDINGS_ENABLED or not texts:
        return None
    if s.EMBEDDINGS_BACKEND == "hash":
        from app.services.embeddings import HashingBackend

        backend = HashingBackend(s)
        return [backend._vector(t) for t in texts]  # noqa: SLF001 - reuse the boilerplate hasher
    if time.monotonic() < _embed_down_until:
        return None
    from app.services.llm import LLMError, get_llm

    try:
        vectors = await get_llm().embed(texts, model=s.LLM_EMBEDDING_MODEL)
    except LLMError as exc:
        status, detail = _refusal(exc)
        too_long = _TOO_LONG.search(detail)
        if too_long and not _shortened:
            # The longest input did not fit the embedder's context: shorten the long ones in proportion (the
            # beginning carries the meaning) and try once more, instead of losing the whole batch.
            have, room = int(too_long.group(1)), int(too_long.group(2))
            limit = max(200, int(max(len(t) for t in texts) * room / max(have, 1) * 0.9))
            logger.info("embedding input too long (%d > %d tokens): shortened to %d characters", have, room, limit)
            return await _raw_embed([t[:limit] for t in texts], _shortened=True)
        # Unreachable: skip it for 20 s. A slow batch (504, e.g. long documents on the CPU) or a refused request
        # (4xx: the server is up) is no reason to stop embedding search queries meanwhile.
        if exc.status_code != 504 and not (status and 400 <= status < 500):
            _embed_down_until = time.monotonic() + 20
        logger.warning("embedding server unavailable: %s", detail[:300] if status else exc)
        return None
    if any(len(v) < EMBEDDING_DIM for v in vectors):
        logger.error("embedding model returned %d dims, EMBEDDING_DIM=%d", len(vectors[0]), EMBEDDING_DIM)
        return None
    return [_normalize(v) for v in vectors]


#: On a CPU the embedder answers one request at a time. A search question that arrives while documents are embedded in
#: the background waited longer than QUERY_TIMEOUT_S and fell back to keywords (live, 2026-12-20: half an hour long, for
#: every chat, after an update of the docs). So background work sends one text at a time and leaves the embedder alone
#: for QUIET_S after a question - but never longer than QUIET_MAX_S, so that it always gets done.
QUIET_S, QUIET_MAX_S = 4.0, 30.0
_last_query = 0.0


async def _questions_first() -> None:
    waited = 0.0
    while waited < QUIET_MAX_S and time.monotonic() - _last_query < QUIET_S:
        await asyncio.sleep(0.25)
        waited += 0.25


_QUERY_CACHE: OrderedDict[tuple[str, str], list[float]] = OrderedDict()
_QUERY_CACHE_MAX = 512
QUERY_TIMEOUT_S = 4.0


async def embed_query(query: str, task: str = "search", *, timeout: float = QUERY_TIMEOUT_S) -> list[float] | None:
    """Embedding for a search query: cached (LRU), and never slower than ``timeout`` - when the embedding server is
    busy (e.g. the CPU is saturated by generation) the caller falls back to lexical ranking instead of waiting."""
    global _last_query
    key = (task, " ".join(query.split())[:2000])
    cached = _QUERY_CACHE.get(key)
    if cached is not None:
        _QUERY_CACHE.move_to_end(key)
        return cached
    _last_query = time.monotonic()
    try:
        out = await asyncio.wait_for(_raw_embed([format_query(query, task)]), timeout=timeout)
    except TimeoutError:
        logger.info("query embedding took longer than %.1fs - using lexical search for this query", timeout)
        return None
    finally:
        _last_query = time.monotonic()
    vec = out[0] if out else None
    if vec is not None:
        _QUERY_CACHE[key] = vec
        while len(_QUERY_CACHE) > _QUERY_CACHE_MAX:
            _QUERY_CACHE.popitem(last=False)
    return vec


def _document_batch() -> int:
    """Texts per embedding request: 16 on the GPU, 4 when the embedding server runs on the CPU (16 long documents
    took longer than the 120 s request timeout there, so every batch was sent twice and then failed)."""
    try:
        from app.services.model_manager import get_manager

        rt = get_manager().runtimes.get("embed")
    except Exception:  # noqa: BLE001 - failsafe: never break the caller
        return 16
    return 4 if rt is not None and not rt.external and rt.device == "cpu" else 16


async def embed_documents(texts: Sequence[str], titles: Sequence[str | None] | None = None,
                          batch: int | None = None, *, background: bool = False) -> list[list[float] | None]:
    """``background``: nobody waits for it, so search questions go first (:func:`_questions_first`)."""
    titles = list(titles or [None] * len(texts))
    batch = batch or _document_batch()
    if background and batch < 16:  # on the CPU: short requests, so that a question only waits for one text
        batch = 1
    result: list[list[float] | None] = []
    for i in range(0, len(texts), batch):
        if background:
            await _questions_first()
        chunk = [format_document(t, ti) for t, ti in zip(texts[i:i + batch], titles[i:i + batch], strict=True)]
        vecs = await _raw_embed(chunk)
        result.extend(vecs if vecs else [None] * len(chunk))
    return result


async def embed_document(text_value: str, title: str | None = None) -> list[float] | None:
    return (await embed_documents([text_value], [title]))[0]


#: Save paths a person waits on (a note, a memory, the facts of a chat message) give the embedder this long. On the
#: CPU, under load, a document took over 60 s and the stress run's note saves timed out. The row is saved without a
#: vector instead, the backfill is woken up to embed it moments later, and lexical search finds it meanwhile.
SAVE_EMBED_TIMEOUT_S = 3.0


async def embed_documents_bounded(texts: Sequence[str], titles: Sequence[str | None] | None = None, *,
                                  timeout: float = SAVE_EMBED_TIMEOUT_S) -> list[list[float] | None]:
    try:
        return await asyncio.wait_for(embed_documents(texts, titles), timeout)
    except TimeoutError:
        logger.info("embedding %d document(s) took longer than %.0fs - saved without, the backfill embeds them",
                    len(texts), timeout)
        from app.services import embed_backfill

        embed_backfill.kick()
        return [None] * len(texts)


async def embed_document_bounded(text_value: str, title: str | None = None, *,
                                 timeout: float = SAVE_EMBED_TIMEOUT_S) -> list[float] | None:
    return (await embed_documents_bounded([text_value], [title], timeout=timeout))[0]


# --------------------------------------------------------------------------- lexical scoring
def tokens(value: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(value or "") if w.lower() not in _STOP and len(w) > 1]


def lexical_scores(query: str, docs: Sequence[str]) -> list[float]:
    """BM25 over the candidate set (k1=1.4, b=0.75)."""
    q = tokens(query)
    if not q or not docs:
        return [0.0] * len(docs)
    toks = [tokens(d) for d in docs]
    n = len(docs)
    avgdl = sum(len(t) for t in toks) / n or 1.0
    df: Counter[str] = Counter()
    for t in toks:
        df.update(set(t))
    scores = []
    for t in toks:
        tf = Counter(t)
        dl = len(t) or 1
        score = 0.0
        for term in q:
            if term not in tf:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            score += idf * (tf[term] * 2.4) / (tf[term] + 1.4 * (1 - 0.75 + 0.75 * dl / avgdl))
        scores.append(score)
    return scores


def rrf(rankings: Sequence[Sequence[int]], k: int = 60) -> dict[int, float]:
    fused: dict[int, float] = {}
    for ranking in rankings:
        for rank, idx in enumerate(ranking):
            fused[idx] = fused.get(idx, 0.0) + 1.0 / (k + rank + 1)
    return fused


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=False))


# --------------------------------------------------------------------------- search
def _is_pg(db: AsyncSession) -> bool:
    return db.bind is not None and db.bind.dialect.name == "postgresql"


async def nearest(db: AsyncSession, model: Any, vec: list[float], *, k: int = 40, where: Sequence[Any] = (),
                  column: Any = None) -> list[tuple[Any, float]]:
    """``k`` nearest rows by cosine similarity (PostgreSQL HNSW, or Python on SQLite)."""
    col = column if column is not None else model.embedding
    if _is_pg(db):
        await db.execute(text("SET LOCAL hnsw.ef_search = 120"))
        dist = col.cosine_distance(vec).label("dist")
        stmt = select(model, dist).where(col.is_not(None))
        for clause in where:
            stmt = stmt.where(clause)
        rows = (await db.execute(stmt.order_by(dist).limit(k))).all()
        return [(row[0], 1.0 - float(row[1])) for row in rows]
    stmt = select(model, col).where(col.is_not(None))
    for clause in where:
        stmt = stmt.where(clause)
    rows = (await db.execute(stmt.limit(5000))).all()
    scored = []
    for row, emb in rows:
        if emb is None:
            continue
        scored.append((row, cosine(vec, list(emb))))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:k]


#: Content is encrypted, so exact words cannot be searched in SQL: the most recent rows are read and scored instead
RECENT_LEXICAL_ROWS = 300
LEXICAL_HITS_MAX = 30


async def _recent_rows(db: AsyncSession, model: Any, where: Sequence[Any], recent: Any) -> Sequence[Any]:
    stmt = select(model)
    for clause in where:
        stmt = stmt.where(clause)
    order = recent if recent is not None else model.id.desc()
    return (await db.execute(stmt.order_by(order).limit(RECENT_LEXICAL_ROWS))).scalars().all()


async def _exact_word_hits(db: AsyncSession, model: Any, query: str, vec: list[float], *,
                           text_of: Callable[[Any], str], where: Sequence[Any], recent: Any,
                           known: set[Any]) -> list[tuple[Any, float]]:
    """Recent rows that share words with the query but were not among the nearest vectors - a rare name or code word
    ("Bluefin-7") means little to the embedder, and with many rows the nearest 40 crowded such messages out.
    Returned with their real similarity."""
    rows = [r for r in await _recent_rows(db, model, where, recent) if r.id not in known]
    if not rows:
        return []
    scores = lexical_scores(query, [text_of(r) for r in rows])
    best = sorted((i for i, s in enumerate(scores) if s > 0), key=lambda i: scores[i], reverse=True)
    hits = [rows[i] for i in best[:LEXICAL_HITS_MAX]]
    if not hits:
        return []
    sims = {r.id: sim for r, sim in await nearest(db, model, vec, k=len(hits),
                                                  where=[*where, model.id.in_([r.id for r in hits])])}
    return [(r, sims.get(r.id, 0.0)) for r in hits]


async def hybrid_search(db: AsyncSession, model: Any, query: str, *, task: str = "search",
                        text_of: Callable[[Any], str], k: int = 8, where: Sequence[Any] = (),
                        recent_fallback: Any = None, boost: Callable[[Any], float] | None = None,
                        min_score: float = 0.0, use_rerank: bool = True) -> list[tuple[Any, float]]:
    """Vector candidates + BM25 re-scoring fused with RRF. Returns ``[(row, score)]`` best first."""
    vec = await embed_query(query, task)
    candidates: list[tuple[Any, float]] = []
    if vec is not None:
        candidates = await nearest(db, model, vec, k=max(40, k * 4), where=where)
        if candidates:
            candidates += await _exact_word_hits(db, model, query, vec, text_of=text_of, where=where,
                                                 recent=recent_fallback, known={r.id for r, _ in candidates})
    if not candidates:
        rows = await _recent_rows(db, model, where, recent_fallback)
        candidates = [(r, 0.0) for r in rows]
    if not candidates:
        return []
    texts = [text_of(r) for r, _ in candidates]
    lex = lexical_scores(query, texts)
    vec_rank = sorted(range(len(candidates)), key=lambda i: candidates[i][1], reverse=True)
    # only rows that share a word with the query rank by words: counting the others too gave them credit for nothing
    # and buried the one exact match below them
    lex_rank = sorted((i for i in range(len(candidates)) if lex[i] > 0), key=lambda i: lex[i], reverse=True)
    rankings = [vec_rank, lex_rank] if vec is not None else [lex_rank]
    fused = rrf(rankings)
    results = []
    for i, base in fused.items():
        if vec is None and lex[i] <= 0:
            continue
        score = base + (boost(candidates[i][0]) if boost else 0.0)
        sim = candidates[i][1]
        if vec is not None and sim < min_score and lex[i] <= 0:
            continue
        results.append((candidates[i][0], score, sim))
    results.sort(key=lambda x: x[1], reverse=True)
    if use_rerank and len(results) > 2:
        head = results[:min(20, len(results))]
        scores = await rerank(query, [text_of(r) for r, _, _ in head])
        if scores is not None:
            order = sorted(range(len(head)), key=lambda i: (scores[i], head[i][1]), reverse=True)
            results = [head[i] for i in order] + results[len(head):]
    return [(r, sim if vec is not None else s) for r, s, sim in results[:k]]


#: Interactive budget for the cross-encoder. Under heavy chat load the reranker shares the GPU with Gemma; waiting
#: longer than this made memory search slow (stress run: p95 9.2 s) - the RRF order is used instead.
RERANK_TIMEOUT_S = 2.5


async def rerank(query: str, docs: list[str], *, gpu_only: bool = True,
                 timeout: float = RERANK_TIMEOUT_S) -> list[float] | None:
    """Cross-encoder relevance scores (Qwen3-Reranker via llama-server --reranking), or None when the reranker is
    not running, only on the CPU (too slow for interactive search) or slower than ``timeout``."""
    import httpx

    if not docs:
        return None
    try:
        from app.services.model_manager import get_manager

        rt = get_manager().runtimes.get("rerank")
    except Exception:  # noqa: BLE001 - failsafe: never break the caller
        return None
    if rt is None or rt.state != "running" or (gpu_only and rt.device != "gpu"):
        return None
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            r = await client.post(f"{rt.base}/v1/rerank", headers={"Authorization": f"Bearer {rt.key}"},
                                  json={"query": query, "documents": [d[:2000] for d in docs], "top_n": len(docs)})
        data = r.json()
        scores = [0.0] * len(docs)
        for item in data.get("results", []):
            scores[int(item["index"])] = float(item.get("relevance_score", 0.0))
        return scores
    except Exception:
        logger.debug("rerank failed", exc_info=True)
        return None
