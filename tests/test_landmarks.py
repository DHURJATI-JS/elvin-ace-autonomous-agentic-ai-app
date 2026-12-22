"""Landmarks (app/services/landmarks.py): recipes and taught procedures say WHAT they need, not where it is or which
keys open it. The same procedure works in two differently laid-out windows (renamed, moved, shortcut gone); the control
that clearly does the job is used, checked and remembered per device - and nothing in training/ is written. Fake
windows only."""
# ruff: noqa: F811 - pytest fixtures are imported from other test modules

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, select

from tests.test_devices_agent_uia import CODE, FakeUia
from tests.test_devices_recipes import approved_ctx, call
from tests.test_devices_support import FakeAgent, clean_devices, connect, fake_sio, load_agent, pair_device  # noqa: F401
from tests.test_devices_windows_support import ClaudeScreen, FakeDesk, desk_dispatcher
from tests.test_vision_grid_support import Dev

A = load_agent()
RECT = {"left": 0, "top": 0, "width": 1600, "height": 900}


def el(role: str, name: str, box: list[int], **kw: Any) -> dict[str, Any]:
    return {"role": role, "name": name, "id": "", "placeholder": "", "box": box, "enabled": True, "focused": False,
            **kw}


def old_layout() -> list[dict[str, Any]]:
    return [el("edit", "Search files", [20, 60, 300, 90]), el("edit", "Ask Claude", [1100, 820, 1500, 860]),
            el("button", "Delete chat", [1510, 820, 1580, 860]), el("text", "Claude Code", [1100, 780, 1220, 800])]


def new_layout() -> list[dict[str, Any]]:
    """Redesigned: the box has another name and place; the search box sits where it used to be."""
    return [el("edit", "Chat with Claude", [20, 120, 420, 160]), el("text", "Claude Code", [20, 90, 140, 110]),
            el("button", "Delete chat", [430, 120, 500, 160]), el("edit", "Search files", [1100, 820, 1500, 860])]


class App:
    """An app window made of elements; a click puts the cursor into an input, text goes where the cursor is."""

    def __init__(self, elements: list[dict[str, Any]], *, shortcut: bool = True, dead: str = "") -> None:
        self.elements, self.shortcut, self.dead = elements, shortcut, dead
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.typed: dict[str, str] = {}

    async def __call__(self, action: str, args: dict[str, Any], allow_gated: bool = False) -> dict[str, Any]:
        self.calls.append((action, dict(args)))
        ok = {"status": "ok", "result": {}}
        if action == "focus_window":
            return {**ok, "result": {"window": {"app": "Studio", "rect": RECT}}}
        if action == "find_element":
            return {**ok, "result": {"found": False, "candidates": [], "window": {"app": "Studio", "rect": RECT},
                                     "outline": [dict(e) for e in self.elements], "lines": []}}
        if action == "click_element":
            hit = next((e for e in self.elements if e["name"].lower() == args["name"].lower()), None)
            if hit is None:
                return {"status": "error", "error": f"“{args['name']}” is not in Studio"}
            for e in self.elements:
                e["focused"] = e is hit and hit["role"] == "edit" and hit["name"] != self.dead
            return {**ok, "result": {"matched": hit["name"]}}
        if action == "hotkey":
            return ok if self.shortcut else {"status": "error", "error": "nothing is bound to that shortcut"}
        if action == "set_text":
            named = args.get("name")
            box = next((e for e in self.elements if e["role"] == "edit" and (
                e["name"] == named if named else e["focused"])), None)
            if box is None:
                return {"status": "error", "error": "could not tell which field has the cursor - nothing was typed"}
            self.typed[box["name"]] = self.typed.get(box["name"], "") + args["text"]
            return {**ok, "result": {"typed_chars": len(args["text"]), "verified": True,
                                     "target": {"name": box["name"]}}}
        return ok

    def clicked(self) -> list[str]:
        return [a["name"] for n, a in self.calls if n == "click_element"]


def learned(owner: str, landmark: str) -> Any:
    from app.db.session import get_sessionmaker
    from app.models.landmark_models import LearnedLandmark

    async def get() -> Any:
        async with get_sessionmaker()() as db:
            return (await db.execute(select(LearnedLandmark).where(
                LearnedLandmark.owner == owner, LearnedLandmark.landmark == landmark))).scalars().first()

    return asyncio.run(get())


