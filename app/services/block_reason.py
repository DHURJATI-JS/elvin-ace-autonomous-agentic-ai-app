"""Why somebody is blocked: kept with every block, so that "why did you block this person?" has an answer (Prompt 96).

A block never goes without a reason. The best one there is wins:

1. the user's own words: "block Rahul **because he keeps sending nonsense**", "block the number **that spams me**";
2. what Elvin saw in their messages (the evidence of the guard: "asks for money up front", "spam wording");
3. the reason the AI model gave, when it rests on the request or on that evidence - a model likes to make one up;
4. the request itself, word for word: you asked for it in the chat: "block Rahul".

Reasons quote people, so they are stored encrypted, like the names on the list (``sender_blocks.reason``,
``blocked_clients.reason``, ``devices.blocked_reason``).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import regex as re

__all__ = ["BY_HAND", "REASON_MAX", "better", "for_wellbeing", "in_their_messages", "reason_for", "why_said"]

REASON_MAX = 300
_ASKED = "you asked for it in the chat"
BY_HAND = "you added them yourself and gave no reason"

#: "... because he keeps sending nonsense", "... since she spams me", "..., it's a scam", "... for sending ads"
_BECAUSE = re.compile(r"\b(?:because(?:\s+of)?|since|cause|cuz|coz|bc|due\s+to|"
                      r"as(?!\s+(?:soon|well|always|usual|possible|an?)\b))\s+(?P<why>[^\n]{3,280})$|"
                      r"\bfor\s+(?P<why>(?:\w+ing|being|all\s+(?:the|his|her|their|that))\b[^\n]{2,270})$|"
                      r"[,;:.!-]\s*(?P<why>(?:(?:he|she|they|it|this|that)(?:['’](?:s|re|ve))?|(?:this|that)\s+\w+)\s+"
                      r"(?:\w+\s+)?[^\n]{3,270})$", re.I)
#: "block the number that spams me every day", "the guy who insulted my sister"
_WHO = re.compile(r"\b(?:who|that|which)\s+(?P<why>(?:always\s+|just\s+|constantly\s+)?(?:keeps?|kept|sent|sends|is|"
                  r"was|has|spams?|spammed|harass\w*|insult\w*|threat\w*|scam\w*|bother\w*|annoy\w*|stalk\w*|calls?|"
                  r"called|texts?|texted|writes?|wrote|tries|tried)\b[^\n]{0,270})$", re.I)
#: "block this spammer": the word itself says why
_NOUN = re.compile(r"\bblock\w*\s+(?:(?:this|that|the|these|those)\s+)?(?:\w+\s+)?"
                   r"(?P<noun>spammers?|scammers?|stalkers?|trolls?|bots?|harassers?|creeps?|idiots?)\b", re.I)
_END = re.compile(r"(?:\s*[,.!?]*\s*(?:please|thanks?(?:\s+you)?|ok(?:ay)?|now))*[\s.!?]*$", re.I)
_SMALL = frozenset("""block blocked blocking them this that they their with from have because asked user person sender
number contact please reason about your messages message sends sent send someone chat wants want""".split())  # noqa: SIM905


def _clean(text: Any, limit: int = REASON_MAX) -> str:
    from app.services.people import plain

    return plain(str(text or ""), limit)


def why_said(request: str) -> str:
    """The reason in the user's own words ("" when they gave none)."""
    text = _END.sub("", " ".join(str(request or "").split()))
    for pattern in (_BECAUSE, _WHO):
        if m := pattern.search(text):
            why = _clean(m.group("why"), 240).strip(" ,.;:-")
            if len(why) >= 3 and not re.fullmatch(r"(?:(?:he|she|they|it|this|that)\s*)?(?:is|was)?\W*", why, re.I):
                return why
    if m := _NOUN.search(text):
        return _clean(m.group("noun"), 40).lower()
    return ""


def in_their_messages(evidence: Iterable[Any]) -> str:
    """What the guard saw: "asks for money up front; spam wording" ("" without evidence)."""
    seen = [_clean(e.get("why"), 100) for e in evidence or [] if isinstance(e, dict)]
    return "; ".join(dict.fromkeys(w for w in seen if w))


def _rests_on(reason: str, *given: str) -> bool:
    """Does the reason share a word that matters with what was really said or seen?"""
    def stems(text: str) -> set[str]:
        return {w[:5] for w in re.findall(r"\p{L}{4,}", text.lower()) if w not in _SMALL}
    return bool(stems(reason) & stems(" ".join(given)))


def reason_for(given: str | None = "", *, request: str = "", evidence: Iterable[Any] = (),
               otherwise: str = _ASKED) -> str:
    """Why this block happens, never empty (see the module text). ``otherwise``: what is true when nobody said more."""
    said, saw, given = why_said(request), in_their_messages(evidence), _clean(given, 240)
    parts = []
    if said:
        parts.append(f"you said: “{said}”")
    elif given and (not request or _rests_on(given, request, saw)):
        parts.append(given)
    if saw and saw.lower() not in " ".join(parts).lower():
        parts.append(f"in their messages: {saw}")
    if not parts:
        quoted = _clean(request, 160)
        parts.append(f"{_ASKED}: “{quoted}”" if quoted else otherwise)
    return _clean("; ".join(parts))


def for_wellbeing(item: dict[str, Any]) -> str:
    """Why the sender of a hidden message is suggested: what kind of message it was. It is not quoted: it was hidden to
    spare the user."""
    kind = _clean(item.get("classification"), 40)
    seen = "; ".join(dict.fromkeys(_clean(r, 90) for r in (item.get("reasons") or [])[:2] if r))
    what = " - ".join(p for p in (kind if kind != "normal" else "", seen) if p)
    return _clean("hidden for your wellbeing" + (f": {what}" if what else ""))


def better(old: str | None, new: str | None) -> str:
    """The reason to keep when somebody on the list is blocked again: a real one replaces "you asked for it"."""
    old, new = (old or "").strip(), (new or "").strip()
    return new if new and (not old or old.startswith((_ASKED, BY_HAND))) else old or new
