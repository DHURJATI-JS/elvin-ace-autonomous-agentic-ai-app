"""Ghost-text completions for the editor from Qwen3-Coder (llm_router route "code": Docker Qwen first).

Local models only: the router's "code" chain ends with Claude when ANTHROPIC_API_KEY is set, but completions run
on every pause while typing - code is never sent to a cloud model for them (``cloud_llm.local_only``)."""

from __future__ import annotations

import asyncio
import re

from app.services.code import cloud_llm
from app.services.code import prompts as P
from app.services.llm_router import LLMUnavailable, StreamBroken, get_router

_FENCE = re.compile(r"^```[\w+-]*\n?|\n?```$")


def clean_completion(text: str, prefix: str, suffix: str) -> str:
    """Strip fences/echoes and keep it short (at most 6 lines, 400 characters)."""
    out = _FENCE.sub("", text or "").replace("\r\n", "\n")
    out = out.replace("<CURSOR>", "")
    last_line = prefix.rsplit("\n", 1)[-1]
    if last_line.strip() and out.startswith(last_line):
        out = out[len(last_line):]
    lines = out.split("\n")
    out = "\n".join(lines[:6])[:400]
    if suffix and out and suffix.startswith(out.strip()):
        return ""
    return out.rstrip() if "\n" in out else out


async def complete(prefix: str, suffix: str, *, path: str = "", timeout: float = 15.0) -> str:
    """The text to insert at the cursor ("" when nothing useful). Never raises for model problems."""
    prefix = prefix[-2500:]
    suffix = suffix[:800]
    if not prefix.strip():
        return ""
    messages = [{"role": "system", "content": P.AUTOCOMPLETE_SYSTEM},
                {"role": "user", "content": f"File: {path or 'untitled'}\n<code>\n{prefix}<CURSOR>{suffix}\n</code>"}]
    try:
        res = await asyncio.wait_for(cloud_llm.local_only(get_router()).chat(
            messages, route="code", effort="low", max_tokens=96, temperature=0.2), timeout=timeout)
    except (LLMUnavailable, StreamBroken, TimeoutError):
        return ""
    return clean_completion(res.text, prefix, suffix)
