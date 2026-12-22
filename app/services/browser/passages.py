"""Which parts of a long page speak to a question.

A model reads a few thousand characters of a page at most, and what was asked for is often further down: the
``json.dumps`` entry of a manual, the earthquake in a city's article, the one line about delivery in an FAQ. These
functions choose the paragraphs by the question's words:

* rare words of the question count more than words the whole page is full of;
* a heading, an FAQ question or the first line of an entry passes its score on to the text right under it, which
  seldom repeats the words;
* a price counts when the question asks for one ("how much"), a date when it asks "when".

Used for the answers from the web (app/services/web_sources.py), by the tools that read a page (``browser.read``,
``web.fetch``: :func:`further_down`) and by the chat panel of the built-in browser (page_context.py). The text of a
page stays DATA: nothing here interprets it.
"""

from __future__ import annotations

import math

import regex

__all__ = ["FURTHER_CHARS", "blocks", "further_down", "lead", "scores", "terms"]

#: How much of a long page the read tools add from further down.
FURTHER_CHARS = 3000
#: A paragraph up to this long that is no finished sentence is a heading, a question or the first line of an entry.
HEADING_CHARS = 240
#: The first paragraph at least this long is the page's introduction.
LEAD_CHARS = 160
#: What a heading passes on to the next paragraph, and that one (when it is as short) to the one after it.
PASSED_ON = 0.6
#: Only paragraphs about as close to the question as the best one of the page are worth their room.
CLOSE_TO_BEST = 0.4

_WORD = regex.compile(r"[\p{L}\p{N}]{3,}|\d+")
_STOP_WORDS = """the and for are was were has have had not but you your with this that these those from they them their
its it's what which who whom whose when where why how can could would should will shall does did done about into than
then there here page site website article text tell give show please also just more most some any all explain summarize
summarise summary main point points key facts mean means say says said open read look find search web our his her get
got let know want need use used using"""
_STOP = frozenset(_STOP_WORDS.split())
#: An address in the question names the page, not what is asked about ("json.dumps" is no address).
_ADDRESS = regex.compile(r"https?://\S+|\b(?:[\w-]+\.)+(?:com|org|net|edu|gov|int|info|io|dev|app|ai|co|me|tv|news|"
                         r"wiki|uk|in|de|fr|es|it|pt|nl|eu|us|ca|au|nz|jp|lk|ch|at|be|se|no|dk|fi|pl|br)\b(?:/\S*)?",
                         regex.I)
#: What a passage looks like that answers a question about money or dates, whatever words the page uses for it.
_LOOKS = (
    (regex.compile(r"\b(?:prices?|costs?|expensive|cheap\w*|fees?|pay|paid|how\s+much)\b", regex.I),
     regex.compile(r"[$€£¥₹]\s?\d|\b\d[\d.,]*\s?(?:usd|eur|gbp|inr|dollars?|euros?|pounds?|rupees?|credits?)\b|"
                   r"\b(?:prices?|costs?|fees?)\b", regex.I)),
    (regex.compile(r"\b(?:when|dates?|day|year|deadline|how\s+(?:old|long|recent))\b", regex.I),
     regex.compile(r"\b(?:19|20)\d{2}\b|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d|"
                   r"\b\d+\s+(?:years?|months?|weeks?|days?|hours?)\b", regex.I)),
    (regex.compile(r"\bhow\s+many\s+(?:people|residents|inhabitants)\b|\bpopulation\b|\bhow\s+(?:big|large)\b",
                   regex.I),
     regex.compile(r"\b(?:populations?|inhabitants|residents)\b", regex.I)),
)
_SENTENCE = regex.compile(r"[\p{Ll}\p{Lo}\p{N})\]][.!?।。](?:[\s\[\"”)]|$)")
#: An entry of a reference list repeats the words of the page without saying anything.
_REFERENCE = regex.compile(r"^\W*[↑^]|\bRetrieved\s+\d|\bArchived\s+from\b|\bISBN\b|\bdoi:")


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith("ss") else word


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text or "")}


def terms(text: str) -> set[str]:
    """The words of ``text`` that say what it is about, without a plural s."""
    return {_stem(w) for w in _words(text) if w not in _STOP}


def blocks(text: str, size: int = 700) -> list[str]:
    """The paragraphs of a page; a longer one (a list, a table) is split at the end of a sentence or a line."""
    out: list[str] = []
    for para in regex.split(r"\n\s*\n", text or ""):
        para = para.strip()
        while len(para) > size:
            cut = max(para.rfind(". ", 0, size) + 1, para.rfind("\n", 0, size), size // 2)
            out.append(para[:cut].strip())
            para = para[cut:].strip()
        if para:
            out.append(para)
    return out


def lead(parts: list[str]) -> int | None:
    """The first real paragraph of a page (not its menu, title or table of facts): it says what the page is about."""
    return next((i for i, p in enumerate(parts[:80]) if len(p) >= LEAD_CHARS and "|" not in p[:80]
                 and _SENTENCE.search(p)), None)


def scores(parts: list[str], question: str) -> list[float]:
    """How much each paragraph speaks to ``question`` (0 = not at all), see the module text."""
    question = question or ""
    asked = {w for w in _words(_ADDRESS.sub(" ", question)) if w not in _STOP}
    looks = [passage for asks, passage in _LOOKS if asks.search(question)]
    have = [_words(p) for p in parts]
    stems = [{_stem(w) for w in words} for words in have]
    weight = {w: 0.1 + math.log((1 + len(parts) / n) / 2)  # next to nothing for a word that is everywhere
              for w in asked if (n := sum(_stem(w) in s for s in stems))}
    out: list[float] = []
    for i, part in enumerate(parts):
        own = sum(v * (1.5 if w in have[i] else 1.0) for w, v in weight.items() if _stem(w) in stems[i])
        own += sum(1.0 for rx in looks if rx.search(part))
        if _REFERENCE.search(part):
            own *= 0.3
        if i and len(parts[i - 1]) <= HEADING_CHARS and not parts[i - 1].endswith((".", "!", "।", "。", "”", '"')):
            own += PASSED_ON * out[i - 1]
        out.append(own)
    return out


def further_down(text: str, question: str, start: int, limit: int = FURTHER_CHARS) -> str:
    """What a page says about ``question`` after its first ``start`` characters (the part a tool returns), in page
    order and within ``limit``; "" when nothing there is about as close to it as the best part of the page."""
    head, rest = blocks((text or "")[:start]), blocks((text or "")[start:])
    if not rest or not (question or "").strip():
        return ""
    marks = scores(head + rest, question)
    least, marks = max(marks) * CLOSE_TO_BEST, marks[len(head):]
    if least <= 0:
        return ""
    chosen: set[int] = set()
    used = 0
    for i in sorted(range(len(rest)), key=lambda n: (-marks[n], n)):
        if marks[i] < least:
            break
        if used + len(rest[i]) + 6 <= limit:
            chosen.add(i)
            used += len(rest[i]) + 6
    out: list[str] = []
    for i in sorted(chosen):
        if out and i - 1 not in chosen:
            out.append("[…]")
        out.append(rest[i])
    return "\n\n".join(out)
