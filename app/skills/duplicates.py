"""No two skills of the same kind: is a new skill (uploaded, imported or drafted by the AI) already covered by an
installed one?

Two skills are the same kind when
* they share a name or alias: the name or title without filler words, numbers and word order ("web-navigator-2",
  "My web navigator" and "Navigator web" are all *web navigator*), or
* they have the same purpose: the same requests would call both (their triggers overlap strongly) AND their
  descriptions say nearly the same thing.

Descriptions are compared with the app's own helpers (app/services/vectors.py): the embedding model's cosine
similarity when it is reachable, and a BM25 word match that always works. Both conditions are needed, so two skills
that merely share a topic (a price tracker and a market analyst) can live side by side. The thresholds were measured
on every pair of built-in skills and on reworded copies of them (tests/test_skill_duplicates.py keeps that check).
"""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import regex

from app.services import vectors

__all__ = ["Match", "aliases", "find", "measure", "purpose_text"]

#: Triggers overlap strongly from here (0 = no request calls both skills, 1 = every request does). Measured: different
#: skills stay below 0.32, reworded copies reach 0.73 and more.
TRIGGERS = 0.45
#: ... and the descriptions say nearly the same thing: the embedding model's cosine (measured with the shipped model:
#: different skills stay below 0.86, reworded copies reach 0.90 and more), or the BM25 word match relative to a perfect
#: copy (different skills with strong triggers stay below 0.10, reworded copies reach 0.22 and more).
SAME_MEANING = 0.87
SAME_WORDS = 0.18
#: Nearly the same text needs less trigger overlap (a copy with new trigger words is still a copy).
COPY_MEANING = 0.93
COPY_WORDS = 0.80
COPY_TRIGGERS = 0.15

_FILLER = frozenset(("skill", "skills", "my", "our", "the", "a", "an", "new", "custom", "auto", "copy", "of", "elvin",
                     "ace", "version", "standalone", "better", "simple", "easy"))
_PART = regex.compile(r"[\p{L}\p{N}]+")
_NUMBER = regex.compile(r"^v?\d+$")


@dataclass
class Match:
    """An installed skill that is the same kind as the new one."""

    name: str
    title: str
    version: str
    builtin: bool
    why: str  # "name" | "purpose"
    triggers: float = 0.0
    meaning: float | None = None  # cosine of the embeddings (None: the embedder was not reachable)
    words: float = 0.0

    def reason(self) -> str:
        if self.why == "name":
            return "it has the same name"
        return "the same requests would call both, and their descriptions say nearly the same thing"


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith("ss") else word


def _alias(text: str) -> frozenset[str]:
    words = [_stem(w) for w in _PART.findall(regex.sub(r"(?<=\p{Ll})(?=\p{Lu})", " ", text or "").lower())]
    kept = [w for w in words if w not in _FILLER and not _NUMBER.match(w)]
    return frozenset(kept or words)


def aliases(manifest: dict[str, Any]) -> set[frozenset[str]]:
    return {a for a in (_alias(manifest.get("name", "")), _alias(manifest.get("title", ""))) if a}


def purpose_text(manifest: dict[str, Any]) -> str:
    return f"{manifest.get('title', '')}. {manifest.get('summary', '')} {manifest.get('description', '')}"


def _requests(manifest: dict[str, Any]) -> list[str]:
    """Requests this skill is for: its trigger phrases and its example prompts."""
    triggers = manifest.get("triggers") or {}
    return [*(triggers.get("keywords") or []), *(e.get("prompt", "") for e in manifest.get("examples") or [])]


def _matcher(manifest: dict[str, Any]) -> list[Any]:
    """A skill's triggers as compiled patterns: one for all keywords (whole words, as LoadedSkill.trigger_score matches
    them) and its own patterns. One compile per skill keeps the check fast with a hundred skills installed."""
    triggers = manifest.get("triggers") or {}
    keywords = [regex.escape(k) for k in triggers.get("keywords") or [] if k]
    out = [regex.compile(rf"(?<!\w)(?:{'|'.join(keywords)})(?!\w)", regex.I)] if keywords else []
    for pattern in triggers.get("patterns") or []:
        with contextlib.suppress(regex.error):  # refused by the integrity checks anyway
            out.append(regex.compile(pattern, regex.I))
    return out


