"""Recipes (training/recipes, app/services/recipes.py) and the right-window rules on the server side: portable and safe
recipe files, matching and input extraction ("say hi to claude code" -> "hi", never the whole instruction), the
approval that shows the exact message, device.run_recipe end to end on a fake agent (REAL dispatcher on a fake
desktop), honest failures (wrong window, text not in the box: no Enter), old agents never get expect_window, typing
after a launch expects that app, dry runs only locate."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio
import getpass
import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import api_headers
from tests.test_devices_support import FakeAgent as _FakeAgent
from tests.test_devices_support import clean_devices, connect, fake_sio, load_agent, pair_device  # noqa: F401
from tests.test_devices_windows_support import BRAVE, VSCODE, ClaudeScreen, FakeDesk, desk_dispatcher

A = load_agent()
RECIPE = "vscode-claude-code-send"
REQUEST = "say hi to claude code on vs code on this pc"


def tctx(**kw: Any) -> Any:
    from app.skills.tools import ToolContext

    steps: list[str] = []

    async def step(message: str) -> None:
        steps.append(message)

    c = ToolContext(user_id=1, step=step, **kw)
    c.extra.setdefault("steps", steps)
    return c


def call(name: str, args: dict[str, Any], context: Any = None) -> dict[str, Any]:
    from app.skills.tools import call as tool_call

    return asyncio.run(tool_call(name, context or tctx(), args))


def attach(fake, device_id: int, token: str, desk: FakeDesk, *, ocr=None, features: bool = True,
           sid: str = "sid-1") -> _FakeAgent:
    """A paired agent on the fake desktop; ``features=False`` = an agent older than 1.2 (no window checks)."""
    dispatcher = desk_dispatcher(desk, ocr)
    agent = _FakeAgent(fake, device_id, sid, dispatcher)
    fake.agents[sid] = agent
    info: dict[str, Any] = {"version": "1.2.0" if features else "1.1.0"}
    if features:
        info["features"] = list(A.FEATURES)
    caps = [c for c in dispatcher.capabilities() if features or c not in ("focus_window", "list_windows")]
    hello = {"os": "Windows 11", "hostname": "GAMER", "capabilities": caps, "info": info}
    assert asyncio.run(connect(token, sid, hello=hello))
    return agent


def planner_approval(tool: str, shown: dict[str, Any]) -> int:
    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval

    async def create() -> int:
        async with get_sessionmaker()() as db:
            appr = Approval(kind="planner.step", title="test", summary="...", status="approved",
                            preview={"text": json.dumps(shown)},
                            payload={"state": {"index": 0, "approved_args": shown,
                                               "steps": [{"id": "s1", "tool": tool, "args": shown}]}})
            db.add(appr)
            await db.commit()
            return appr.id

    return asyncio.run(create())


def approved_ctx(tool: str, shown: dict[str, Any]) -> Any:
    return tctx(extra={"approved": True, "approval_id": planner_approval(tool, shown)})


def pending(client) -> list[dict[str, Any]]:
    return client.get("/api/approvals?status=pending&limit=100", headers=api_headers(client)).json()["items"]


# ----------------------------------------------------------------------------- the recipe files
def test_recipe_files_are_valid_portable_and_safe():
    from app.services import recipes

    found, errors = recipes.load_dir()
    assert errors == {} and RECIPE in found
    for path in sorted(recipes.RECIPES_DIR.glob("*.json")):
        raw = path.read_text(encoding="utf-8")
        assert not recipes.PERSONAL_RE.search(raw), path.name  # no personal paths, IPs or e-mails (published)
        user = getpass.getuser()  # this PC's account name must never end up in a published recipe
        assert not (user and re.search(rf"\b{re.escape(user)}\b", raw, re.I)), path.name
        assert "desktop\\" not in raw.lower(), path.name
        data = json.loads(raw)
        assert data["schema"] == recipes.SCHEMA_ID
        for step in [s for st in data.get("steps") or [] for s in (st, *(st.get("fallback") or []))]:
            if step["action"] in ("type", "hotkey", "key", "click_text"):
                assert step.get("expect_window"), (path.name, step["id"])  # never into whatever has the focus


def test_claude_code_recipe_uses_the_extensions_real_commands():
    from app.services import recipes

    r = recipes.get(RECIPE)
    open_step = next(s for s in r.steps if s["id"] == "open")
    assert open_step["keys"] == {"windows": ["alt", "y"], "linux": ["ctrl", "escape"], "macos": ["cmd", "escape"]}
    assert open_step["fallback"][0]["region"] == "bottom-right"  # the status-bar button the user sees bottom right
    assert "claude-vscode.focus" in open_step["title"] and "claude-vscode.editor.openLast" in \
        open_step["fallback"][0]["title"]
    send = [s["id"] for s in r.steps]
    assert send.index("check") < send.index("send")  # Enter only after the text was seen in the box
    assert r.approval["required"] and r.approval["show"] == "message"


@pytest.mark.parametrize("change,problem", [
    ({"notes": "made on C:\\Users\\someone\\Desktop"}, "personal path"),
    ({"notes": "server at 192.168.0.226"}, "IP address"),
    ({"notes": "mail me: someone@example.com"}, "e-mail"),
    ({"steps": [{"id": "x", "action": "hotkey", "keys": ["win", "r"], "expect_window": "a"}]}, "command runner"),
    ({"steps": [{"id": "x", "action": "hotkey", "keys": ["win", "l"], "expect_window": "a"}]}, "locks the screen"),
    ({"steps": [{"id": "x", "action": "hotkey", "keys": ["alt", "f4"], "expect_window": "a"}]}, "closes"),
    ({"steps": [{"id": "x", "action": "type", "text": "hello"}]}, "needs expect_window"),
    ({"steps": [{"id": "x", "action": "type", "text": "{{secret}}", "expect_window": "a"}]}, "undeclared input"),
    ({"steps": [{"id": "x", "action": "type", "text": "rm -rf /", "expect_window": "a"}]}, "destructive"),
    ({"steps": [{"id": "x", "action": "power", "expect_window": "a"}]}, "power"),
    ({"triggers": {"patterns": ["(unclosed"]}}, "invalid pattern"),
])
def test_the_loader_refuses_unsafe_or_personal_recipes(tmp_path, change, problem):
    from app.services import recipes

    base = {"schema": "elvin.recipe/1", "id": "demo-recipe", "version": "1.0.0", "title": "Demo", "summary": "Demo.",
            "kind": "device", "platforms": ["windows"], "apps": {"a": {"window": "notepad"}},
            "triggers": {"phrases": ["demo please"]}, "inputs": {"properties": {}, "required": []},
            "steps": [{"id": "focus", "action": "focus", "app": "a"}]}
    (tmp_path / "ok.json").write_text(json.dumps(base), encoding="utf-8")
    (tmp_path / "bad.json").write_text(json.dumps({**base, "id": "bad-recipe", **change}), encoding="utf-8")
    found, errors = recipes.load_dir(tmp_path)
    assert "demo-recipe" in found and "bad-recipe" not in found
    assert problem in errors["bad.json"], errors


# ----------------------------------------------------------------------------- matching and inputs
@pytest.mark.parametrize("text,message", [
    (REQUEST, "hi"),
    ("tell claude code in vs code to run the tests", "run the tests"),
    ("send 'what changed today?' to claude code in vs code", "what changed today?"),
    ("ask claude code on this pc: why is the build red", "why is the build red"),
    ("message claude code: hello there", "hello there"),
])
def test_the_message_is_only_the_text_for_claude_code(text, message):
    from app.services import recipes

    found = recipes.match(text)
    assert found and found[0].recipe.id == RECIPE, text
    assert found[0].inputs == {"message": message} and not found[0].missing


@pytest.mark.parametrize("text", ["what is claude code?", "open notepad", "play some lofi on youtube",
                                  "ask claude code in the folder C to fix tests"])
def test_unrelated_requests_get_no_strong_recipe(text):
    from app.services import recipes

    assert recipes.strong_match(text) is None


def test_the_whole_instruction_is_never_the_message():
    from app.services import recipes

    r = recipes.get(RECIPE)
    for wrong in (REQUEST, "say hi to claude code"):  # the live mistake typed "say hi to claude code" (21 chars)
        fixed = recipes.fix_step_args("device.run_recipe", {"recipe": RECIPE, "inputs": {"message": wrong}}, REQUEST)
        assert fixed["inputs"] == {"message": "hi"}
        with pytest.raises(recipes.RecipeError, match="only the text"):
            recipes.prepare_inputs(r, {"message": wrong}, user_text=REQUEST)
    assert recipes.prepare_inputs(r, {"message": "hi"}, user_text=REQUEST) == {"message": "hi"}
    legit = "ask claude code in vs code: what version of claude code is this"
    assert recipes.prepare_inputs(r, {"message": "what version of claude code is this"}, user_text=legit)
    assert recipes.fix_step_args("device.type", {"text": REQUEST}, REQUEST) == {"text": REQUEST}


def test_the_approval_shows_the_exact_message_and_is_high_risk():
    from app.services.planner import Intent, PlanRun, StepRec
    from app.skills import schema as S
    from app.skills.tools import call_risk, call_rule_reason

    args = {"recipe": RECIPE, "inputs": {"message": "hi"}, "device": "this device"}
    reason = call_rule_reason("device.run_recipe", args)
    assert reason and "exactly this message is sent: “hi”" in reason and "AI coding agent" in reason
    assert call_risk("device.run_recipe", args) == ("high", False)
    assert call_rule_reason("device.run_recipe", {**args, "dry_run": True}) is None  # a dry run only locates
    run_ = PlanRun(None, 1, 1, REQUEST, "medium", 8, Intent(["device"], True, False))  # type: ignore[arg-type]
    run_.steps = [StepRec("s1", "device.run_recipe", args)]
    assert run_.gate_reason(run_.steps[0], S.render_args(args, run_.scope())[0])


# ----------------------------------------------------------------------------- device.run_recipe end to end
def test_run_recipe_asks_first_with_the_exact_message_then_runs_every_step_checked(auth_client, app, clean_devices,
                                                                                  fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    desk = FakeDesk([BRAVE, VSCODE])  # Brave has the focus, like in the live failure
    agent = attach(fake_sio, device_id, token, desk, ocr=ClaudeScreen(desk))
    before = {a["id"] for a in pending(auth_client)}
    res = call("device.run_recipe", {"recipe": RECIPE, "inputs": {"message": "hi"}, "device": "Gaming PC"})
    assert res["status"] == "awaiting_approval" and agent.commands == [] and desk.events == []
    appr = next(a for a in pending(auth_client) if a["id"] == res["approval_id"])
    assert appr["kind"] == "device.recipe" and appr["risk"] == "high"
    assert appr["preview"]["text"] == "hi" and "exactly this message is sent: “hi”" in appr["summary"]
    r = auth_client.post(f"/api/approvals/{appr['id']}", json={"approve": True}, headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    assert desk.focused == VSCODE["id"]
    acted = [e for e in desk.events if e[0] in ("hotkey", "press", "write", "click")]
    assert all(e[-1] == "Code.exe" for e in acted), acted  # nothing went to Brave
    assert ("hotkey", ("ctrl", "1"), "Code.exe") in acted and ("hotkey", ("alt", "y"), "Code.exe") in acted
    writes = [e for e in acted if e[0] == "write"]
    assert writes == [("write", "hi", "Code.exe")]  # only the message, typed once
    kinds = [e[0] for e in acted]
    assert kinds.index("click") < kinds.index("write") < kinds.index("hotkey", kinds.index("write"))
    assert acted[-1] == ("hotkey", ("enter",), "Code.exe")
    sent = [c for c in agent.commands if c["action"] == "type_text"]
    assert sent[0]["args"]["expect_window"] == "vscode" and "enter" not in sent[0]["args"]
    enter = next(c for c in agent.commands if c["action"] == "hotkey" and c["args"]["keys"] == ["enter"])
    assert enter["approved"] is True  # covered by the user's approval of the whole run (no second dialog)
    assert {a["id"] for a in pending(auth_client)} == before


def test_a_planner_approved_recipe_runs_once_without_a_second_dialog(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    desk = FakeDesk([VSCODE, BRAVE])
    attach(fake_sio, device_id, token, desk, ocr=ClaudeScreen(desk))
    shown = {"recipe": RECIPE, "inputs": {"message": "hi"}, "device": "Gaming PC"}
    before = len(pending(auth_client))
    res = call("device.run_recipe", shown, approved_ctx("device.run_recipe", shown))
    assert res["ok"] and res["done"] and res.get("approval_ref"), res
    assert [s["status"] for s in res["steps"] if not s.get("fallback_of")].count("failed") == 0
    assert "typed 2 character(s)" in res["message"] and len(pending(auth_client)) == before
    other = {**shown, "inputs": {"message": "delete everything"}}  # a different message is never covered
    again = call("device.run_recipe", other, approved_ctx("device.run_recipe", shown))
    assert again["status"] == "awaiting_approval"


def test_the_recipe_stops_honestly_when_vs_code_will_not_come_to_the_front(auth_client, app, clean_devices,
                                                                           fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    desk = FakeDesk([BRAVE, VSCODE], locked=True)  # Windows' foreground lock keeps Brave in front
    attach(fake_sio, device_id, token, desk, ocr=ClaudeScreen(desk))
    shown = {"recipe": RECIPE, "inputs": {"message": "hi"}, "device": "Gaming PC"}
    res = call("device.run_recipe", shown, approved_ctx("device.run_recipe", shown))
    assert res["ok"] is False and res["retryable"] is False
    assert "Stopped on Gaming PC at step 1" in res["message"] and "Brave still has the focus" in res["message"]
    assert "Nothing after that step ran" in res["message"]
    assert [e for e in desk.events if e[0] in ("write", "press", "hotkey", "click")] == []


def test_enter_is_never_pressed_when_the_text_is_not_in_claude_codes_box(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    desk = FakeDesk([VSCODE])

    class Stuck(ClaudeScreen):
        def typed(self) -> str:  # the typed text never shows up in the input box
            return ""

    attach(fake_sio, device_id, token, desk, ocr=Stuck(desk))
    shown = {"recipe": RECIPE, "inputs": {"message": "hi"}, "device": "Gaming PC"}
    res = call("device.run_recipe", shown, approved_ctx("device.run_recipe", shown))
    assert res["ok"] is False and "Check that the message is in Claude Code's input box" in res["message"]
    assert not any(e[0] == "hotkey" and "enter" in e[1] for e in desk.events)


def test_the_status_bar_fallback_opens_claude_code(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    desk = FakeDesk([VSCODE])
    screen = ClaudeScreen(desk, show_input=False)  # the panel is closed: only the status-bar item is visible
    original = screen.screen_texts

    def texts():
        if any(e[0] == "click" for e in desk.events):  # clicking "Claude Code" (bottom right) opens the panel
            screen.show_input = True
        return original()

    screen.screen_texts = texts
    attach(fake_sio, device_id, token, desk, ocr=screen)
    shown = {"recipe": RECIPE, "inputs": {"message": "hi"}, "device": "Gaming PC"}
    res = call("device.run_recipe", shown, approved_ctx("device.run_recipe", shown))
    assert res["ok"], res["message"]
    fallback = [s for s in res["steps"] if s.get("fallback_of") == "input"]
    assert fallback and fallback[0]["id"] == "input_status" and fallback[0]["status"] == "ok"
    assert ("write", "hi", "Code.exe") in desk.events


def test_a_dry_run_only_locates_and_never_acts(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    desk = FakeDesk([VSCODE, BRAVE])
    agent = attach(fake_sio, device_id, token, desk, ocr=ClaudeScreen(desk))
    before = len(pending(auth_client))
    res = call("device.run_recipe", {"recipe": RECIPE, "inputs": {"message": "hi"}, "device": "Gaming PC",
                                     "dry_run": True})
    assert res["ok"] and res["dry_run"] and res["done"] is False, res
    assert desk.events == [] and desk.focus_calls == []
    assert {c["action"] for c in agent.commands} <= {"list_windows", "ocr_screen", "click_text"}
    assert all(c["args"].get("dry_run") for c in agent.commands if c["action"] == "click_text")
    located = next(s for s in res["steps"] if s["id"] == "input")
    assert located["at"] == {"x": 650, "y": 995} and "nothing was typed" in res["message"]
    assert len(pending(auth_client)) == before  # a dry run never asks


# ----------------------------------------------------------------------------- the right window for plain tools
def test_old_agents_never_get_window_checks_they_would_ignore(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Old PC")
    desk = FakeDesk([BRAVE, VSCODE])
    agent = attach(fake_sio, device_id, token, desk, features=False)
    res = call("device.type", {"device": "Old PC", "text": "hi", "expect_window": "VS Code"})
    assert res["ok"] is False and "older Elvin agent" in res["error"] and agent.commands == []
    rec = call("device.run_recipe", {"recipe": RECIPE, "inputs": {"message": "hi"}, "device": "Old PC"})
    assert rec["ok"] is False and ("older Elvin agent" in rec["error"] or "1.2" in rec["error"])
    assert desk.events == []


def test_typing_after_a_launch_goes_to_that_app_or_nowhere(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    desk = FakeDesk([BRAVE, VSCODE])
    agent = attach(fake_sio, device_id, token, desk)
    turn = {"assistant_id": 4242}
    launched = call("device.launch_app", {"device": "Gaming PC", "app": "VS Code"}, tctx(extra=dict(turn)))
    assert launched["ok"] and launched["focused"] and launched["window"] == "Visual Studio Code", launched
    typed = call("device.type", {"device": "Gaming PC", "text": "hi"}, tctx(extra=dict(turn)))
    assert typed["ok"], typed
    assert agent.commands[-1]["args"]["expect_window"] == "VS Code"
    desk.focused = BRAVE["id"]  # the user clicked Brave meanwhile
    again = call("device.type", {"device": "Gaming PC", "text": "hi"}, tctx(extra=dict(turn)))
    assert again["ok"] is False and again["window_mismatch"] and again["focused_window"] == "Brave"
    assert "nothing was typed" in again["error"] and again["retryable"] is False
    assert [e for e in desk.events if e[0] == "write"] == [("write", "hi", "Code.exe")]
    other_turn = call("device.type", {"device": "Gaming PC", "text": "plain"}, tctx(extra={"assistant_id": 1}))
    assert other_turn["ok"] and "expect_window" not in agent.commands[-1]["args"]  # unchanged without a launch


def test_an_old_agent_typing_into_another_window_fails_honestly(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Old PC")
    desk = FakeDesk([BRAVE, VSCODE])
    attach(fake_sio, device_id, token, desk, features=False)
    turn = {"assistant_id": 777}
    assert call("device.launch_app", {"device": "Old PC", "app": "VS Code"}, tctx(extra=dict(turn)))["ok"]
    res = call("device.type", {"device": "Old PC", "text": "hi"}, tctx(extra=dict(turn)))
    assert res["ok"] is False and res["status"] == "wrong_window"
    assert "went into Brave, not VS Code" in res["error"] and "update it" in res["error"]


def test_focus_window_tool(auth_client, app, clean_devices, fake_sio):
    device_id, token = pair_device(auth_client, app, "Gaming PC")
    desk = FakeDesk([BRAVE, VSCODE])
    attach(fake_sio, device_id, token, desk)
    res = call("device.focus_window", {"device": "Gaming PC", "app": "VS Code"})
    assert res["ok"] and desk.focused == VSCODE["id"] and "focused Visual Studio Code" in res["summary"]
    assert call("device.focus_window", {"device": "Gaming PC"})["ok"] is False
    listed = call("device.command", {"device": "Gaming PC", "action": "list_windows", "args": {}})
    assert listed["ok"] and listed["data"]["count"] == 2


def test_the_device_controller_routes_claude_code_in_vs_code_to_the_recipe(auth_client, app, clean_devices,
                                                                          fake_sio):
    from app.skills.registry import get_handler

    device_id, token = pair_device(auth_client, app, "Gaming PC")
    desk = FakeDesk([VSCODE])
    attach(fake_sio, device_id, token, desk, ocr=ClaudeScreen(desk))
    res = asyncio.run(get_handler("device-controller")(tctx(), {"request": "say hi to claude code in vs code on "
                                                                           "my gaming pc"}))
    assert res["status"] == "awaiting_approval", res
    appr = next(a for a in pending(auth_client) if a["id"] == res["approval_id"])
    assert appr["kind"] == "device.recipe" and appr["preview"]["text"] == "hi" and desk.events == []


def test_recipe_tool_contract():
    from app.skills.tools import FLOWS, TOOLS, flow

    assert TOOLS["device.run_recipe"].category == "devices" and not TOOLS["device.run_recipe"].needs_approval
    assert FLOWS["device.run_recipe"] == ("private", "egress")
    assert flow("device.command", {"action": "list_windows"}) == ("private", "read")
    assert flow("device.command", {"action": "focus_window"}) == ("private", "egress")
    assert Path("training/recipes").is_dir() or Path(__file__).parents[1].joinpath("training", "recipes").is_dir()
