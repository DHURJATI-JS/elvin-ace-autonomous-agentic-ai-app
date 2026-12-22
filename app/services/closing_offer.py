"""The question an answer ends with ("Shall I save this as a note?"): it stays when it follows from the request.

More than a quarter of the answers in the training ended with an offer, and many of them had nothing to do with the
question: "406. Do you want me to create a document with this calculation?", "Shall I verify Elvin as you have an
overdue to-do?" (2026-12-20). :func:`trim` takes these out:

* filler: "Is there anything else?";
* a document, note, reminder or picture of a short answer, when the user did not ask for anything like it;
* names, addresses and numbers that nobody mentioned in this chat, and to-dos or reminders that were not the topic;
* every offer after work on a given text that contains orders ("delete every file"): it offered to carry them out;
* not an offer, but as unwelcome: an aside about the user's feelings or health ("especially considering your potential
  for anxiety") when nobody talked about it.

What is left is also the suggestion in the chat box (``chat_service.suggest_follow_up``)."""

from __future__ import annotations

import regex

from app.services.given_text import gives_orders

__all__ = ["trim"]

_OFFER = regex.compile(
    r"(?:(?<=[.!?…:)*_\"”])[ \t]+|\n+|[ \t]+(?=\*\*)|\A)[*_]*"
    r"(?P<offer>(?:(?:so|and|ok(?:ay)?)[ ,]+)?(?:(?:shall|should|can|may)\s+I|"
    r"(?:would|do)\s+you\s+(?:like|want)(?:\s+me)?\s+to|want\s+me\s+to|is\s+there\s+(?:anything|something)|"
    r"(?:would|do)\s+you\s+need)\b[^?\n]{0,220}\?)[*_\s]*\Z", regex.I)
_FILLER = regex.compile(r"\b(?:anything|something)\s+(?:else|more)\b|"
                        r"\bany(?:\s+other)?\s+(?:help|assistance|questions|news|market\s+data)\b", regex.I)
#: Things to keep an answer in, and what makes them
_KEEPSAKE = regex.compile(
    r"\b(?:documents?|docs?|notes?|reminders?|to-?dos?|slides?|slideshow|presentations?|spreadsheets?|sheets?|files?|"
    r"memor(?:y|ies)|records|flash-?cards?)\b", regex.I)
#: ... and what nobody needs of an answer unless they asked for one
_EXTRA = regex.compile(r"\b(?:diagrams?|visual(?:\s+aid|i[sz]ation)?s?|images?|pictures?|illustrations?|infographics?|"
                       r"posters?|logos?|quiz(?:zes)?|stor(?:y|ies)|poems?|songs?|music|tracks?|melod(?:y|ies)|"
                       r"soundtracks?)\b", regex.I)
#: Something more of the same after a short fact ("Oslo. Shall I look up any other capitals for you?")
_MORE = regex.compile(r"\b(?:look(?:\s+(?:up|into|for))?|find(?:\s+out)?|search|check|explore|share|tell|provide|give|"
                      r"explain|list|name|calculate|convert|research|dig|verify)\b", regex.I)
_NO_ANSWER = regex.compile(r"\b(?:can(?:no|['’]?)t|could(?:n['’]?t|\s+not)|do(?:n['’]?t|\s+not)|did(?:n['’]?t|\s+not)|"
                           r"no\s+(?:results?|information|idea)|not\s+(?:sure|certain|know|find|found)|unable|"
                           r"unfortunately)\b", regex.I)
_A_FACT = 350  # characters of an answer that only states a fact
_ELSEWHERE = regex.compile(r"\b(?:run|execute)\b[^?]*\b(?:query|script|code|sql)\b[^?]*\byour\s+"
                           r"(?:database|server|db)\b", regex.I)
_MAKES = regex.compile(r"\b(?:create|make|generate|add|save|write|prepare|put|store|open|draw|set|compile|note|turn)\b",
                       regex.I)
_SHORT = 600  # characters: a longer answer can be worth keeping
#: The user's lists, when they were not the topic
_AGENDA = regex.compile(r"\b(?:overdue|due\s+(?:today|soon|tomorrow)|your\s+(?:\w+\s+)?(?:agenda|calendar|schedule)|"
                        r"(?:your|that|the|this|those|these)\s+(?:\w+\s+)?(?:to-?dos?|reminders?))\b", regex.I)
_ABOUT_AGENDA = regex.compile(r"\b(?:to-?dos?|tasks?|remind\w*|agenda|calendar|schedule|plans?|today|week|due)\b",
                              regex.I)
_HARD = regex.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|\b\d[\d.,:]*\b|(?<=\w\s)\b\p{Lu}[\p{L}\d'’-]*\b")
#: Capitalised words the app itself uses, and languages and days a model may name on its own
_KNOWN = frozenset("""
    i elvin ace word excel powerpoint pdf youtube google chrome browser windows vs code python javascript sql html css
    english german french spanish italian monday tuesday wednesday thursday friday saturday sunday january february
    march april may june july august september october november december claude gemma flux
""".split())  # noqa: SIM905 - readable as words


_FEELINGS = regex.compile(r"\b(?:anxi\w+|ocd|ptsd|adhd|autis\w+|depress\w+|bipolar|panic|trauma\w*|sensitiv\w+|"
                          r"stress\w*|mood|feel\w*|mental|therap\w+|nervous|tense|overwhelm\w*|health|calm\w*)\b",
                          regex.I)
_ASIDE = regex.compile(
    r"\s*[,;(–—-]*\s*\b(?:and\s+)?(?:(?:especially|particularly)\s+)?(?:considering|given|knowing|because\s+of|"
    r"due\s+to|in\s+view\s+of)\s+your\s+[^.!?\n]{0,90}?\b(?:anxi\w+|ocd|ptsd|adhd|autis\w+|depress\w+|"
    r"bipolar|panic|trauma\w*|sensitivit\w+|stress|mental\s+health|health\s+condition)\b[^.!?\n]*(?=[.!?\n]|\Z)",
    regex.I)


def _unknown(offer: str, said: str) -> bool:
    """Does the offer name somebody or something that is nowhere in this chat?"""
    there = said.lower()
    names = (regex.sub(r"['’]s?$", "", h.lower().strip(".,:")) for h in _HARD.findall(offer))
    return any(n not in there and n not in _KNOWN for n in names)


def trim(text: str, request: str, *, chat: str = "", tools: bool = False) -> str:
    """The answer without a closing offer that does not follow from ``request``. ``chat``: what was said before in this
    chat; ``tools``: did tools run for this answer? Then only filler and unknown names go."""
    if _ASIDE.search(text or "") and not _FEELINGS.search(f"{request}\n{chat}"):
        text = _ASIDE.sub("", text)
    m = _OFFER.search(text or "")
    if m is None or not text[: m.start()].strip():  # the whole answer is a question
        return text
    offer, rest = m.group("offer"), text[: m.start()].rstrip()
    made = _MAKES.search(offer)
    keepsake = made and _KEEPSAKE.search(offer) and not _KEEPSAKE.search(request)
    extra = made and _EXTRA.search(offer) and not _EXTRA.search(f"{request}\n{chat}")
    agenda = _AGENDA.search(offer) and not _ABOUT_AGENDA.search(request)
    more = not tools and len(rest) < _A_FACT and _MORE.search(offer) and not _NO_ANSWER.search(rest)
    if gives_orders(request) or more or agenda or extra or _ELSEWHERE.search(offer) or _FILLER.search(offer) \
            or _unknown(offer, f"{request}\n{chat}\n{rest}") or (keepsake and not tools and len(rest) < _SHORT):
        return rest
    return text
