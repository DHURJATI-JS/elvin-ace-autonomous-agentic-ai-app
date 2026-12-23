"""Clicking what the user describes and typing into documents (app/services/ui_operate.py, device.click_on,
device.open_document, agent 1.5): by name first, else by looking with the grid; the real cursor goes to the exact
point only with the user's approval, inside that app's window, never on a Delete nobody asked for or under another
window; a miss is noticed and the next candidate tried; the marked picture comes back to the chat. A drawn window and
a scripted "eye": no real screen, mouse or model."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_devices_support.py

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from tests.conftest import api_headers
from tests.test_devices_recipes import approved_ctx, attach, call, pending
from tests.test_devices_support import clean_devices, fake_sio, load_agent, pair_device  # noqa: F401
from tests.test_devices_windows_support import FakeDesk
from tests.test_vision_grid_support import Desk, Dev, Eye, draw_window, inside

A = load_agent()


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    from app.services import ui_operate

    async def pause(_s: float) -> None:
        return None

    monkeypatch.setattr(ui_operate, "_pause", pause)


def operator(desk: Any, eye: Any, *, target: str | None = None, text: str | None = None, named: bool = False,
             visual: bool = False, approved: bool = True, app: str = "Spotify", goal: str = "click it", dev: Any = None,
             **kw: Any) -> Any:
    from app.services import ui_operate

    scope = ui_operate.Scope(goal=goal, app=ui_operate.profile_for(app, goal), text=text, target=target,
                             named_click=named, visual=visual)
    return ui_operate.Operator(dev or Dev(), scope, commander=desk, use_model=False, vision=eye,
                               approval_ref=99 if approved else None, **kw)


# ----------------------------------------------------------------------------- the visual click
@pytest.mark.parametrize("dpi", [1.0, 1.5])
def test_a_thing_without_a_name_is_found_by_looking_and_clicked_exactly(monkeypatch, dpi):
    image, truth = draw_window()
    desk = Desk(image, truth, origin=(-640, 80), dpi=dpi, live=("blue circle",))
    op = operator(desk, Eye(monkeypatch, truth["blue circle"]), target="the blue circle")
    res = asyncio.run(op.run())
    assert res["ok"] is True, res
    x, y = desk.clicks[0]
    assert desk.hit(x, y) == "blue circle" and len(desk.clicks) == 1
    click = desk.sent("click_xy")[0]
    assert click["expect_window"] == "Spotify" and click["glide"] is True
    assert next(g for n, _a, g in desk.calls if n == "click_xy") is True  # under the user's approval
    assert "clicked “the blue circle”" in res["message"] and "grid" in res["message"]
    assert [e["action"] for e in res["steps"]] == ["click", "visual_click"]  # by its name first


def test_a_miss_is_noticed_and_the_next_candidate_is_tried(monkeypatch):
    image, truth = draw_window()
    desk = Desk(image, truth, live=("green triangle",))
    eye = Eye(monkeypatch, truth["green triangle"])
    seen: list[Any] = []

    async def wrong_first(messages: Any, schema: Any = None) -> Any:
        answer = await Eye.__call__(eye, messages, schema)
        seen.append(answer)
        if answer.get("box"):
            red = next(i for i, b in enumerate(eye.asked[-1]["boxes"], 1)
                       if inside(truth["red square"], (b[0] + b[2]) / 2, (b[1] + b[3]) / 2))
            return {"box": red, "confidence": 0.8, "reason": "this one", "other": [answer["box"]]}
        return answer

    res = asyncio.run(operator(desk, wrong_first, target="the green triangle", visual=True).run())
    assert [desk.hit(*c) for c in desk.clicks] == ["red square", "green triangle"], res
    assert res["ok"] is True and "nothing changed" in res["message"]
    assert len(desk.sent("screenshot")) == 3  # before, after the miss, after the hit


def test_a_click_that_changes_nothing_is_never_reported_as_done(client, monkeypatch):
    image, truth = draw_window()
    desk = Desk(image, truth)  # nothing reacts
    res = asyncio.run(operator(desk, Eye(monkeypatch, truth["red square"]), target="the red square", visual=True,
                               max_steps=2).run())
    assert res["ok"] is False and "changed nothing" in res["error"]
    assert "Done" not in res["message"] and res["status"] == "needs_steps"


def test_putting_the_cursor_into_a_box_counts_as_a_hit_and_the_text_goes_there(monkeypatch):
    image, truth = draw_window()
    desk = Desk(image, truth, focus_box="message box")
    eye = Eye(monkeypatch, truth["message box"])
    res = asyncio.run(operator(desk, eye, text="hello", goal="write hello to Ana").run())
    assert res["ok"] is True and desk.typed == ["hello"], res
    assert desk.hit(*desk.clicks[0]) == "message box"
    assert not [a for a in desk.sent("hotkey") if a["keys"] == ["enter"]]  # Enter was not approved


def test_without_approval_or_vision_nothing_is_clicked_by_position(client, monkeypatch):
    image, truth = draw_window()
    for options in ({"approved": False}, {"dev": type("Old", (Dev,), {"capabilities": ("focus_window",
                                                                                       "click_element")})()}):
        desk = Desk(image, truth)
        eye = Eye(monkeypatch, truth["red square"])
        res = asyncio.run(operator(desk, eye, target="the red square", max_steps=3, **options).run())
        assert res["ok"] is False and desk.clicks == [] and eye.asked == [] and desk.sent("screenshot") == []


@pytest.mark.parametrize(("name", "target", "named", "clicked"), [
    ("Delete playlist", "the blue button", True, False),       # what is there is not what was described
    ("Delete playlist", "the Delete button, blue", True, True),  # the user said Delete, and approved it
    ("Send", "the Send button", False, False),                  # device.operate never clicks gated buttons
    ("Play", "the blue button", True, True)])
def test_what_is_really_under_the_point_is_judged(client, monkeypatch, name, target, named, clicked):
    image, truth = draw_window()
    desk = Desk(image, truth, live=("blue button",))
    desk.outline = [{"role": "button", "name": name, "box": desk.screen_box("blue button")}]
    res = asyncio.run(operator(desk, Eye(monkeypatch, truth["blue button"]), target=target, named=named, visual=True,
                               max_steps=2).run())
    assert bool(desk.clicks) is clicked and res["ok"] is clicked, res
    if not clicked:
        assert "outside what you approved" in res["error"]


def test_text_under_the_point_is_read_where_there_is_no_ui_automation(client, monkeypatch):
    image, truth = draw_window()
    desk = Desk(image, truth, live=("blue button",))
    asked: list[Any] = []

    async def with_text(action: str, args: dict[str, Any], allow_gated: bool = False) -> dict[str, Any]:
        res = await Desk.__call__(desk, action, args, allow_gated)
        if action == "find_element" and args.get("region"):
            asked.append(args["region"])
            res["result"]["lines"] = [{"text": "Delete all", "box": desk.screen_box("blue button")}]
        return res

    res = asyncio.run(operator(with_text, Eye(monkeypatch, truth["blue button"]), target="the blue button",
                               named=True, visual=True, max_steps=2).run())
    assert desk.clicks == [] and "Delete all" in res["error"]
    x0, y0, x1, y1 = asked[0]
    assert 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1 and x1 - x0 < 0.25 and y1 - y0 < 0.12  # only around the point


def test_a_goal_without_anything_to_click_or_type_is_not_claimed_as_done(client):
    image, truth = draw_window()
    res = asyncio.run(operator(Desk(image, truth), None, goal="sort my playlists by mood").run())
    assert res["ok"] is False and "step by step" in res["message"]
    opened = asyncio.run(operator(Desk(image, truth, running=False), None, goal="open Spotify").run())
    assert opened["ok"] is True and "started Spotify" in opened["message"]


# ----------------------------------------------------------------------------- Word and other editors
class Editor:
    """A word processor: Ctrl+N gives a new page, text goes in at the cursor (line breaks only with the approval)."""

    def __init__(self, *, start_screen: bool = False, uia: bool = True) -> None:
        self.start_screen, self.uia = start_screen, uia
        self.calls: list[tuple[str, dict[str, Any], bool]] = []
        self.pages = [""]

    async def __call__(self, action: str, args: dict[str, Any], allow_gated: bool = False) -> dict[str, Any]:
        self.calls.append((action, dict(args), allow_gated))
        ok = {"status": "ok", "result": {}}
        if action == "click_element":
            if self.start_screen and args["name"] == "Blank document":
                self.pages.append("")
                return ok
            return {"status": "error", "error": "“Blank document” is not in Word"}
        if action == "hotkey" and args["keys"] == ["ctrl", "n"]:
            self.pages.append("")
            return ok
        if action in ("set_text", "type_text"):
            if "\n" in args["text"] and not allow_gated:
                return {"status": "refused", "error": "Pressing Enter may send or submit something"}
            if action == "set_text" and not self.uia:
                return {"status": "refused", "error": "could not tell which field of Word has the cursor - nothing was "
                                                      "typed"}
            self.pages[-1] += args["text"]
            return {"status": "ok", "result": {"typed_chars": len(args["text"]), "verified": None}}
        if action == "ocr_screen":
            found = args["find"][0] in self.pages[-1]
            return {"status": "ok", "result": {"matches": [{"text": args["find"][0]}] if found else []}}
        return ok


@pytest.mark.parametrize(("start_screen", "uia"), [(False, True), (True, True), (False, False)])
def test_a_document_is_typed_into_a_new_page_never_into_an_open_one(start_screen, uia):
    word = Editor(start_screen=start_screen, uia=uia)
    text = "Green tea\n\nIt is made from unoxidised leaves.\nIt is drunk all over the world."
    res = asyncio.run(operator(word, None, text=text, app="Word", goal="create a new document about tea").run())
    assert res["ok"] is True and word.pages == ["", text], res
    assert "opened a new page" in res["message"] and "(checked)" in res["message"] and res["submitted"] is False
    assert not [a for n, a, _g in word.calls if n == "set_text" and a.get("mode") == "replace"]  # never Ctrl+A


def test_text_for_an_open_document_goes_to_the_cursor():
    word = Editor()
    res = asyncio.run(operator(word, None, text="Best regards", app="Word", goal="type Best regards at the cursor")
                      .run())
    assert res["ok"] is True and word.pages == ["Best regards"]


def test_line_breaks_in_a_chat_box_still_need_the_agent_rules(monkeypatch):
    image, truth = draw_window()
    desk = Desk(image, truth, focus_box="message box")
    asyncio.run(operator(desk, Eye(monkeypatch, truth["message box"]), text="a\nb", goal="write to Ana", max_steps=3,
                         ).run())
    assert all(g is False for n, _a, g in desk.calls if n in ("set_text", "type_text"))


# ----------------------------------------------------------------------------- the agent: click_xy, documents
def dispatcher_for(desk: FakeDesk) -> Any:
    from tests.test_devices_windows_support import desk_dispatcher

    return desk_dispatcher(desk)


SPOTIFY = {"id": 31, "title": "Spotify Premium", "process": "Spotify.exe", "class": "Chrome_WidgetWin_1", "pid": 900,
           "rect": {"left": -1800, "top": 100, "width": 1200, "height": 760}}


def test_click_xy_stays_in_the_window_also_left_of_the_first_monitor_and_never_under_another():
    desk = FakeDesk([SPOTIFY], focused=31)
    agent = dispatcher_for(desk)
    cmd = {"action": "click_xy", "requested_by": "ai", "approved": True}
    good = asyncio.run(agent.handle({**cmd, "args": {"x": -1700, "y": 200, "expect_window": "Spotify"}}))
    assert good["status"] == "ok", good
    outside = asyncio.run(agent.handle({**cmd, "args": {"x": 50, "y": 200, "expect_window": "Spotify"}}))
    assert outside["status"] == "refused" and "outside" in outside["error"]
    agent.windows.at_point = lambda x, y: {"id": 77, "pid": 5, "title": "Reminder", "process": "toast.exe"}
    covered = asyncio.run(agent.handle({**cmd, "args": {"x": -1700, "y": 200, "expect_window": "Spotify"}}))
    assert covered["status"] == "refused" and "covers" in covered["error"]
    agent.windows.at_point = lambda x, y: {"id": 78, "pid": 900, "title": "", "process": "Spotify.exe"}  # its own menu
    menu = asyncio.run(agent.handle({**cmd, "args": {"x": -1700, "y": 200, "expect_window": "Spotify"}}))
    assert menu["status"] == "ok"
    unapproved = asyncio.run(agent.handle({**cmd, "approved": False,
                                           "args": {"x": -1700, "y": 200, "expect_window": "Spotify"}}))
    assert unapproved["status"] == "refused" and "approval" in unapproved["error"]


def test_server_rules_for_the_new_arguments():
    from app.services import devices as svc

    with pytest.raises(svc.DeviceError, match="expect_window"):
        svc.validate_command("click_xy", {"x": -5, "y": 5})
    assert svc.validate_command("click_xy", {"x": -5, "y": 5, "expect_window": "Spotify"})[1]["x"] == -5
    assert svc.needs_approval("click_xy", {"x": 5, "y": 5, "expect_window": "Spotify"}, "ai")
    for bad in ("../secret", "C:\\x.docx", "a/b"):
        with pytest.raises(svc.DeviceError, match="not a path"):
            svc.validate_command("open_document", {"name": bad})
    old = Dev(("expect_window", "region"))
    with pytest.raises(svc.DeviceError, match=r"1\.5"):
        svc.ensure_window_args(old, "screenshot", {"expect_window": "Spotify"})
    svc.ensure_window_args(Dev(), "screenshot", {"expect_window": "Spotify"})


def test_the_agent_opens_documents_by_name_and_only_documents(tmp_path, monkeypatch):
    docs = tmp_path / "Documents"
    (docs / "Work").mkdir(parents=True)
    for name in ("Budget 2026.docx", "Budget 2026 draft.docx", "Budget.exe", "Thesis.pdf", "Budget 2026.docm"):
        (docs / "Work" / name).write_bytes(b"x")
    (tmp_path / "Budget 2026 secret.docx").write_bytes(b"x")  # outside the folders
    monkeypatch.setattr(A, "document_roots", lambda os_name, extra=None: [("Documents", str(docs))])
    agent = dispatcher_for(FakeDesk([SPOTIFY], focused=31))
    opened: list[str] = []
    agent.runner.startfile = opened.append

    def ask(name: str) -> dict[str, Any]:
        return asyncio.run(agent.handle({"action": "open_document", "requested_by": "ai", "args": {"name": name}}))

    found = ask("budget 2026")
    assert found["status"] == "ok" and opened[0].endswith("Budget 2026.docx"), found
    assert found["result"]["folder"] == "Documents/Work" and "Budget 2026 draft.docx" in json.dumps(found["result"])
    assert "secret" not in json.dumps(found) and str(tmp_path) not in json.dumps(found["result"])
    assert ask("Thesis.pdf")["status"] == "ok" and opened[1].endswith("Thesis.pdf")
    assert ask("Budget.exe")["status"] == "refused" and "programs" in ask("Budget.exe")["error"]
    assert ask("holiday plan")["status"] == "error" and "Documents" in ask("holiday plan")["error"]
    assert ask("..\\x")["status"] == "refused" and len(opened) == 2
    off = A.Dispatcher(A.Policy({**A.DEFAULT_POLICY, "documents": {"enabled": False}}), os_name="windows")
    assert "open_document" not in off.capabilities()


def test_a_chromium_window_gets_a_moment_to_build_its_elements(monkeypatch):
    """Live (VS Code): the first UI Automation look found nothing, the next one everything."""
    from tests.test_devices_agent_uia import CODE, INPUT, FakeUia, dispatcher

    class Waking(FakeUia):
        looks = 0

        async def snapshot(self, hwnd: int, rect: Any = None, limits: Any = None) -> list[dict[str, Any]]:
            self.looks += 1
            return await super().snapshot(hwnd, rect, limits) if self.looks > 2 else []

    monkeypatch.setattr(A, "UIA_WAKE_PAUSES", (0.0, 0.0, 0.0))
    uia = Waking([INPUT])
    agent = dispatcher(uia)
    cmd = {"action": "find_element", "requested_by": "ai",
           "args": {"window": CODE["title"], "name": "Message input", "ocr": False}}
    found = asyncio.run(agent.handle(cmd))
    assert found["result"]["found"] is True and uia.looks == 3, found
    asyncio.run(agent.handle({**cmd, "args": {**cmd["args"], "name": "No such thing"}}))
    assert uia.looks == 4  # waited for once, not at every look


def test_policy_v5_gets_open_document_and_narrowed_ones_do_not():
    v5 = {"version": 5, "allow_commands": list(A.V5_ALLOW_COMMANDS)}
    assert A.Policy(v5).command_allowed("open_document")[0] and A.Policy(v5).data["version"] == 7  # on to v7
    assert not A.Policy({**v5, "deny_commands": ["open_document"]}).command_allowed("open_document")[0]
    narrowed = A.Policy({"version": 5, "allow_commands": ["open_url"]})
    assert not narrowed.command_allowed("open_document")[0] and narrowed.data["version"] == 5


# ----------------------------------------------------------------------------- the tools, end to end (real dispatcher)
class DrawnScreen:
    """The agent's screen: the drawn window at SPOTIFY's place."""

    def __init__(self, image: Any) -> None:
        self.image = image

    @staticmethod
    def available() -> bool:
        return True

    def grab_rect(self, rect: dict[str, int]) -> Any:
        return self.image.copy()

    def grab(self, monitor: int = 1) -> Any:
        return self.image.copy(), dict(SPOTIFY["rect"])


def spotify_agent(auth_client: Any, app: Any, fake: Any, image: Any, truth: dict[str, Any], live: str) -> tuple:
    from PIL import ImageDraw

    device_id, token = pair_device(auth_client, app)
    desk = FakeDesk([SPOTIFY], focused=31)
    agent = attach(fake, device_id, token, desk)
    screen = DrawnScreen(image.copy())
    agent.dispatcher.screen = screen
    clicks: list[tuple[int, int]] = []

    def click(x: int, y: int, button: str = "left", clicks_: int = 1) -> None:
        clicks.append((x, y))
        if inside(truth[live], x + 1800 + 0.5, y - 100 + 0.5):
            ImageDraw.Draw(screen.image).rectangle([400, 150, 800, 280], fill=(20, 20, 30))

    agent.dispatcher.gui.click = click
    return device_id, agent, clicks


def test_click_on_asks_in_the_users_words_then_clicks_and_shows_where(auth_client, app, clean_devices, fake_sio,
                                                                     monkeypatch):
    from app.services import vision_grid as vg

    image, truth = draw_window()
    eye = Eye(monkeypatch, truth["blue circle"])
    monkeypatch.setattr(vg, "ask_model", eye)
    monkeypatch.setattr(vg, "vision_ready", lambda: True)
    device_id, agent, clicks = spotify_agent(auth_client, app, fake_sio, image, truth, "blue circle")
    args = {"description": "the blue circle at the top right", "app": "Spotify", "device": device_id}
    res = call("device.click_on", args)
    dialogs = len(pending(auth_client))
    assert res["status"] == "awaiting_approval" and agent.commands == [] and clicks == []
    appr = next(a for a in pending(auth_client) if a["id"] == res["approval_id"])
    assert "the blue circle at the top right" in appr["summary"] and "Spotify" in appr["title"]
    res = call("device.click_on", args, approved_ctx("device.click_on", args))
    assert res["ok"] is True and res["done"] is True, res
    x, y = clicks[0]
    assert inside(truth["blue circle"], x + 1800 + 0.5, y - 100 + 0.5) and len(clicks) == 1
    assert [c["action"] for c in agent.commands] == ["focus_window", "screenshot", "find_element", "find_element",
                                                      "click_xy", "screenshot"]
    assert agent.commands[4]["approved"] is True and len(pending(auth_client)) == dialogs  # no second one
    art = res["artifacts"][0]
    assert art["type"] == "image" and "cell F1" in art["title"] and art["url"].endswith("?v=grid")
    shown = auth_client.get(art["url"])
    assert shown.status_code == 200 and shown.headers["content-type"] == "image/jpeg"
    from io import BytesIO

    from PIL import Image

    marked = Image.open(BytesIO(shown.content)).convert("RGB")
    assert marked.size == image.size
    r, g, b = marked.getpixel((round((truth["blue circle"][0] + truth["blue circle"][2]) / 2), 95))
    assert r > 180 and g < 120 and b < 130  # the cross-hair is drawn where it clicked


def test_without_a_vision_model_the_miss_says_both_reasons(auth_client, app, clean_devices, fake_sio, monkeypatch):
    from app.services import vision_grid as vg

    monkeypatch.setattr(vg, "vision_ready", lambda: False)
    image, truth = draw_window()
    device_id, agent, clicks = spotify_agent(auth_client, app, fake_sio, image, truth, "blue circle")
    args = {"description": "Shuffle", "app": "Spotify", "device": device_id}
    res = call("device.click_on", args, approved_ctx("device.click_on", args))
    assert res["ok"] is False and clicks == [] and "screenshot" not in [c["action"] for c in agent.commands]
    assert "“Shuffle” is not in" in res["error"] and "needs a reachable vision model" in res["error"], res["error"]


def test_click_on_needs_an_app_and_says_so(auth_client, app, clean_devices, fake_sio):
    image, truth = draw_window()
    device_id, agent, clicks = spotify_agent(auth_client, app, fake_sio, image, truth, "blue circle")
    res = call("device.click_on", {"description": "the gear icon", "device": device_id})
    assert res["ok"] is False and "which app" in res["error"] and agent.commands == [] and clicks == []


def test_launching_a_website_by_name_opens_the_browser(auth_client, app, clean_devices, fake_sio):
    image, truth = draw_window()
    device_id, agent, _clicks = spotify_agent(auth_client, app, fake_sio, image, truth, "blue circle")
    res = call("device.launch_app", {"device": device_id, "app": "YouTube"})
    assert res["ok"] is True and "website" in res["note"]
    assert [(c["action"], c["args"]) for c in agent.commands] == [("open_url", {"url": "https://www.youtube.com/"})]


def test_open_document_prefers_this_apps_document_then_the_device(auth_client, app, clean_devices, fake_sio,
                                                                 monkeypatch, tmp_path):
    image, truth = draw_window()
    device_id, agent, _clicks = spotify_agent(auth_client, app, fake_sio, image, truth, "blue circle")
    made = auth_client.post("/api/office/files", headers=api_headers(auth_client),
                            json={"kind": "doc", "title": "Zebra crossing plan"})
    assert made.status_code in (200, 201), made.text
    res = call("device.open_document", {"name": "zebra crossing plan", "device": device_id})
    assert res["ok"] is True and res["artifacts"][0]["url"].startswith("/office/doc/"), res
    assert "Zebra crossing plan" in res["message"] and agent.commands == []  # not this PC: the link opens it
    (tmp_path / "Quarterly numbers.xlsx").write_bytes(b"x")
    monkeypatch.setattr(A, "document_roots", lambda os_name, extra=None: [("Documents", str(tmp_path))])
    agent.dispatcher.runner.startfile = lambda path: None
    res = call("device.open_document", {"name": "quarterly numbers", "device": device_id})
    assert res["ok"] is True and "Quarterly numbers.xlsx (in Documents)" in res["message"], res
    missing = call("device.open_document", {"name": "nothing like it", "device": device_id})
    assert missing["ok"] is False and "no document called" in missing["error"]