@pytest.fixture(autouse=True)
def fresh(client, monkeypatch):
    from app.db.session import get_sessionmaker
    from app.models.landmark_models import LearnedLandmark
    from app.services import ui_operate

    async def pause(_s: float) -> None:
        return None

    async def clear() -> None:
        async with get_sessionmaker()() as db:
            await db.execute(delete(LearnedLandmark))
            await db.commit()

    monkeypatch.setattr(ui_operate, "_pause", pause)
    asyncio.run(clear())


def operate(app_: App, *, procedure: Any = None, text: str = "hi", decider: Any = None) -> dict[str, Any]:
    from app.services import ui_operate

    scope = ui_operate.Scope(goal="send a message to Claude", text=text, app=ui_operate.profile_for(
        "Studio", "send a message to Claude", "Ask Claude"))
    return asyncio.run(ui_operate.Operator(Dev(), scope, commander=app_, use_model=False, procedure=procedure,
                                           decider=decider, approval_ref=9, max_steps=4).run())


# ----------------------------------------------------------------------------- a taught procedure, two layouts
def test_the_same_procedure_works_in_two_layouts_and_the_landmark_is_updated():
    steps = ["press ctrl+shift+u", "click the Ask Claude box", "type the message"]
    taught = SimpleNamespace(id=501, steps=list(steps))
    first = App(old_layout())
    res = operate(first, procedure=taught)
    assert res["ok"] is True and first.typed == {"Ask Claude": "hi"}, res
    row = learned("procedure:501", "step2")
    assert row.data["names"] == ["Ask Claude"] and row.data["area"] == "bottom-right" and row.data["role"] == "edit"
    assert "Claude Code" in row.data["near"] and row.changes == 0

    second = App(new_layout(), shortcut=False)  # renamed, moved, and the shortcut is gone
    res = operate(second, procedure=taught)
    assert res["ok"] is True and second.typed == {"Chat with Claude": "hi"}, res
    note = "“Ask Claude” looks different now: I used “Chat with Claude” (top-left) and will remember it."
    assert note in res["message"]
    assert any(e["action"] == "keys" and "going on without it" in e["detail"] for e in res["steps"])
    row = learned("procedure:501", "step2")
    assert row.data["names"] == ["Chat with Claude", "Ask Claude"] and row.data["area"] == "top-left"
    assert row.changes == 1 and taught.steps == steps  # the user's own words stay as they are

    again = App(new_layout(), shortcut=False)
    res = operate(again, procedure=taught)
    assert res["ok"] is True and again.clicked() == ["Chat with Claude"] and "looks different" not in res["message"]
    back = App(old_layout())  # another version of the app: the old name still counts
    assert operate(back, procedure=taught)["ok"] is True and back.typed == {"Ask Claude": "hi"}


@pytest.fixture
def model(monkeypatch):
    """The general model: no opinion on the next action, and it knows that "Chat with Claude" does the old job."""
    from app.services import landmarks

    async def ask(messages: Any, _schema: Any) -> dict[str, Any]:
        controls = json.loads(messages[1]["content"])["controls_now"]
        number = next((c["number"] for c in controls if c["name"] == "Chat with Claude"), 0)
        return {"number": number, "confidence": 0.9 if number else 0}

    async def no_opinion(_messages: Any) -> None:
        return None

    monkeypatch.setattr(landmarks, "ask_general", ask)
    return no_opinion


def test_a_rename_that_is_not_clear_is_never_guessed_without_a_model():
    app_ = App(new_layout())
    res = operate(app_, procedure=SimpleNamespace(id=503, steps=["click the Ask Claude box", "type the message"]))
    assert res["ok"] is False and app_.typed == {} and learned("procedure:503", "step1") is None


def test_a_stand_in_that_does_not_react_is_not_used_and_not_remembered(model):
    taught = SimpleNamespace(id=502, steps=["click the Ask Claude box", "type the message"])
    app_ = App(new_layout(), dead="Chat with Claude")
    res = operate(app_, procedure=taught, decider=model)
    assert learned("procedure:502", "step1") is None and "Search files" not in app_.typed
    assert "Delete chat" not in app_.clicked() and any("changed nothing" in e["detail"] for e in res["steps"])


