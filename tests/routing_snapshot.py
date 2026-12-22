"""What the planner decides for a request, as plain data: the intents, whether it is a request, the tools offered, the
rule-based steps, the direct refusals. ``tests/fixtures/planner_routing.json`` holds these decisions for hundreds of
requests, recorded before every skill got its own routing (``routing`` in the skill files), so a change of a skill's
trigger words shows up as a changed decision (tests/test_skill_routing.py).

After an intended change, set the environment variable ROUTING_FIXTURE to "update" (PowerShell:
``$env:ROUTING_FIXTURE = "update"``), run ``tests/test_skill_routing.py -k recorded_decisions`` and clear it again: the
fixture is written anew, with the examples of new skills. Review the diff before you keep it.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

FIXTURE = Path(__file__).parent / "fixtures" / "planner_routing.json"

#: One call of every tool with its own words in the steps timeline, plus the variants that depend on the arguments.
LABELS: list[tuple[str, dict[str, Any]]] = [
    ("device.power", {"device": "my pc", "action": "shutdown"}), ("device.power", {"action": "restart"}),
    ("device.power", {"device": 3, "action": "hibernate"}), ("device.operate", {"app": "Notepad"}),
    ("device.operate", {"app": "Notepad", "text": "hello"}),
    ("device.operate", {"app": "Slack", "text": "hello", "submit": True}),
    ("device.command", {"device": "my pc", "action": "power", "args": {"action": "lock"}}),
    ("device.command", {"device": "Studio PC", "action": "type_text", "args": {"text": "hi"}}),
    ("device.command", {"action": "open_url", "args": {"url": "https://example.com"}}),
    ("device.command", {"action": "something_else"}), ("extension.command", {"action": "page.read"}),
    ("extension.command", {"action": "tabs.close"}), ("device.run_recipe", {"recipe": "unknown"}),
    ("device.run_recipe", {"recipe": "vscode-claude-code-send", "inputs": {"message": "hi"}}),
    ("planner.trip", {"destination": "Lisbon", "days": 3}), ("market.project_savings", {"monthly": 200, "years": 5}),
]
SAMPLE = {"query": "solar panels", "url": "https://example.com/page", "title": "Weekly report", "name": "Budget.xlsx",
          "text": "Hello there", "prompt": "a red boat", "to": "sam@example.com", "symbol": "AAPL", "device": "my pc",
          "app": "Notepad", "target": "the blue button", "key": "Enter", "folder": "Reports", "version_no": 2,
          "platform": "whatsapp", "repo": "demo", "project": "shop", "category": "news", "who": "Sam", "task_id": 4,
          "content": "I like tea", "domain": "scam", "table": "Budget", "address": "spam@example.com",
          "description": "the gear icon", "instruction": "run the tests", "model": "gemini"}


def _steps(steps: list[Any]) -> list[list[Any]]:
    return [[s.tool, s.args, s.why, s.when] if getattr(s, "when", None) else [s.tool, s.args, s.why] for s in steps]


def snapshot(text: str, *, attachments: list[int] | None = None, images: list[int] | None = None) -> dict[str, Any]:
    """Every decision the planner makes for ``text`` without a model (JSON data; empty values are left out)."""
    from app.services import device_intents, planner
    from app.skills import routing

    attachments, images = list(attachments or []), list(images or [])
    intent = planner.detect_intents(text, has_images=bool(images), has_attachments=bool(attachments))
    run = SimpleNamespace(user_text=text, intent=intent, candidates=[])
    names = intent.names
    forced = planner.force_web(text, intent)
    easy = device_intents.parse(text)
    out: dict[str, Any] = {
        "intents": intent.intents, "actionable": intent.actionable, "simple": intent.simple, "route": intent.route,
        "memory_store": intent.memory_store, "research": intent.research,
        "asks_model": planner.needs_intent_fallback(text, intent),
        "tools": planner.PlanRun.candidate_tools(run) if intent.actionable else [],
        "steps": _steps(planner.rule_based_steps(intent, text, attachments, images)),
        "easy": [[s["tool"], s["args"]] for s in easy.steps] if easy is not None else [],
        "must_act": planner.PlanRun.must_act(run),
        "cannot": routing.cannot(text), "no_delete": planner.delete_without_tool(text, intent),
        "toggle": [forced.intents, forced.research],
        "query": planner._search_query(" ".join(text.split())),
        "direct": routing.direct(intent.intents, text), "knowledge": routing.knowledge(names, plan=True),
        "knowledge_answer": routing.knowledge(names), "own_research": routing.own_research(names),
        "notes": bool(routing.notes(names)),
    }
    if out["query"] == text:
        del out["query"]
    return json.loads(json.dumps({k: v for k, v in out.items() if v not in (None, False, [], "")}))


def labels() -> list[list[Any]]:
    """``[tool, args, label]``: what the steps timeline says for every tool the planner knows a label for."""
    from app.services import planner
    from app.skills.tools import TOOLS

    calls: list[tuple[str, dict[str, Any]]] = list(LABELS)
    for tool in sorted(planner.STEP_LABELS):
        if tool in TOOLS:
            props = TOOLS[tool].params.get("properties") or {}
            calls += [(tool, {k: v for k, v in SAMPLE.items() if k in props}), (tool, {})]
    return [[tool, args, planner.step_label(tool, args)] for tool, args in calls]


def load() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def save(requests: list[dict[str, Any]], known_labels: list[list[Any]]) -> None:
    """One request per line, so that a diff shows which decisions changed."""
    rows = ",\n".join(json.dumps(r, ensure_ascii=False) for r in requests)
    names = ",\n".join(json.dumps(r, ensure_ascii=False) for r in known_labels)
    FIXTURE.parent.mkdir(exist_ok=True)
    FIXTURE.write_text('{"requests": [\n' + rows + '\n],\n"labels": [\n' + names + "\n]}\n", encoding="utf-8",
                       newline="\n")