def _calls(matcher: Sequence[Any], request: str) -> bool:
    for pattern in matcher:
        with contextlib.suppress(TimeoutError):
            if pattern.search(request[:4000], timeout=0.05):
                return True
    return False


def _share(requests: Sequence[str], matcher: Sequence[Any]) -> float:
    return sum(_calls(matcher, r) for r in requests) / len(requests) if requests else 0.0


def _words(manifest: dict[str, Any]) -> set[str]:
    return {_stem(w) for k in (manifest.get("triggers") or {}).get("keywords") or [] for w in vectors.tokens(k)}


def trigger_overlap(a: dict[str, Any], b: dict[str, Any], matcher_a: Sequence[Any] | None = None) -> float:
    """0-1: how many requests for one skill would also call the other (both directions), how many trigger words and
    how many intents they share."""
    matcher_a = matcher_a if matcher_a is not None else _matcher(a)
    crossed = (_share(_requests(a), _matcher(b)) + _share(_requests(b), matcher_a)) / 2
    words_a, words_b = _words(a), _words(b)
    words = len(words_a & words_b) / min(len(words_a), len(words_b)) if words_a and words_b else 0.0
    intents_a, intents_b = (set((m.get("triggers") or {}).get("intents") or []) for m in (a, b))
    intents = len(intents_a & intents_b) / len(intents_a | intents_b) if intents_a and intents_b else 0.0
    return 0.7 * max(crossed, words) + 0.3 * intents


def measure(new: dict[str, Any], installed: Sequence[dict[str, Any]],
            meanings: Sequence[float | None] | None = None) -> list[tuple[float, float | None, float]]:
    """``(trigger overlap, cosine or None, word match)`` of a new skill against each installed one."""
    text = purpose_text(new)
    scores = vectors.lexical_scores(text, [text, *(purpose_text(m) for m in installed)])
    own = scores[0] or 1.0
    meanings = meanings or [None] * len(installed)
    matcher = _matcher(new)
    return [(trigger_overlap(new, m, matcher), meanings[i], min(1.0, scores[i + 1] / own))
            for i, m in enumerate(installed)]


def _same_purpose(triggers: float, meaning: float | None, words: float) -> bool:
    if triggers >= TRIGGERS and (words >= SAME_WORDS or (meaning or 0.0) >= SAME_MEANING):
        return True
    return triggers >= COPY_TRIGGERS and (words >= COPY_WORDS or (meaning or 0.0) >= COPY_MEANING)


def find(new: dict[str, Any], installed: Sequence[dict[str, Any]],
         meanings: Sequence[float | None] | None = None) -> Match | None:
    """The installed skill that is the same kind as ``new`` (the closest one), or None. ``installed`` are manifests;
    ``meanings`` their cosine similarity to the new skill where the embedder measured it."""
    def match(m: dict[str, Any], why: str, **scores: Any) -> Match:
        return Match(str(m["name"]), str(m.get("title") or m["name"]), str(m.get("version") or ""),
                     bool(m.get("builtin")), why, **scores)

    mine = aliases(new)
    for m in installed:
        if mine & aliases(m):
            return match(m, "name")
    hits = [(max(words, meaning or 0.0) + triggers, i, triggers, meaning, words)
            for i, (triggers, meaning, words) in enumerate(measure(new, installed, meanings))
            if _same_purpose(triggers, meaning, words)]
    if not hits:
        return None
    _, i, triggers, meaning, words = max(hits)
    return match(installed[i], "purpose", triggers=round(triggers, 3), words=round(words, 3),
                 meaning=None if meaning is None else round(meaning, 3))