def test_without_taught_steps_the_renamed_box_is_found_and_remembered_too(model):
    app_ = App(new_layout())
    res = operate(app_, decider=model)
    assert res["ok"] is True and app_.typed == {"Chat with Claude": "hi"} and "looks different now" in res["message"]
    assert learned("app:studio", "input").data["names"][0] == "Chat with Claude"
    again = App(new_layout())
    assert operate(again)["ok"] is True and again.typed == {"Chat with Claude": "hi"}  # no model needed any more


# ----------------------------------------------------------------------------- a built-in recipe, two layouts
class Panel(ClaudeScreen):
    """VS Code with Claude Code's box at ``box`` under ``name`` (what is typed shows there)."""

    def __init__(self, desk: FakeDesk, name: str, box: tuple[int, int, int, int]) -> None:
        super().__init__(desk)
        self.name, self.box = name, list(box)

    def screen_texts(self):
        return [("def main():", [700, 100, 1000, 130]), (self.typed() or self.name, self.box)]


def claude_code(fake: Any, device_id: int, token: str, name: str, box: list[int], label: list[int]) -> Any:
    desk = FakeDesk([CODE], focused=CODE["id"])
    dispatcher = desk_dispatcher(desk, Panel(desk, name, tuple(box)))
    node = {"class": "", "placeholder": "", "id": "", "enabled": True, "focusable": True, "offscreen": False}
    uia = FakeUia([{**node, "role": "edit", "name": name, "box": box}, {**node, "role": "text", "name": "Claude Code",
                                                                         "box": label},
                   {**node, "role": "edit", "name": "Search", "box": [700, 40, 1100, 70]}])
    uia.gui = dispatcher.gui
    dispatcher.uia = uia
    agent = FakeAgent(fake, device_id, "sid-1", dispatcher)
    fake.agents["sid-1"] = agent
    hello = {"os": "Windows 11", "hostname": "GAMER", "capabilities": dispatcher.capabilities(),
             "info": {"version": A.VERSION, "features": list(A.FEATURES)}}
    assert asyncio.run(connect(token, "sid-1", hello=hello))
    return desk, agent


def test_the_claude_code_recipe_keeps_up_with_a_redesign(auth_client, app, clean_devices, fake_sio, monkeypatch):
    from app.core.limits import LIMITS
    from app.services import recipes

    monkeypatch.setitem(LIMITS, "device_commands_per_minute", 200)  # three runs within a minute
    files = {p.name: p.read_bytes() for p in recipes.RECIPES_DIR.glob("*.json")}
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    shown = {"recipe": "vscode-claude-code-send", "inputs": {"message": "hi"}, "device": "Gaming PC"}
    desk, _agent = claude_code(fake_sio, device_id, token, "Message input", [1300, 900, 1800, 940],
                               [1300, 860, 1420, 880])
    res = call("device.run_recipe", shown, approved_ctx("device.run_recipe", shown))
    assert res["ok"] is True and [e[1] for e in desk.events if e[0] == "write"] == ["hi"], res["message"]
    row = learned("recipe:vscode-claude-code-send", "input")
    assert row.data["names"][0] == "Message input" and row.data["area"] == "bottom-right" and row.changes == 0

    desk, agent = claude_code(fake_sio, device_id, token, "Chat with Claude", [20, 200, 520, 240], [20, 160, 140, 180])
    res = call("device.run_recipe", shown, approved_ctx("device.run_recipe", shown))
    assert res["ok"] is True and [e[1] for e in desk.events if e[0] == "write"] == ["hi"], res["message"]
    assert len(agent.commands) <= 16, [c["action"] for c in agent.commands]  # one run fits the 20 a minute
    assert "I used “Chat with Claude” (top-left) and will remember it" in res["message"]
    found = next(s for s in res["steps"] if s["id"] == "input")
    assert found["via"] == "landmark" and found["at"] == {"x": 270, "y": 220}
    row = learned("recipe:vscode-claude-code-send", "input")
    assert row.data["names"][:2] == ["Chat with Claude", "Message input"] and row.changes == 1

    desk, agent = claude_code(fake_sio, device_id, token, "Chat with Claude", [20, 200, 520, 240], [20, 160, 140, 180])
    res = call("device.run_recipe", shown, approved_ctx("device.run_recipe", shown))
    assert res["ok"] is True and "looks different" not in res["message"]  # known now: found at the first look
    assert len(agent.commands) <= 11, [c["action"] for c in agent.commands]
    assert not next(s for s in res["steps"] if s["id"] == "input").get("via")
    assert {p.name: p.read_bytes() for p in recipes.RECIPES_DIR.glob("*.json")} == files  # training/ is never written


