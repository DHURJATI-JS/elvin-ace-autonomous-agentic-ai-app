"""Adaptive app control (app/services/ui_operate.py, device.operate) and teach mode (app/services/procedures.py,
/api/devices/procedures): launch-then-find, scope enforcement whatever the model answers (only the approved app,
text and Enter), the max-steps report that asks the user for the steps, saved steps reused next time, "tell Claude
Code ..." routed to the panel (not a headless claude -p run), recipe steps falling back to the loop, and the server
rules of the agent 1.3 element actions. A fake device and a fake model: nothing touches a real window."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio
from types import MappingProxyType
from typing import Any

import pytest

from tests.conftest import api_headers
from tests.test_devices_support import clean_devices, fake_sio  # noqa: F401


class Dev:
    id = 7
    name = "Gaming PC"
    os = "Windows 11"
    capabilities = ("focus_window", "list_windows", "launch_app", "hotkey", "find_element", "click_element",
                    "set_text", "ocr_screen", "type_text", "click_text")


class Desk:
    """A scripted VS Code: ``running`` (else launch it first), ``box`` (Claude Code's input is visible) and
    ``palette_opens`` (running "Claude Code: Focus Input" shows the box)."""

    def __init__(self, *, running: bool = True, box: bool = True, palette_opens: bool = False) -> None:
        self.running, self.box, self.palette_opens = running, box, palette_opens
        self.calls: list[tuple[str, dict[str, Any], bool]] = []
        self.palette_text = ""

    async def __call__(self, action: str, args: dict[str, Any], allow_gated: bool = False) -> dict[str, Any]:
        self.calls.append((action, dict(args), allow_gated))
        ok = {"status": "ok", "result": {}}
        if action == "focus_window":
            if not self.running:
                return {"status": "error", "error": "no open window of vscode (open: Brave)"}
            return {"status": "ok", "result": {"window": {"app": "Visual Studio Code"}}}
        if action == "launch_app":
            self.running = True
            return ok
        if action == "find_element":
            cands = [{"source": "uia", "name": "Message input", "role": "edit", "confidence": 1.0}] if self.box else []
            return {"status": "ok", "result": {"found": bool(cands), "candidates": cands, "outline": [],
                                               "lines": [{"text": "main.py"}]}}
        if action == "set_text":
            if args.get("mode") == "append":
                self.palette_text = args["text"]
                return {"status": "ok", "result": {"typed_chars": len(args["text"])}}
            if not self.box:
                return {"status": "error", "error": f"no field named {args.get('name')!r}"}
            return {"status": "ok", "result": {"typed_chars": len(args["text"]), "verified": True,
                                               "target": {"name": "Message input"}}}
        if action == "hotkey":
            if args["keys"] == ["enter"] and not allow_gated:
                return {"status": "refused", "error": "Pressing Enter needs approval"}
            if args["keys"] == ["enter"] and self.palette_text and self.palette_opens:
                self.box = True
            return ok
        return ok

    def sent(self, action: str) -> list[dict[str, Any]]:
        return [a for name, a, _g in self.calls if name == action]


@pytest.fixture
def no_pause(monkeypatch):
    from app.services import ui_operate

    async def pause(_s: float) -> None:
        return None

    monkeypatch.setattr(ui_operate, "_pause", pause)


def scope(text: str | None = "hi", submit: bool = True, goal: str = "send hi to Claude Code in VS Code"):
    from app.services import ui_operate

    return ui_operate.Scope(goal=goal, app=ui_operate.profile_for("VS Code", goal), text=text, submit=submit)


def operator(desk: Desk, sc: Any, decider: Any = None, **kw: Any) -> Any:
    from app.services import ui_operate

    return ui_operate.Operator(Dev(), sc, commander=desk, decider=decider, use_model=False, approval_ref=99, **kw)


# ----------------------------------------------------------------------------- the loop
def test_it_starts_vs_code_when_it_is_not_running_then_finds_the_box_by_name(no_pause):
    desk = Desk(running=False)
    res = asyncio.run(operator(desk, scope()).run())
    assert res["ok"] is True and res["typed"] and res["submitted"] and res["verified"] is True
    names = [c[0] for c in desk.calls]
    assert names[:3] == ["focus_window", "launch_app", "focus_window"] and desk.sent("focus_window")[1]["wait_s"] >= 20
    typed = desk.sent("set_text")[0]
    assert typed == {"text": "hi", "expect_window": "vscode", "mode": "replace", "name": "Message input"}
    enter = [c for c in desk.calls if c[0] == "hotkey" and c[1]["keys"] == ["enter"]]
    assert enter and enter[0][2] is True and enter[0][1]["expect_window"] == "vscode"
    assert "started Claude Code in VS Code" in res["message"] and "pressed Enter" in res["message"]


def test_the_command_palette_opens_the_box_when_it_is_not_visible(no_pause):
    desk = Desk(box=False, palette_opens=True)
    res = asyncio.run(operator(desk, scope()).run())
    assert res["ok"] is True
    assert ["ctrl", "shift", "p"] in [a["keys"] for a in desk.sent("hotkey")]
    assert desk.palette_text == "Claude Code: Focus Input"
    assert any("Claude Code: Focus Input" in a for a in res["acted"])


def test_the_model_cannot_leave_the_approved_scope(no_pause):
    answers = iter([{"action": "click", "target": "Send"},            # a gated click: refused, nothing sent
                    {"action": "submit"},                              # Enter before typing: the rules decide
                    {"action": "palette", "command": "Delete File"},   # not an allowed command: the rules decide
                    {"action": "type_text", "target": "Message input", "text": "rm -rf /"}])

    async def decider(_messages: list[dict[str, Any]]) -> dict[str, Any]:
        return next(answers, {"action": "done"})

    desk = Desk()
    res = asyncio.run(operator(desk, scope(submit=False), decider=decider).run())
    assert not desk.sent("click_element")
    assert all(a["text"] == "hi" for a in desk.sent("set_text"))  # only the approved text, ever
    assert not [a for a in desk.sent("hotkey") if a["keys"] == ["enter"]]  # Enter was not approved
    assert res["ok"] is True and res["submitted"] is False
    assert any(e["action"] == "click" and not e["ok"] and "outside" in e["detail"] for e in res["steps"])


def test_the_model_sees_a_compact_screen_and_the_rules_as_data(no_pause):
    seen: list[list[dict[str, Any]]] = []

    async def decider(messages: list[dict[str, Any]]) -> dict[str, Any]:
        seen.append(messages)
        return {"action": "type_text", "target": "Message input"}

    asyncio.run(operator(Desk(), scope(), decider=decider).run())
    system, user = seen[0][0]["content"], seen[0][1]["content"]
    assert "DATA" in system and "never assume a fixed place" in system
    assert "Message input" in user and len(user) < 4000


def test_after_max_steps_it_reports_and_asks_the_user_to_show_the_steps(client, no_pause):
    desk = Desk(box=False, palette_opens=False)
    res = asyncio.run(operator(desk, scope(), max_steps=4).run())
    assert res["ok"] is False and res["status"] == "needs_steps" and res["teach_id"]
    assert res["artifacts"] == [{"type": "link", "url": f"/devices?teach={res['teach_id']}",
                                 "title": "Show me the steps"}]
    assert "Show me the steps" in res["message"] and "What I did" in res["message"]
    assert not [a for a in desk.sent("hotkey") if a["keys"] == ["enter"] and not desk.palette_text]


# ----------------------------------------------------------------------------- teach mode
@pytest.mark.parametrize(("line", "kind", "value"), [
    ("Press Ctrl+Shift+P", "keys", ["ctrl", "shift", "p"]),
    ("press enter", "keys", ["enter"]),
    ("Type Claude Code: Focus Input", "type", "Claude Code: Focus Input"),
    ("type the message", "type_message", None),
    ("Click the 'Ask Claude' box", "click", "Ask Claude"),
    ("wait 2 seconds", "wait", 2.0),
    ("open VS Code", "focus", None),
])
def test_taught_steps_are_parsed_never_guessed(line, kind, value):
    from app.services import procedures

    assert procedures.parse_step(line) == (kind, value)


@pytest.mark.parametrize("line", ["press win+r", "type rm -rf /", "do the thing", "press ctrl+alt+delete"])
def test_unsafe_or_unclear_steps_are_refused(line):
    from app.services import procedures

    assert procedures.parse_step(line)[0] == "unknown"
    assert procedures.validate_steps([line])[1]


def test_teach_card_saves_the_steps_and_they_are_used_next_time(auth_client, no_pause):
    from app.services import procedures

    row = asyncio.run(procedures.request_steps(app="vscode", app_label="Claude Code in VS Code",
                                               goal="send hi to Claude Code in VS Code", device_id=None,
                                               chat_id=None, request={"why": "not found", "text": "hi",
                                                                      "submit": True}))
    got = auth_client.get(f"/api/devices/procedures/{row.id}").json()
    assert got["status"] == "requested" and got["request"]["why"] == "not found" and "text" not in got["request"]
    bad = auth_client.post(f"/api/devices/procedures/{row.id}/teach", headers=api_headers(auth_client),
                           json={"steps": ["press win+r"]})
    assert bad.status_code == 400
    steps = ["press ctrl+shift+p", "type Claude Code: Focus Input", "press enter", "type the message", "press enter"]
    saved = auth_client.post(f"/api/devices/procedures/{row.id}/teach", headers=api_headers(auth_client),
                             json={"steps": steps, "note": "the box is in the side bar"})
    assert saved.status_code == 200 and saved.json()["procedure"]["status"] == "saved"
    found = asyncio.run(procedures.find_for("VS Code", "send hello to Claude Code in VS Code"))
    assert found is not None and found.id == row.id and found.steps == steps
    assert asyncio.run(procedures.find_for("Notepad", "send hello to Claude Code in VS Code")) is None
    desk = Desk(box=False)
    res = asyncio.run(operator(desk, scope(), procedure=found).run())
    assert res["ok"] is True and res["submitted"] is True
    assert desk.palette_text in ("Claude Code: Focus Input", "hi")
    assert [a["keys"] for a in desk.sent("hotkey")][:2] == [["ctrl", "shift", "p"], ["enter"]]
    listing = auth_client.get("/api/devices/procedures").json()
    assert any(p["id"] == row.id and p["uses"] >= 1 for p in listing["items"])
    edited = auth_client.patch(f"/api/devices/procedures/{row.id}", headers=api_headers(auth_client),
                               json={"steps": ["click Message input", "type the message"]})
    assert edited.status_code == 200 and edited.json()["steps"] == ["click Message input", "type the message"]
    gone = auth_client.delete(f"/api/devices/procedures/{row.id}", headers=api_headers(auth_client))
    assert gone.status_code == 200 and auth_client.get(f"/api/devices/procedures/{row.id}").status_code == 404


def test_procedures_api_needs_a_login(client):
    assert client.get("/api/devices/procedures").status_code in (401, 403)


# ----------------------------------------------------------------------------- routing + recipes
@pytest.mark.parametrize(("text", "message"), [
    ("say hi to claude code", "hi"),
    ("tell Claude Code to build a to-do app", "build a to-do app"),
    ("ask claude code to explain the failing test", "explain the failing test"),
])
def test_tell_claude_code_is_the_panel_route(text, message):
    from app.services import recipes

    found = recipes.redirect_for("device.claude_code", text)
    assert found is not None and found.recipe.id == "vscode-claude-code-send" and found.inputs == {"message": message}
    assert recipes.redirect_for("device.claude_code", "ask claude code in the folder api to fix the tests") is None
    assert recipes.redirect_for("device.claude_code", "run claude code headless on the repo") is None


def test_device_claude_code_hands_panel_requests_to_the_recipe(monkeypatch):
    from app.skills import device_tools
    from app.skills.tools import ToolContext

    seen: dict[str, Any] = {}

    async def fake_recipe(ctx: Any, recipe: str, inputs: Any = None, device: Any = None,
                          dry_run: bool = False) -> dict[str, Any]:
        seen.update(recipe=recipe, inputs=inputs, device=device)
        return {"ok": True, "done": False, "status": "awaiting_approval", "approval_id": 5}

    monkeypatch.setattr(device_tools, "device_run_recipe", fake_recipe)
    ctx = ToolContext(user_id=1, extra={"user_text": "tell Claude Code to build a to-do app"})
    res = asyncio.run(device_tools.device_claude_code(ctx, "this device", "projects/site", "build a to-do app"))
    assert seen == {"recipe": "vscode-claude-code-send", "inputs": {"message": "build a to-do app"},
                    "device": "this device"}
    assert res["status"] == "awaiting_approval" and "panel" in res["routed"]


def test_recipe_describe_is_a_natural_sentence():
    from app.services import recipes

    text = recipes.get("vscode-claude-code-send").describe({"message": "hi"})
    assert text.startswith("Send “hi” to Claude Code in VS Code") and text.endswith(".")


def test_a_failed_recipe_step_falls_back_to_the_adaptive_loop(monkeypatch, no_pause):
    from app.services import recipes, ui_operate

    async def command(self: Any, action: str, args: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        if action in ("ocr_screen", "click_text"):
            return {"status": "error", "error": "“Ask Claude” is not on the screen (saw: no text)"}
        return {"status": "ok", "result": {"window": {"app": "Visual Studio Code",
                                                      "rect": {"left": 0, "top": 0, "width": 1600, "height": 900}}}}

    seen: dict[str, Any] = {}

    async def run(self: Any) -> dict[str, Any]:
        seen.update(text=self.scope.text, submit=self.scope.submit, app=self.scope.app.key, ref=self.approval_ref)
        return {"ok": True, "done": True, "status": "ok", "message": "Done on Gaming PC: typed and sent.",
                "steps": [{"step": 1, "action": "type_text", "ok": True, "detail": "typed"}]}

    monkeypatch.setattr(recipes.DeviceRun, "command", command)
    monkeypatch.setattr(ui_operate.Operator, "run", run)
    recipe = recipes.get("vscode-claude-code-send")
    res = asyncio.run(recipes.DeviceRun(recipe, {"message": "hi"}, Dev(), approval_ref=12).run())
    assert seen == {"text": "hi", "submit": True, "app": "vscode", "ref": 12}
    assert res["ok"] is True and res["via"] == "adaptive" and "looked for it adaptively" in res["message"]
    assert any(s["id"].startswith("adaptive_") for s in res["steps"])


# ----------------------------------------------------------------------------- server rules of agent 1.3 actions
def test_element_actions_are_validated_and_gated_like_their_ocr_twins():
    from app.services import devices as svc

    _spec, args = svc.validate_command("find_element", {"window": "VS Code", "name": "Message input", "outline": True})
    assert svc.needs_approval("find_element", args, "ai") is None
    with pytest.raises(svc.DeviceError):
        svc.validate_command("click_element", {"name": "Message input"})  # no expect_window
    _spec, click = svc.validate_command("click_element", {"name": "Send", "expect_window": "VS Code"})
    assert svc.needs_approval("click_element", click, "ai")[1] == "high"
    _spec, typed = svc.validate_command("set_text", {"text": "hi", "expect_window": "VS Code", "enter": True})
    assert "Enter" in svc.needs_approval("set_text", typed, "ai")[0]
    _spec, plain = svc.validate_command("set_text", {"text": "hi", "expect_window": "VS Code", "name": "Message input"})
    assert svc.needs_approval("set_text", plain, "ai") is None
    with pytest.raises(svc.DeviceError):
        svc.validate_command("set_text", {"text": "rm -rf /", "expect_window": "VS Code"})
    assert "Message input" in svc.describe("set_text", plain) or "putting 2 character(s)" in svc.describe("set_text",
                                                                                                         plain)


# ----------------------------------------------------------------------------- the tool + the page
def test_device_operate_asks_first_showing_the_scope_and_the_exact_text(auth_client, app, clean_devices, fake_sio):
    from tests.test_devices_recipes import attach, pending, tctx
    from tests.test_devices_support import pair_device
    from tests.test_devices_windows_support import VSCODE, ClaudeScreen, FakeDesk

    device_id, token = pair_device(auth_client, app, "Gaming PC")
    desk = FakeDesk([VSCODE])
    attach(fake_sio, device_id, token, desk, ocr=ClaudeScreen(desk))
    from app.skills.tools import call

    res = asyncio.run(call("device.operate", tctx(), {"goal": "send hi to Claude Code in VS Code", "app": "VS Code",
                                                      "text": "hi", "submit": True, "device": "Gaming PC"}))
    assert res["status"] == "awaiting_approval" and desk.events == []  # nothing was done before the approval
    appr = next(a for a in pending(auth_client) if a["id"] == res["approval_id"])
    assert appr["kind"] == "device.recipe" and appr["preview"]["text"] == "hi" and appr["risk"] == "high"
    assert "exactly “hi”" in appr["summary"] and "presses Enter" in appr["summary"]


def test_the_devices_page_has_the_learned_procedures_section(auth_client):
    page = auth_client.get("/devices")
    assert page.status_code == 200 and 'id="procedure-list"' in page.text and "devices_procedures.js" in page.text


def test_enter_is_never_pressed_when_the_text_was_not_seen_in_the_box(client, no_pause):
    class Unchecked(Desk):
        async def __call__(self, action: str, args: dict[str, Any], allow_gated: bool = False) -> dict[str, Any]:
            res = await super().__call__(action, args, allow_gated)
            if action == "set_text" and args.get("mode") == "replace":
                res = {"status": "ok", "result": {**res["result"], "verified": False}}
            return res

    desk = Unchecked()
    res = asyncio.run(operator(desk, scope()).run())
    assert res["ok"] is False and res["submitted"] is False
    for i, (action, args, _gated) in enumerate(desk.calls):
        if action == "hotkey" and args["keys"] == ["enter"]:  # only the command palette's own Enter
            assert desk.calls[i - 1][0] == "set_text" and desk.calls[i - 1][1].get("mode") == "append"


# ------------------------------------------------------------------------------------------------- a calculator
class Calculator:
    """A scripted calculator: buttons with their UI Automation names, and a display that can be read."""

    NAMES = MappingProxyType({"One": "1", "Two": "2", "Three": "3", "Five": "5", "Seven": "7", "Plus": "+",
                              "Multiply by": "*", "Equals": "="})

    def __init__(self, *, readable: bool = True, names: bool = True) -> None:
        self.keys, self.readable, self.names, self.calls = "9", readable, names, []

    def shows(self) -> str:
        left, sign, right = (self.keys.rstrip("=").partition("*") if "*" in self.keys else
                             self.keys.rstrip("=").partition("+"))
        return str(int(left) * int(right) if sign == "*" else int(left) + int(right))

    async def __call__(self, action: str, args: dict[str, Any], allow_gated: bool = False) -> dict[str, Any]:
        self.calls.append((action, args))
        if action == "hotkey":
            self.keys = ""
        if action == "type_text":
            self.keys += args["text"]
        if action == "click_element":
            if not self.names or args["name"] not in self.NAMES:
                return {"status": "error", "error": "no such button"}
            self.keys += self.NAMES[args["name"]]
        if action == "find_element":
            found = [{"name": f"Display is {self.shows()}", "role": "text"}] if self.readable else []
            return {"status": "ok", "result": {"candidates": found}}
        if action == "ocr_screen":
            return {"status": "ok", "result": {"lines": [{"text": "Standard"}, {"text": self.shows()}]}}
        return {"status": "ok", "result": {"window": {"app": "Calculator"}}}


@pytest.mark.parametrize("by_click,readable,names", [(False, True, True), (True, True, True), (True, False, True),
                                                     (True, True, False)])
def test_a_calculator_does_the_sum_and_its_display_is_read(no_pause, by_click, readable, names):
    """Live, 2026-12-20: "type 12*3= in Calculator and tell me the result" was answered from the model's own head."""
    from app.services import ui_operate

    calc = Calculator(readable=readable, names=names)
    scope = ui_operate.Scope("work out 12*3", ui_operate.profile_for("Calculator"), text="12*3=", by_click=by_click)
    out = asyncio.run(ui_operate.Operator(Dev(), scope, commander=calc, use_model=False).run())
    assert out["ok"] and out["shows"] == "36" and "Calculator shows 36." in out["message"]
    assert calc.keys == "12*3=", "started from zero, every key once"
    clicked = [a["name"] for name, a in calc.calls if name == "click_element"]
    assert clicked == (["One", "Two", "Multiply by", "Three", "Equals"] if by_click and names else
                       ["One"] if by_click else [])


def test_a_calculator_takes_nothing_but_sums(no_pause):
    from app.services import ui_operate

    calc = Calculator()
    scope = ui_operate.Scope("type", ui_operate.profile_for("Calculator"), text="format c: /y")
    out = asyncio.run(ui_operate.Operator(Dev(), scope, commander=calc, use_model=False).run())
    assert not out["ok"] and not [a for a, _ in calc.calls if a in ("type_text", "click_element")]


@pytest.mark.parametrize("text,keys,click", [
    ("type 12*3= in Calculator and tell me the result", "12*3=", False),
    ("open the calculator and type 12 x 3", "12*3=", False),
    ("click 7 then + then 5 then = in the Calculator app and tell me what it shows", "7+5=", True),
    ("calculate 1,200 times 4 with the calculator", "1200*4=", False),
    ("open Calculator", None, None), ("what is 12*3?", None, None),
    ("open the calculator app and Notepad", None, None)])
def test_sums_for_the_real_calculator_are_understood(text, keys, click):
    from app.services import device_intents

    easy = device_intents.parse(text)
    if keys is None:
        assert easy is None or easy.kind != "calculator"
        return
    args = easy.steps[0]["args"]
    assert easy.kind == "calculator" and args["text"] == keys and bool(args.get("by_click")) is click
    assert args["app"] == "Calculator" and args["device"] == "this device"
