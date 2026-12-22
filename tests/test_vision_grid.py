"""Grid vision (app/services/vision_grid.py): the labelled grid and its cells, the exact picture -> screen mapping at
any DPI scaling and monitor, cutting a window into things, the questions to the vision model (right cell, wrong then
right, low confidence, nonsense), close-ups when there is nothing to cut out, pictures from new and old agents - and
one check against a real window of our own with Win32 WindowFromPoint (no click, no mouse move, no model)."""

from __future__ import annotations

import asyncio
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from tests.test_devices_support import load_agent
from tests.test_vision_grid_support import Desk, Dev, Eye, centre, draw_window, inside

ROOT = Path(__file__).resolve().parents[1]


def locate(eye, image, view, target="the blue circle", **kw):
    from app.services import vision_grid as vg

    options = {k: kw.pop(k) for k in ("cells", "sheet", "max_looks", "target_px") if k in kw}
    return asyncio.run(vg.Locator(eye, **options).locate(image, view, target, **kw))


def plain_view(image, left=0.0, top=0.0, dpi=1.0):
    from app.services import vision_grid as vg

    return vg.View(left, top, image.width * dpi, image.height * dpi, image.width, image.height)


# ----------------------------------------------------------------------------- the grid
def test_grid_cells_tile_the_picture_and_have_unique_names():
    from app.services import vision_grid as vg

    grid = vg.grid_for(1280, 800)
    assert (grid.cols, grid.rows) == (6, 4)
    assert (vg.grid_for(1200, 800, 96).cols, vg.grid_for(1200, 800, 96).rows) == (12, 8)
    names = [grid.name(c, r) for r in range(grid.rows) for c in range(grid.cols)]
    assert names[0] == "A1" and names[-1] == "F4" and len(set(names)) == 24
    assert sum((b[2] - b[0]) * (b[3] - b[1]) for b in (grid.box(c, r) for c in range(6) for r in range(4))) == \
        pytest.approx(1280 * 800)
    for c in range(grid.cols):
        for r in range(grid.rows):
            assert grid.cell_at(*centre(grid.box(c, r))) == grid.name(c, r)
    assert grid.cell_at(1280, 800) == "F4" and grid.cell_at(-5, -5) == "A1"
    assert grid.around(0, 0) == (0.0, 0.0, pytest.approx(1280 / 3), 400.0)  # cut at the edges


@pytest.mark.parametrize(("text", "cell"), [
    ("C2", (2, 1)), ("c 2", (2, 1)), ("cell C-2", (2, 1)), ("2C", (2, 1)), ("C2-C3", (2, 1)), ("F4", (5, 3)),
    ("Z9", None), ("G1", None), ("A0", None), ("", None), (None, None), ("the middle", None), (17, None)])
def test_cells_are_read_the_way_models_write_them_and_only_of_this_grid(text, cell):
    from app.services import vision_grid as vg

    assert vg.grid_for(1280, 800).parse(text) == cell


def test_the_grid_is_drawn_with_labels_and_leaves_the_picture_alone():
    from app.services import vision_grid as vg

    image = Image.new("RGB", (1200, 800), (128, 128, 128))
    grid = vg.grid_for(1200, 800)
    out = vg.draw_grid(image, grid)
    assert out.size == image.size and image.getpixel((200, 100)) == (128, 128, 128)
    for col in range(1, grid.cols):
        assert out.getpixel((round(grid.box(col, 0)[0]), 150)) != (128, 128, 128)  # a line at every column
    for row in range(1, grid.rows):
        assert out.getpixel((150, round(grid.box(0, row)[1]))) != (128, 128, 128)
    for col in range(grid.cols):
        for row in range(grid.rows):
            x, y = grid.box(col, row)[:2]
            corner = out.crop((int(x) + 2, int(y) + 2, int(x) + 34, int(y) + 26))
            assert len(corner.getcolors(5000)) > 3, grid.name(col, row)  # its name is written there
            assert out.getpixel((int(x) + 100, int(y) + 120)) == (128, 128, 128)  # the middle stays free
    faint = vg.annotate(image, grid=grid, box=(300, 300, 360, 330), point=(330, 315), label="C2: Settings")
    assert faint.getpixel((330, 315)) == (239, 68, 68) and faint.size == image.size