def test_recipes_name_landmarks_and_their_shortcuts_are_hints():
    from app.services import recipes

    for recipe in recipes.all_recipes():
        if recipe.kind != "device":
            continue
        marks = recipe.data["landmarks"]
        assert marks["input"]["goal"] and marks["input"]["roles"] and marks["input"]["names"]
        for step in recipe.steps:
            if step["action"] == "hotkey":
                assert step.get("hint") is True, (recipe.id, step["id"])
    bad = {**recipes.get("vscode-claude-code-open").data, "landmarks": {}}
    assert any("unknown landmark" in p for p in recipes.safety_problems(bad))


# ----------------------------------------------------------------------------- the rules
def look(elements: list[dict[str, Any]]) -> Any:
    from app.services import landmarks

    return landmarks.Look.of({"outline": elements, "lines": [], "window": {"rect": RECT}})


def test_a_delete_button_is_never_a_stand_in_and_roles_count():
    from app.services import landmarks

    mark = landmarks.Landmark(goal="the button that exports the chat", roles=("button",), names=("Export chat",))
    only = look([el("button", "Delete chat", [10, 10, 90, 40]), el("text", "Export chat", [100, 10, 200, 40])])
    assert landmarks.find_known(mark, only) is None and landmarks.find_substitute(mark, only) == (None, [])
    saved = look([el("button", "Delete chat", [10, 10, 90, 40]), el("button", "Save chat export", [100, 10, 200, 40])])
    assert landmarks.find_substitute(mark, saved)[0].name == "Save chat export"


def test_a_close_call_is_decided_by_the_model_or_not_at_all():
    from app.services import landmarks

    mark = landmarks.Landmark(goal="the box where a message is typed", roles=("edit",), names=("Message",))
    two = look([el("edit", "Message subject", [10, 10, 300, 40]), el("edit", "Message body", [10, 60, 300, 200])])
    hit, shortlist = landmarks.find_substitute(mark, two)
    assert hit is None and len(shortlist) == 2

    def says(number: int, sure: float) -> Any:
        async def ask(messages: Any, _schema: Any) -> Any:
            assert "DATA" in messages[0]["content"] and "Message body" in messages[1]["content"]
            return {"number": number, "confidence": sure}
        return ask

    body = next(i for i, h in enumerate(shortlist, 1) if h.name == "Message body")
    assert asyncio.run(landmarks.choose(mark, shortlist, says(body, 0.9))).name == "Message body"
    for ask in (says(body, 0.4), says(0, 1.0), says(9, 1.0), None):
        assert asyncio.run(landmarks.choose(mark, shortlist, ask)) is None


def test_what_was_learned_comes_first_and_belongs_to_the_device():
    from app.services import landmarks

    hit = landmarks.Hit("Chat with Claude", "edit", [20, 120, 420, 160], False, 0.8, ("Claude Code",), "top-left")
    assert asyncio.run(landmarks.learn("app:x", "input", hit, 7)) is True
    assert asyncio.run(landmarks.learn("app:x", "input", hit, 7)) is False  # nothing new
    other = landmarks.Hit("Prompt", "edit", [0, 0, 50, 20], False, 0.8, (), "top")
    assert asyncio.run(landmarks.learn("app:x", "input", other, 8)) is True
    for device, name in ((7, "Chat with Claude"), (8, "Prompt")):
        mark = landmarks.Landmark("goal", ("edit",), ("Ask Claude",)).with_learned(
            asyncio.run(landmarks.recall("app:x", "input", device)))
        assert mark.names == (name, "Ask Claude")
    assert asyncio.run(landmarks.recall("app:x", "input", 99)) is not None  # a new device starts from the others
    action, args = landmarks.click_command(hit, RECT, "Studio")
    x0, y0, x1, y1 = args["region"]
    assert action == "click_element" and x0 <= 20 / 1600 and x1 >= 420 / 1600 and y1 - y0 < 0.1
