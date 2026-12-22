"""Built-in skill handler ``model-delegation``: "ask Codex to…", "have the local llama summarise…", "compare with
Gemini".

Inputs (skills/builtin/model-delegation.md): optional ``model``, ``prompt``, ``folder``; the planner adds ``request``
(the user's full message). The model is the ``model`` input when it names a registered entry, else the registered
name or alias found in the request (longest match). The prompt is the ``prompt`` input, else the request without
the "ask <model> to" / "compare with <model>" part. "Which models can you command?" lists them. The call itself is
``models.ask`` (app/skills/models_tools.py): local API models answer at once, everything else asks the user first.
"""

from __future__ import annotations

import re
from typing import Any

from app.db.session import get_sessionmaker
from app.services import model_registry as reg
from app.skills import routing
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext, ToolError
from app.skills.tools import call as tool_call


def _phrase_re(phrase: str) -> str:
    return r"\s+".join(re.escape(p) for p in phrase.split())


def extract_prompt(text: str, phrase: str) -> str:
    """The task without the delegation words: "ask codex to fix X" -> "fix X"; "X, using gemini" -> "X"."""
    text = str(text or "").strip()
    if not phrase:
        return text
    asks = routing.rules("model-delegation").phrases
    lead = asks["lead"].pattern  # "please ask ..."
    name = _phrase_re(phrase.lower())
    tail = r"(?:\s+(?:model|cli|agent|ai))?"
    m = re.match(lead + name + tail + r"\s*(?:to\s+|and\s+|[:,;\-–—]\s*|please\s+)?(.*)$", text, re.I | re.S)
    if m:
        return m.group(1).strip()
    if asks["compare"].search(text):  # "compare your answer with gemini: <question>", "<question> - compare with ..."
        cleaned = re.sub(r"\b(?:and\s+)?compare\b(?:\s+(?:it|this|that|your\s+answer|the\s+answer|answers))?\s+"
                         r"(?:with|to|against)\s+(?:the\s+|my\s+)?" + name + tail + r"\s*[:,.!?-]*", " ", text,
                         flags=re.I)
        return " ".join(cleaned.split()).strip(" ,;:-") or text
    trailing = re.sub(r"[\s,]*(?:using|with|via|through|on|in|by|from)\s+(?:the\s+|my\s+)?" + name + tail
                      + r"\s*[.!?]*\s*$", "", text, flags=re.I)
    if trailing != text:
        return trailing.strip()
    return " ".join(re.sub(r"(?<![\w])" + name + r"(?![\w])", " ", text, flags=re.I).split()) or text


def asks_for_list(text: str) -> bool:
    """"Which AI models can you command?", not "ask ... which models exist"."""
    asks = routing.rules("model-delegation").phrases
    return bool(asks["list"].search(text)) and not asks["lead"].match(text)


@skill_handler("model-delegation")
async def run(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    request = str(args.get("request") or "").strip()
    async with get_sessionmaker()() as db:
        entries = await reg.all_entries(db, enabled_only=True)
        await db.commit()
    asked_for = str(args.get("model") or "").strip()
    entry, phrase = None, ""
    if asked_for:
        wanted = reg.norm_name(asked_for)
        entry = next((e for e in entries if wanted in [reg.norm_name(n) for n in [e.name, *(e.aliases or [])]]),
                     None)
        phrase = asked_for if entry is not None else ""
    if not asked_for and asks_for_list(request):
        return await tool_call("models.list", ctx, {})  # "which AI models can you command?"
    if entry is None:
        entry, phrase = reg.find_in_text(request or str(args.get("prompt") or ""), entries)
    if entry is None:
        names = ", ".join(e.name for e in entries)
        return {"ok": False, "retryable": False,
                "error": f"Which model should I ask? Registered: {names}." if names else
                         "No other AI models are registered yet - add one under Settings → AI models the assistant "
                         "can command."}
    prompt = str(args.get("prompt") or "").strip()
    if not prompt or prompt == request or routing.rules("model-delegation").phrases["lead"].match(prompt):
        text = prompt or request
        for name in dict.fromkeys([phrase, entry.name, *(entry.aliases or [])]):  # whichever name the text used
            found = extract_prompt(text, name) if name else text
            if found != text:
                prompt = found
                break
        else:
            prompt = text
    if not prompt or reg.norm_name(prompt) == reg.norm_name(phrase):
        return {"ok": False, "retryable": False, "error": f"What should {entry.name} do? Say the task too."}
    call: dict[str, Any] = {"name": entry.name, "prompt": prompt}
    if args.get("folder") and entry.kind == "cli":
        call["folder"] = str(args["folder"])
    try:
        return await tool_call("models.ask", ctx, call)
    except ToolError as exc:
        return {"ok": False, "retryable": False, "error": str(exc)[:500]}