# ----------------------------------------------------------------------------- picture -> screen, exactly
@pytest.mark.parametrize("dpi", [1.0, 1.25, 1.5, 1.75, 2.0, 3.0])
@pytest.mark.parametrize(("left", "top"), [(0, 0), (137, 41), (-1920, -200), (2560, 13)])
@pytest.mark.parametrize("shrink", [1.0, 0.6667])
def test_mapping_is_exact_at_any_scaling_monitor_and_picture_size(dpi, left, top, shrink):
    from app.services import vision_grid as vg

    w, h = round(1237 * dpi), round(811 * dpi)  # the window, physical pixels
    view = vg.View(left, top, w, h, round(w * shrink), round(h * shrink))
    assert view.to_screen(0, 0) == (left, top)
    assert view.to_screen(view.img_w, view.img_h) == (left + w - 1, top + h - 1)  # never outside the window
    rng = random.Random(7)
    agent = load_agent()
    for _ in range(200):
        sx, sy = rng.randrange(left, left + w), rng.randrange(top, top + h)
        assert view.to_screen(*view.to_image(sx + 0.5, sy + 0.5)) == (sx, sy)  # there and back: the same pixel
        x, y = rng.uniform(0, view.img_w), rng.uniform(0, view.img_h)
        mine = view.to_screen(x, y)
        theirs = agent.to_screen(x, y, {"left": left, "top": top, "width": w, "height": h}, view.img_w, view.img_h)
        assert abs(mine[0] - theirs[0]) <= 1 and abs(mine[1] - theirs[1]) <= 1  # the agent's own rule


# ----------------------------------------------------------------------------- the things in a window
@pytest.mark.parametrize("scale", [1.0, 1.5])
def test_a_window_is_cut_into_its_things(scale):
    pytest.importorskip("cv2")
    from app.services import vision_grid as vg

    image, truth = draw_window(scale=scale)
    found = vg.segments(image)
    for name, box in truth.items():
        best = max(vg._overlap(box, b) for b in found)
        assert best > 0.75, (name, round(best, 2))
    assert len(found) <= 2 * len(truth)
    sheet = vg.draw_sheet(image, found[:25])
    assert sheet.width <= 896 and sheet.height <= 896


def test_words_of_a_line_stay_together_and_toolbar_icons_apart():
    from app.services import vision_grid as vg

    words = [(10, 10, 60, 26), (65, 11, 120, 26), (126, 10, 170, 27)]
    icons = [(300, 10, 324, 34), (348, 10, 372, 34)]
    assert vg.join_words([*words, *icons]) == [(10, 10, 170, 27), *icons]
    icon = (200, 0, 240, 30)
    assert vg.merge_boxes([(0, 0, 100, 30)], [(2, 1, 99, 30), icon]) == [(0, 0, 100, 30), icon]


@pytest.mark.parametrize(("text", "place"), [
    ("the gear icon at the top right", (1.0, 0.0)), ("the button in the bottom left corner", (0.0, 1.0)),
    ("the search box at the top", (0.5, 0.0)), ("the icon on the right", (1.0, 0.5)), ("the red square", None)])
def test_places_in_a_description(text, place):
    from app.services import vision_grid as vg

    assert vg.region_hint(text) == place


