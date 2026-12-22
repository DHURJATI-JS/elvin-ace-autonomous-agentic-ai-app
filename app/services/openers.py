"""The answer begins with the answer, not with "Okay, ..." or "Certainly!".

One answer in seven of the training began like that (2026-12-20). :func:`strip` takes such a word away, :func:`stream`
does it while the answer is still being written, so it never appears on the screen. A greeting by the name or title the
user wants ("Okay, Captain. ...") and an answer that is nothing but the word stay as they are."""

from __future__ import annotations

from collections.abc import AsyncIterator

import regex

__all__ = ["stream", "strip"]

_OPENER = regex.compile(
    r"\A\s*(?:ok(?:ay)?|alright|all\s+right|sure(?:\s+thing)?|certainly|absolutely|of\s+course|got\s+it|great|no\s+problem)"
    r"(?:\s*[,!.:]+\s*|\s+[-–—]\s+)(?!\p{L}+[.!,:]|$)(?=[\p{L}\d*_\[(\"“'‘`])", regex.I)
#: Letters after which it is certain whether an answer begins with such a word
ENOUGH = 40


def strip(text: str) -> str:
    """``text`` without its opening filler word; the next word gets its capital letter."""
    m = _OPENER.match(text or "")
    if m is None:
        return text
    rest = text[m.end():]
    first = regex.search(r"[\p{L}\d]", rest)
    if first is None:
        return text
    return rest[:first.start()] + rest[first.start()].upper() + rest[first.start() + 1:]


async def stream(pieces: AsyncIterator[str]) -> AsyncIterator[str]:
    """The same pieces; only the first ones are held back until it is clear how the answer begins."""
    held: str | None = ""
    async for piece in pieces:
        if held is None:
            yield piece
            continue
        held += piece
        if len(held) >= ENOUGH or "\n" in held.strip():
            yield strip(held)
            held = None
    if held:
        yield strip(held)
