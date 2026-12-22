"""A built-in skill with a Python handler does what its file says: every task it lists has a branch, and the steps it
promises really run. Found in a review: character-voice never transcribed, device-controller had no branch for "focus"
and "recipe", market-analyst promised news it never read, social-guard listed platforms it cannot scan or write to, and
skill-builder skipped its first step."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.skills import schema as S
from app.skills.tools import ToolContext
from tests.conftest import ROOT

BUILTIN = ROOT / "skills" / "builtin"


def _manifest(name: str) -> dict[str, Any]:
    return json.loads(S.split_front_matter((BUILTIN / f"{name}.md").read_text(encoding="utf-8"))[0])


HANDLED = [p.stem for p in sorted(BUILTIN.glob("*.md")) if _manifest(p.stem).get("handler")]


@pytest.fixture
def calls(monkeypatch) -> list[tuple[str, dict[str, Any]]]:
    """Tool calls are recorded instead of run."""
    from app.skills import tools

    seen: list[tuple[str, dict[str, Any]]] = []

    async def call(name: str, ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
        seen.append((name, args))
        return {"ok": True, "message": f"{name} ran"}

    monkeypatch.setattr(tools, "call", call)
    return seen


def _ctx(**extra: Any) -> ToolContext:
    said: list[str] = []

    async def log(message: str) -> None:
        said.append(message)

    return ToolContext(chat_id=1, log=log, step=log, extra={"said": said, **extra})


@pytest.mark.parametrize("name", HANDLED)
def test_every_task_a_skill_lists_has_a_branch(name):
    """An input whose values choose the steps ("task", "action", "mode"): the handler must know each value, or the
    model is offered a task that does something else or nothing."""
    from app.skills.registry import get_handler

    m = _manifest(name)
    handler = get_handler(name)
    assert handler is not None
    modules = [inspect.getmodule(handler)]
    if name == "media-generator":  # passes the mode on as it is (OVERRIDE_KEYS)
        modules.append(importlib.import_module("app.services.media.intent"))
    source = "".join(inspect.getsource(module) for module in modules)
    source += json.dumps((m.get("routing") or {}).get("names") or {})  # words the handler looks up in the skill file
    used = {step["when"]["var"] for step in m["procedure"] if step.get("when")}
    missing = [f"{prop}={value}" for prop, spec in m["inputs"]["properties"].items()
               if f"input.{prop}" in used and spec.get("enum") for value in spec["enum"]
               if value != "auto" and f'"{value}"' not in source]  # "auto": the skill decides, like without a value
    assert not missing


# ------------------------------------------------------------------------------------------------ character-voice
def test_a_recording_is_really_transcribed(calls):
    from app.skills.handlers.character_voice import detect_action, run_character_voice

    out = asyncio.run(run_character_voice(_ctx(), {"request": "transcribe my voice memo", "file_id": 21}))
    assert calls == [("voice.transcribe", {"file_id": 21})] and out["action"] == "transcribe" and out["ok"]
    calls.clear()
    asyncio.run(run_character_voice(_ctx(attachments=[5]), {"request": "what does this recording say?"}))
    assert calls == [("voice.transcribe", {"file_id": 5})]  # attached to the message
    out = asyncio.run(run_character_voice(_ctx(), {"request": "transcribe it", "action": "transcribe"}))
    assert not out["ok"] and "Attach" in out["error"]
    assert detect_action("say 'good morning' in Nova's voice") == "speak"  # the others stay as they were
    assert detect_action("talk as Nova") == "use" and detect_action("which characters do I have?") == "list"


# ------------------------------------------------------------------------------------------------ device-controller
@pytest.fixture
def device(monkeypatch, calls):
    """A paired device; what reaches it is recorded like a tool call."""
    from app.skills.handlers import device_controller

    async def pick(args: dict[str, Any], text: str):
        return SimpleNamespace(id=7, name="Studio PC", os="Windows 11"), text, None

    async def act(ctx: Any, ident: int, action: str, args: dict[str, Any]) -> dict[str, Any]:
        calls.append((action, args))
        return {"ok": True, "done": True, "summary": f"{action} done"}

    monkeypatch.setattr(device_controller, "pick_device", pick)
    monkeypatch.setattr(device_controller, "run_device_action", act)
    return device_controller


@pytest.mark.parametrize(("args", "app"), [
    ({"task": "focus", "app": "Word", "request": "show me Word"}, "Word"),
    ({"task": "focus", "request": "bring Spotify to the front"}, "Spotify"),
    ({"task": "focus", "request": "switch to the Notepad window"}, "Notepad"),
])
def test_the_focus_task_brings_the_window_to_the_front(device, calls, args, app):
    out = asyncio.run(device.run_device_controller(_ctx(), args))
    assert calls == [("focus_window", {"app": app})] and out["done"]


def test_the_focus_task_asks_which_app(device, calls):
    out = asyncio.run(device.run_device_controller(_ctx(), {"task": "focus", "request": "focus"}))
    assert calls == [] and not out["ok"] and "which app" in out["error"]


def test_the_recipe_task_runs_the_named_procedure(device, calls):
    args = {"task": "recipe", "recipe": "vscode-claude-code-send", "text": "run the tests",
            "request": "send 'run the tests' to Claude Code in VS Code"}
    asyncio.run(device.run_device_controller(_ctx(), args))
    assert calls == [("device.run_recipe", {"recipe": "vscode-claude-code-send", "device": 7,
                                            "inputs": {"message": "run the tests"}})]
    calls.clear()
    out = asyncio.run(device.run_device_controller(_ctx(), {"task": "recipe", "request": "do the usual thing"}))
    assert calls == [] and "which saved procedure" in out["error"]


# ------------------------------------------------------------------------------------------------ market-analyst
def test_the_overview_of_a_symbol_reads_the_promised_news(monkeypatch):
    from app.skills import insights_tools
    from app.skills.handlers.market_analyst import run_market_analyst

    seen: list[Any] = []

    def fake(name: str):
        async def tool(ctx: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            seen.append((name, *args) if name != "history" else (name, kwargs["chart"]))
            return {"ok": True, "artifacts": [], "items": [{"title": f"{name} {args}"}], "last_update": None}
        return tool

    for tool, name in (("market_quote", "quote"), ("market_history", "history"), ("market_montecarlo", "simulation"),
                       ("market_advice", "advice"), ("news_latest", "news")):
        monkeypatch.setattr(insights_tools, tool, fake(name))
    out = asyncio.run(run_market_analyst(_ctx(), {"symbol": "AAPL", "request": "how is Apple doing?"}))
    assert [s[0] for s in seen] == ["quote", "history", "simulation", "advice", "news", "news"]
    assert out["news"]["items"] and out["scam_alerts"]["items"] and out["ok"]
    assert ("history", False) in seen  # figures for the overview, no second chart
    seen.clear()
    out = asyncio.run(run_market_analyst(_ctx(), {"symbol": "AAPL", "request": "price of Apple"}))
    assert [s[0] for s in seen] == ["quote"] and "news" not in out  # only what was asked

    async def broken(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("no database")

    monkeypatch.setattr(insights_tools, "news_latest", broken)
    out = asyncio.run(run_market_analyst(_ctx(), {"symbol": "AAPL", "request": "how is Apple doing?"}))
    assert out["ok"] and out["news"] == {"error": "the headlines could not be read"}  # the figures stay


# ------------------------------------------------------------------------------------------------ social-guard
def test_the_platforms_are_named_for_what_they_can_do():
    from app.services import guard
    from app.skills.handlers import social_guard

    m = _manifest("social-guard")
    platform = m["inputs"]["properties"]["platform"]
    assert set(platform["enum"]) <= set(guard.CHANNELS)  # every one can be checked and blocked
    assert all(p in platform["description"].lower() for p in social_guard.PLATFORMS)  # ... and these also scanned
    for task in ("scan_social", "send"):
        out = asyncio.run(social_guard.run(_ctx(), {"task": task, "platform": "instagram", "contact": "Sam",
                                                    "text": "hi"}))
        assert not out["ok"] and "WhatsApp" in out["error"] and "instagram" in out["error"], task
    text = (BUILTIN / "social-guard.md").read_text(encoding="utf-8")
    assert "and others through" not in text and "WhatsApp Web and Telegram Web only" in text


# ------------------------------------------------------------------------------------------------ skill-builder
def test_the_skill_builder_looks_for_an_existing_skill_first(monkeypatch):
    from app.services import task_patterns
    from app.skills import core_tools

    order: list[str] = []

    async def search(query: str, k: int = 5, **_kwargs: Any) -> list[dict[str, Any]]:
        order.append("search")
        return [{"name": "web-navigator", "title": "Web navigator", "summary": "Finds its way around any website."}]

    async def draft(request: str, **_kwargs: Any) -> dict[str, Any]:
        order.append("draft")
        return {"ok": True, "name": "page-notes"}

    monkeypatch.setattr(core_tools, "search_skills", search)
    monkeypatch.setattr(task_patterns, "draft_from_request", draft)
    ctx = _ctx()
    out = asyncio.run(core_tools.skill_builder(ctx, {"request": "make a skill that saves web pages as notes"}))
    assert order == ["search", "draft"] and out["similar_skills"][0]["title"] == "Web navigator" and out["ok"]
    assert any("already" in line for line in ctx.extra["said"])
    first = _manifest("skill-builder")["procedure"][0]
    assert first["tool"] == "skills.search"  # what the file promises
