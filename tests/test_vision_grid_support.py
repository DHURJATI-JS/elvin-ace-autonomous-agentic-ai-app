"""Shared helpers for the grid-vision tests (no tests here): a drawn app window with known icons, a scripted "eye" that
answers the questions over it from the truth (or wrongly, on purpose), and a fake desktop that reacts to clicks.
Nothing here looks at a real screen, moves a mouse or calls a model."""

from __future__ import annotations

import base64
import io
from typing import Any

from PIL import Image, ImageDraw

Box = tuple[float, float, float, float]


def draw_window(width: int = 1200, height: int = 760, scale: float = 1.0) -> tuple[Any, dict[str, Box]]:
    """A window without any text on its icons: (picture, {name: box in picture pixels})."""
    w, h = round(width * scale), round(height * scale)
    image = Image.new("RGB", (w, h), (246, 247, 250))
    draw = ImageDraw.Draw(image)
    boxes: dict[str, Box] = {}

    def at(*values: float) -> list[float]:
        return [v * scale for v in values]

    draw.rectangle(at(0, 0, width, 40), fill=(32, 38, 56))
    draw.rectangle(at(0, 40, 220, height), fill=(226, 230, 240))
    for i in range(6):  # plain shapes everywhere, so the target is never the only thing
        draw.ellipse(at(20, 70 + i * 60, 48, 98 + i * 60), fill=(120, 135, 170))
        boxes[f"dot {i + 1}"] = tuple(at(20, 70 + i * 60, 48, 98 + i * 60))
    draw.rectangle(at(980, 80, 1010, 110), fill=(200, 60, 60))
    boxes["red square"] = tuple(at(980, 80, 1010, 110))
    draw.polygon(at(1060, 110, 1075, 80, 1090, 110), fill=(60, 150, 90))
    boxes["green triangle"] = tuple(at(1060, 80, 1090, 110))
    draw.ellipse(at(1130, 78, 1164, 112), fill=(60, 100, 230))
    boxes["blue circle"] = tuple(at(1130, 78, 1164, 112))
    for i, color in enumerate([(240, 190, 70), (90, 170, 220), (170, 120, 210)]):
        draw.rectangle(at(300 + i * 200, 300, 460 + i * 200, 420), fill=color)
        boxes[f"picture {i + 1}"] = tuple(at(300 + i * 200, 300, 460 + i * 200, 420))
    draw.rounded_rectangle(at(300, 640, 900, 690), radius=8 * scale, fill=(255, 255, 255), outline=(90, 100, 130),
                           width=max(2, round(2 * scale)))
    boxes["message box"] = tuple(at(300, 640, 900, 690))
    draw.rounded_rectangle(at(1040, 660, 1150, 700), radius=8 * scale, fill=(64, 110, 240))
    boxes["blue button"] = tuple(at(1040, 660, 1150, 700))
    return image, boxes


def centre(box: Box) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def inside(box: Box, x: float, y: float) -> bool:
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def jpeg_b64(image: Any) -> str:
    buf = io.BytesIO()
    image.convert("RGB").save(buf, "JPEG", quality=92)
    return base64.b64encode(buf.getvalue()).decode("ascii")


class Eye:
    """Stands in for the vision model: knows where the target is (picture pixels) and answers the question it is asked
    - the cell of the grid, or the number of the box. ``grid_says`` / ``box_says`` override an answer per look (None =
    the truth, "none" = not there, anything else is returned as it is)."""

    def __init__(self, monkeypatch: Any, truth: Box | None, *, grid_says: list[Any] | None = None,
                 box_says: list[Any] | None = None, confidence: float = 0.9, other: list[Any] | None = None) -> None:
        from app.services import vision_grid as vg

        self.truth, self.confidence, self.other = truth, confidence, other or []
        self.grid_says, self.box_says = list(grid_says or []), list(box_says or [])
        self.asked: list[dict[str, Any]] = []
        self._shown: dict[str, Any] = {}
        real_grid, real_sheet = vg.build_messages, vg.build_sheet

        def grid_question(picture: Any, grid: Any, target: str, *, close_up: bool) -> Any:
            self._shown = {"kind": "close-up" if close_up else "grid", "grid": grid, "target": target}
            return real_grid(picture, grid, target, close_up=close_up)

        def sheet_question(image: Any, boxes: list[Box], target: str) -> Any:
            self._shown = {"kind": "boxes", "boxes": list(boxes), "target": target}
            return real_sheet(image, boxes, target)

        monkeypatch.setattr(vg, "build_messages", grid_question)
        monkeypatch.setattr(vg, "build_sheet", sheet_question)

    def kinds(self) -> list[str]:
        return [a["kind"] for a in self.asked]

    async def __call__(self, messages: list[dict[str, Any]], schema: dict[str, Any] | None = None) -> Any:
        shown = {**self._shown, "messages": messages, "schema": schema}
        self.asked.append(shown)
        none = {"confidence": 0, "reason": "not visible"}
        if shown["kind"] == "boxes":
            says = self.box_says.pop(0) if self.box_says else None
            if says is not None and says != "none":
                return says
            number = 0
            if says is None and self.truth is not None:
                x, y = centre(self.truth)
                fits = [(abs(centre(b)[0] - x) + abs(centre(b)[1] - y), i) for i, b in enumerate(shown["boxes"], 1)
                        if inside(self.truth, *centre(b))]
                number = min(fits)[1] if fits else 0
            return {"box": number, "confidence": self.confidence, "reason": "it looks like it",
                    "other": list(self.other)} if number else {"box": 0, **none}
        says = self.grid_says.pop(0) if self.grid_says else None
        if says is not None and says != "none":
            return says
        if says == "none" or self.truth is None or shown["kind"] == "close-up":
            return {"cell": "", **none}
        return {"cell": shown["grid"].cell_at(*centre(self.truth)), "confidence": self.confidence, "reason": "there"}