# ----------------------------------------------------------------------------- asking (mocked answers)
@pytest.mark.parametrize("dpi", [1.0, 1.25, 1.5, 2.0])
def test_right_cell_then_the_right_box_gives_the_exact_point(monkeypatch, dpi):
    image, truth = draw_window()
    eye = Eye(monkeypatch, truth["blue circle"])
    view = plain_view(image, 137, 41, dpi)
    found = locate(eye, image, view, sheet=9)
    assert eye.kinds() == ["grid", "boxes"] and found.looks == 2
    x, y = view.to_screen(found.points[0].x, found.points[0].y)
    want = [137 + truth["blue circle"][0] * dpi, 41 + truth["blue circle"][1] * dpi,
            137 + truth["blue circle"][2] * dpi, 41 + truth["blue circle"][3] * dpi]
    assert inside(tuple(want), x, y)
    assert abs(x - centre(tuple(want))[0]) <= 3 * dpi and abs(y - centre(tuple(want))[1]) <= 3 * dpi
    assert found.points[0].cell == found.grid.cell_at(*centre(truth["blue circle"]))
    system, user = eye.asked[0]["messages"][0]["content"], eye.asked[0]["messages"][1]["content"]
    assert "DATA" in system and "A to F" in system and '"the blue circle"' in user[0]["text"]
    assert user[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_a_wrong_cell_is_recovered_from_the_other_things(monkeypatch):
    image, truth = draw_window()
    wrong = {"cell": "A4", "confidence": 1.0, "reason": "surely here"}  # live: Gemma was this sure, two cells off
    eye = Eye(monkeypatch, truth["blue circle"], grid_says=[wrong])
    found = locate(eye, image, plain_view(image), sheet=6)
    assert eye.kinds()[:2] == ["grid", "boxes"] and 3 <= found.looks <= 4  # not on the first sheet: the next ones
    assert inside(truth["blue circle"], found.points[0].x, found.points[0].y)


def test_low_confidence_and_nonsense_find_nothing(monkeypatch):
    image, truth = draw_window()
    for kw in ({"confidence": 0.1}, {"box_says": ["none"] * 9, "grid_says": ["none"] * 9},
               {"box_says": [{"box": 99, "confidence": 1}, {"box": "x", "confidence": "high"}, {}] * 3,
                "grid_says": [{"cell": "Z99", "confidence": 1}, {"cell": 5}, None] * 3}):
        found = locate(Eye(monkeypatch, truth["red square"], **kw), image, plain_view(image), sheet=9)
        assert found.points == [] and found.reason and found.looks <= 6


def test_several_fitting_boxes_are_asked_again_larger(monkeypatch):
    image, truth = draw_window()
    eye = Eye(monkeypatch, truth["picture 2"], other=[1, 2])
    found = locate(eye, image, plain_view(image), "the blue picture", sheet=40)
    assert eye.kinds() == ["boxes", "boxes"]  # few things: no grid question needed
    assert 2 <= len(eye.asked[1]["boxes"]) <= 4
    assert inside(truth["picture 2"], found.points[0].x, found.points[0].y)


def test_a_cell_named_by_the_user_skips_the_first_question(monkeypatch):
    image, truth = draw_window()
    eye = Eye(monkeypatch, truth["red square"])
    found = locate(eye, image, plain_view(image), "the red square", cell="E1")
    assert eye.kinds() == ["boxes"] and inside(truth["red square"], found.points[0].x, found.points[0].y)
    assert all(found.grid.cell_at(*centre(b))[0] in "DEF" for b in eye.asked[0]["boxes"])
    blind = Eye(monkeypatch, None)
    middle = locate(blind, image, plain_view(image), "something odd", cell="C3").points[0]
    assert found.grid.cell_at(middle.x, middle.y) == "C3" and middle.confidence == 0.5


def test_nothing_to_cut_out_is_searched_with_close_up_grids(monkeypatch):
    from app.services import vision_grid as vg

    image = Image.linear_gradient("L").resize((1200, 800)).convert("RGB")  # a photo-like picture without edges
    truth = (815.0, 305.0, 855.0, 345.0)
    asked: list[tuple[str, float]] = []
    state = {"box": (0.0, 0.0, 1200.0, 800.0)}
    real = vg.Locator._look

    async def look(self, picture, grid, target, found, *, close_up):
        found.looks += 1
        x0, y0 = state["box"][:2] if close_up else (0.0, 0.0)
        cx, cy = centre(truth)
        cell = grid.parse(grid.cell_at(cx - x0, cy - y0))
        bx = grid.box(*cell)
        asked.append(("close-up" if close_up else "grid", bx[2] - bx[0]))
        around = grid.around(*cell, margin=0.75 if close_up else 0.5)
        state["box"] = (max(0, x0 + around[0]), max(0, y0 + around[1]), x0 + around[2], y0 + around[3])
        state["box"] = tuple(float(int(v)) for v in state["box"][:2]) + tuple(
            float(-(-v // 1)) for v in state["box"][2:])
        return [cell], 0.9, "there"

    assert real is not look
    monkeypatch.setattr(vg, "segments", lambda _image: [])
    monkeypatch.setattr(vg.Locator, "_look", look)
    found = locate(None, image, plain_view(image), "the left eye", max_looks=8)
    assert asked[0][0] == "grid" and len(asked) >= 3 and asked[-1][1] <= vg.TARGET_PX  # smaller every time
    assert inside(truth, found.points[0].x, found.points[0].y)


def test_no_vision_model_is_said_not_guessed(client):
    from app.services import vision_grid as vg

    image, _truth = draw_window()
    real = vg.vision_ready
    try:
        vg.vision_ready = lambda: False
        with pytest.raises(vg.VisionUnavailable, match="pictures"):
            locate(None, image, plain_view(image))
    finally:
        vg.vision_ready = real


# ----------------------------------------------------------------------------- what is there, what changed
def test_the_smallest_element_under_the_point_counts():
    from app.services import vision_grid as vg

    outline = [{"role": "pane", "name": "Window", "box": [0, 0, 1000, 800]},
               {"role": "listitem", "name": "Row", "box": [100, 100, 600, 160]},
               {"role": "button", "name": "Delete", "box": [560, 110, 590, 150]}]
    lines = [{"text": "Budget", "box": [120, 110, 200, 140]}]
    window = {"width": 1000, "height": 800}
    assert vg.element_at(outline, lines, 575, 130, window)["name"] == "Delete"
    assert vg.element_at(outline, lines, 150, 130, window)["name"] == "Row"
    assert vg.element_at([], lines, 150, 130, window) == {"name": "Budget", "role": "text", "box": [120, 110, 200, 140],
                                                          "source": "ocr"}
    assert vg.element_at(outline, lines, 900, 700, window) is None


def test_changes_near_the_click_count_small_ones_far_away_do_not():
    from app.services import vision_grid as vg

    before, _ = draw_window()
    tick, clock, panel = before.copy(), before.copy(), before.copy()
    ImageDraw.Draw(tick).rectangle([600, 500, 612, 512], fill=(0, 0, 0))
    ImageDraw.Draw(clock).rectangle([1180, 20, 1190, 30], fill=(255, 255, 255))
    ImageDraw.Draw(panel).rectangle([300, 100, 700, 400], fill=(10, 10, 10))
    assert vg.changed(before, tick, (606, 506))[0] is True
    assert vg.changed(before, clock, (606, 506))[0] is False
    assert vg.changed(before, before.copy(), (606, 506)) == (False, 0.0)
    assert vg.changed(before, panel)[0] is True and vg.changed(before, before.resize((600, 380)))[0] is True


# ----------------------------------------------------------------------------- pictures from the device
def test_agent_1_5_sends_the_window_with_its_exact_place():
    from app.services import vision_grid as vg

    image, truth = draw_window()
    desk = Desk(image, truth, origin=(-300, 40), dpi=1.5)
    shot, why = asyncio.run(vg.capture(desk, Dev(), "Spotify"))
    assert why == "" and desk.sent("screenshot") == [{"expect_window": "Spotify", "max_width": 2560}]
    x, y = shot.view.to_screen(*centre(truth["red square"]))
    assert desk.hit(x, y) == "red square" and x < 1300


def test_an_older_agent_s_whole_screen_is_cut_to_the_window():
    from app.services import vision_grid as vg
    from tests.test_vision_grid_support import jpeg_b64

    image, truth = draw_window()
    screen = Image.new("RGB", (3840, 1080), (10, 10, 10))  # two monitors, the left one at negative positions
    screen.paste(image, (400, 120))
    shrunk = screen.resize((2560, 720), Image.LANCZOS)
    calls = []

    async def commander(action, args, allow_gated=False):
        calls.append((action, args))
        if action == "focus_window":
            return {"status": "ok", "result": {"window": {"app": "Spotify", "rect": {
                "left": -1520, "top": 120, "width": image.width, "height": image.height}}}}
        return {"id": 5, "status": "ok", "result": {"image_b64": jpeg_b64(shrunk), "monitor": {
            "left": -1920, "top": 0, "width": 3840, "height": 1080}}}

    shot, why = asyncio.run(vg.capture(commander, Dev(("expect_window", "region", "find_element")), "Spotify"))
    assert why == "" and [c[0] for c in calls] == ["focus_window", "screenshot"] and calls[1][1]["monitor"] == 0
    for name in ("red square", "blue button"):
        want = centre(truth[name])
        x, y = shot.view.to_screen(*shot.view.to_image(-1520 + want[0], 120 + want[1]))
        assert abs(x - (-1520 + want[0])) <= 2 and abs(y - (120 + want[1])) <= 2
        colour = shot.image.getpixel(tuple(int(v) for v in shot.view.to_image(-1520 + want[0], 120 + want[1])))
        assert sum(abs(a - b) for a, b in zip(colour, image.getpixel((int(want[0]), int(want[1]))), strict=True)) < 40


def test_agent_screenshot_of_a_window_region_reports_the_area():
    from tests.test_devices_windows_support import VSCODE, FakeDesk, desk_dispatcher

    agent = load_agent()
    dispatcher = desk_dispatcher(FakeDesk(focused=VSCODE["id"]))
    cmd = {"action": "screenshot", "requested_by": "ai", "args": {"expect_window": "VS Code"}}
    res = asyncio.run(dispatcher.handle(cmd))
    assert res["status"] == "ok" and res["result"]["area"] == VSCODE["rect"], res
    assert res["result"]["width"] <= 2560 and "Visual Studio Code" in res["result"]["message"]
    half = asyncio.run(dispatcher.handle({**cmd, "args": {"expect_window": "VS Code", "region": "right"}}))
    assert half["result"]["area"] == agent.sub_rect(VSCODE["rect"], agent.REGIONS["right"])
    other = asyncio.run(dispatcher.handle({**cmd, "args": {"expect_window": "Spotify"}}))
    assert other["status"] == "refused" and "no screenshot was taken" in other["error"]
    assert "window_shot" in agent.FEATURES


# ----------------------------------------------------------------------------- a real window of our own (Windows)
REAL_WINDOW = r'''
import ctypes, importlib.util, json, sys, time
from ctypes import wintypes
root = sys.argv[1]
sys.path.insert(0, root)
spec = importlib.util.spec_from_file_location("elvin_agent", root + "/agent/elvin_agent.py")
A = importlib.util.module_from_spec(spec); sys.modules["elvin_agent"] = A; spec.loader.exec_module(A)
A.set_dpi_awareness()
user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD] \
    + [ctypes.c_int] * 4 + [wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.WindowFromPoint.argtypes = [wintypes.POINT]; user32.WindowFromPoint.restype = wintypes.HWND
foreground = user32.GetForegroundWindow()
TOPMOST_NOACTIVATE_TOOL = 0x00000008 | 0x08000000 | 0x00000080
top = user32.CreateWindowExW(TOPMOST_NOACTIVATE_TOOL, "STATIC", "Elvin grid test", 0x80000000 | 0x00800000,
                             60, 60, 420, 300, None, None, None, None)
if not top:
    print(json.dumps({"skip": "no desktop to create a window on"})); sys.exit()
kids = {name: user32.CreateWindowExW(0, "BUTTON", name, 0x50000000, x, y, 96, 34, top, None, None, None)
        for name, x, y in (("One", 30, 40), ("Two", 280, 40), ("Three", 160, 210))}
user32.ShowWindow(top, 4)  # SW_SHOWNOACTIVATE: the user's window keeps the focus
msg, end = wintypes.MSG(), time.monotonic() + 0.6
while time.monotonic() < end:
    while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
        user32.TranslateMessage(ctypes.byref(msg)); user32.DispatchMessageW(ctypes.byref(msg))
    user32.UpdateWindow(top); time.sleep(0.02)
import asyncio
from app.services import vision_grid as vg
rect = A._Win32.rect(top)
image = A.Screen().grab_rect(rect)
view = vg.View(rect["left"], rect["top"], rect["width"], rect["height"], image.width, image.height)
out = {"rect": rect, "size": list(image.size), "segments": len(vg.segments(image)), "hits": {}, "agent": {},
       "focus_kept": user32.GetForegroundWindow() == foreground}
for name, hwnd in kids.items():
    rc = wintypes.RECT(); user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc))
    cx, cy = view.to_image((rc.left + rc.right) / 2, (rc.top + rc.bottom) / 2)
    async def ask(messages, schema=None, boxes=[None], cx=cx, cy=cy):
        near = min(range(len(shown)), key=lambda i: abs((shown[i][0] + shown[i][2]) / 2 - cx)
                   + abs((shown[i][1] + shown[i][3]) / 2 - cy))
        return {"box": near + 1, "confidence": 1.0}
    real = vg.build_sheet
    def sheet(image, boxes, target):
        global shown
        shown = list(boxes)
        return real(image, boxes, target)
    vg.build_sheet = sheet
    found = asyncio.run(vg.Locator(ask).locate(image, view, f"the {name} button"))
    vg.build_sheet = real
    x, y = view.to_screen(found.points[0].x, found.points[0].y)
    got = user32.WindowFromPoint(wintypes.POINT(x, y))
    out["hits"][name] = bool(got and int(got) == int(hwnd))
    out["agent"][name] = A._Win32.at_point(x, y).get("id") == int(top)
user32.DestroyWindow(wintypes.HWND(top))
print(json.dumps(out))
'''


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 windows")
def test_the_computed_point_lies_in_the_right_control_of_a_real_window(tmp_path):
    """A small window of our own (never the focus, gone after a second): its picture is cut into things, the chosen
    button's point is computed, and Windows itself says which control is there. No click, no mouse move, no model."""
    pytest.importorskip("cv2")
    script = tmp_path / "window.py"
    script.write_text(REAL_WINDOW, encoding="utf-8")
    env = {"ENV_FILE": str(tmp_path / "no.env"), "APP_ENV": "test", "SECRET_KEY": "x" * 40,
           "DATABASE_URL": f"sqlite+aiosqlite:///{(tmp_path / 'x.db').as_posix()}", "REDIS_ENABLED": "false"}
    done = subprocess.run([sys.executable, str(script), ROOT.as_posix()],  # noqa: S603 - our own script
                          capture_output=True, text=True, timeout=90, cwd=str(tmp_path), env={**os.environ, **env},
                          check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    data = json.loads(done.stdout.strip().splitlines()[-1])
    if data.get("skip"):
        pytest.skip(data["skip"])
    if not any(data["agent"].values()):
        pytest.skip("another always-on-top window covers the test window")
    assert data["size"] == [data["rect"]["width"], data["rect"]["height"]]  # physical pixels, one to one
    assert data["hits"] == {"One": True, "Two": True, "Three": True}, data
    assert data["agent"] == {"One": True, "Two": True, "Three": True} and data["focus_kept"], data