class Desk:
    """A device whose app window is a drawn picture at ``origin`` on a screen with ``dpi`` scaling. A click inside one
    of ``live`` boxes draws a panel (the window changes); any other click changes nothing. ``commander`` interface of
    the operate loop: ``await desk(action, args, allow_gated)``."""

    def __init__(self, image: Any, boxes: dict[str, Box], *, origin: tuple[int, int] = (100, 60), dpi: float = 1.0,
                 live: tuple[str, ...] = (), outline: list[dict[str, Any]] | None = None, focus_box: str = "",
                 running: bool = True) -> None:
        self.image, self.boxes, self.origin, self.dpi = image.copy(), boxes, origin, dpi
        self.live, self.outline, self.focus_box, self.running = live, outline or [], focus_box, running
        self.calls: list[tuple[str, dict[str, Any], bool]] = []
        self.clicks: list[tuple[int, int]] = []
        self.focused: dict[str, Any] | None = None
        self.typed: list[str] = []
        self.ids = 100

    @property
    def area(self) -> dict[str, int]:
        return {"left": self.origin[0], "top": self.origin[1], "width": round(self.image.width * self.dpi),
                "height": round(self.image.height * self.dpi)}

    def screen_box(self, name: str) -> list[int]:
        b = self.boxes[name]
        return [round(self.origin[0] + b[0] * self.dpi), round(self.origin[1] + b[1] * self.dpi),
                round(self.origin[0] + b[2] * self.dpi), round(self.origin[1] + b[3] * self.dpi)]

    def hit(self, x: int, y: int) -> str:
        px, py = (x - self.origin[0] + 0.5) / self.dpi, (y - self.origin[1] + 0.5) / self.dpi
        return next((n for n, b in self.boxes.items() if inside(b, px, py)), "")

    def sent(self, action: str) -> list[dict[str, Any]]:
        return [a for name, a, _g in self.calls if name == action]

    async def __call__(self, action: str, args: dict[str, Any], allow_gated: bool = False) -> dict[str, Any]:
        self.calls.append((action, dict(args), allow_gated))
        self.ids += 1
        ok = {"id": self.ids, "status": "ok", "result": {}}
        window = {"app": "Spotify", "process": "spotify.exe", "rect": self.area}
        if action == "focus_window":
            if not self.running:
                return {"status": "error", "error": "no open window of Spotify (open: Brave)"}
            return {**ok, "result": {"window": window}}
        if action == "launch_app":
            self.running = True
            return ok
        if action == "screenshot":
            return {**ok, "result": {"image_b64": jpeg_b64(self.image), "width": self.image.width,
                                     "height": self.image.height, "area": self.area, "monitor": self.area,
                                     "window": window}}
        if action == "find_element":
            return {**ok, "result": {"found": False, "candidates": [], "outline": self.outline, "lines": [],
                                     "focused_element": self.focused}}
        if action == "click_xy":
            if not allow_gated:
                return {"status": "refused", "error": "a raw click by the AI needs the user's approval in the app"}
            self.clicks.append((args["x"], args["y"]))
            name = self.hit(args["x"], args["y"])
            if name and name == self.focus_box:
                self.focused = {"role": "edit", "name": "", "box": self.screen_box(name)}
            if name in self.live:
                ImageDraw.Draw(self.image).rectangle([400, 150, 800, 280], fill=(20, 20, 30))
            return ok
        if action in ("click_element", "click_text"):
            return {"status": "error", "error": f"“{args.get('name') or args.get('text')}” is not in Spotify"}
        if action == "set_text":
            if args.get("name"):
                return {"status": "error", "error": f"no field “{args['name']}” in Spotify - nothing was typed"}
            if self.focused is None:
                return {"status": "refused", "error": "could not tell which field of Spotify has the cursor - nothing "
                                                      "was typed"}
            self.typed.append(args["text"])
            return {**ok, "result": {"typed_chars": len(args["text"]), "verified": True}}
        return ok


class Dev:
    """A paired PC with agent 1.5 (``features=()``: 1.4, which cannot take a picture of one window)."""
    id, name, os, kind = 7, "Gaming PC", "Windows 11", "agent"
    capabilities = ("focus_window", "list_windows", "launch_app", "hotkey", "find_element", "click_element", "set_text",
                    "ocr_screen", "type_text", "click_text", "click_xy", "screenshot")

    def __init__(self, features: tuple[str, ...] = ("expect_window", "region", "find_element", "window_shot")) -> None:
        self.info = {"features": list(features)}
