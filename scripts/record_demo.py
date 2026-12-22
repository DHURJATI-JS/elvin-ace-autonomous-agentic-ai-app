r"""Record the demo videos of real chats for README.md and the docs.

    .venv\Scripts\python.exe scripts\demo_instance.py up --ai --no-seed
    .venv\Scripts\python.exe scripts\record_demo.py         # every scene, or name some: record_demo.py email sums
    .venv\Scripts\python.exe scripts\demo_instance.py down

The videos show the throwaway demo instance (its own database, user and data), never the owner's app. Each scene signs
in off camera, types the messages like a person and waits for the real answers; the waiting itself is cut to a second.
For each scene it writes ``docs/media/<name>.webm`` (the player on the Docs page) and ``docs/media/<name>.webp`` (the
moving picture GitHub shows), and a contact sheet in ``data/demo-instance/frames`` - **look at every sheet before you
publish a video**: no name, address, path or notification of yours may be in it."""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "scripts"))

from demo_instance import DEMO_DIR, demo_login  # noqa: E402

MEDIA = BASE_DIR / "docs" / "media"
SIZE = {"width": 1280, "height": 720}
WAIT_S = 420.0  # for one answer
STILL_S = 1.1  # a picture that does not change is shown this long
FPS_WEBP = 8


class Scene:
    """One chat in front of the camera."""

    def __init__(self, page: Any, base: str) -> None:
        self.page, self.base = page, base

    def pause(self, seconds: float) -> None:
        self.page.wait_for_timeout(int(seconds * 1000))

    def say(self, text: str, *, look: float = 2.2) -> None:
        """Type a message, send it, wait for the whole answer and look at it."""
        box = self.page.locator("#composer-input")
        box.click()
        box.press_sequentially(text, delay=28)
        self.pause(0.5)
        before = self._answers()
        self.page.keyboard.press("Enter")
        self._wait(before, text)
        self.pause(look)

    def decline(self, *, look: float = 2.0) -> None:
        """Decline the open request: nothing is done, and the next scene does not open with its dialog."""
        self.page.locator("#dialog-root .dialog").get_by_role("button", name="Decline").click()
        self.pause(look)

    def approve(self, *, look: float = 2.5) -> None:
        """Approve the open request and wait for the chat to say what happened."""
        before = self._answers()
        self.page.locator("#dialog-root .dialog").get_by_role("button", name="Approve").click()
        self._wait(before, "the approved action")
        self.pause(look)

    def _wait(self, before: int, what: str) -> None:
        deadline = time.monotonic() + WAIT_S
        while time.monotonic() < deadline:
            self.pause(0.4)
            if self._answers() > before:
                return
        raise SystemExit(f"no answer within {WAIT_S:.0f} s: {what}")

    def _answers(self) -> int:
        """Finished replies of the open chat (asked from the API with the page's own sign-in)."""
        chat = self.page.locator("#chat-main").get_attribute("data-chat-id")
        if not chat:
            return 0
        got = self.page.request.get(f"{self.base}/api/chats/{chat}/messages?limit=50")
        items = got.json().get("items", []) if got.ok else []
        return sum(1 for m in items if m["role"] == "assistant" and m["status"] in ("done", "error", "stopped"))

    def click(self, what: str, *, after: float = 1.5) -> None:
        self.page.locator(what).last.click()
        self.pause(after)


def changing_a_reminder(s: Scene) -> None:
    s.say("remind me to water the ferns tomorrow at 9")
    s.say("make it 10:30 instead")
    s.say("what reminders do I have?", look=3)


def an_email_that_asks_first(s: Scene) -> None:
    s.say("Write a short, polite e-mail declining Friday's meeting", look=3.5)
    s.say("make it more formal and suggest Tuesday instead", look=3.5)
    s.say("send it to sam@example.com", look=3.5)
    s.decline()  # the dialog showed the whole e-mail; nothing is sent without "Approve"


def exact_sums(s: Scene) -> None:
    for text in ("what is 17 × 23?", "240 + 19%", "how many km are 26.2 miles?", "count the r's in 'strawberry'"):
        s.say(text, look=1.2)


def an_answer_with_sources(s: Scene) -> None:
    s.say("What is the latest stable version of Python? Look it up and name your source.", look=4)


def a_table_that_grows(s: Scene) -> None:
    s.say("make a table of my monthly bills: rent 900, power 75, internet 30", look=3)
    s.say("add water 45 and tell me the total", look=3)
    s.say("show it as a pie chart", look=4)


def a_video_in_the_chat(s: Scene) -> None:
    s.say("show me this video https://www.youtube.com/watch?v=aqz-KE-bpKQ", look=2.5)  # Big Buck Bunny, CC BY 3.0
    s.say("preview https://www.python.org/ in the chat", look=3)


def deleting_asks_first(s: Scene) -> None:
    s.say("create a text file called fern-care.txt with the text: water them on Sundays", look=1.8)
    s.say("delete it", look=3)
    s.approve(look=3)
    s.say("bring it back", look=3)


def a_document(s: Scene) -> None:
    s.say("Create a one-page document about caring for ferns, with a short checklist", look=3.5)


#: file name -> (title, what it shows, the scene)
SCENES: dict[str, tuple[str, str, Callable[[Scene], None]]] = {
    "reminders": ("A reminder that can be changed", "Short messages are read together with the chat: \"make it 10:30 "
                  "instead\" moves the reminder, no second one is added.", changing_a_reminder),
    "email": ("An e-mail that asks first", "The text comes first and is changed in place. Sending always opens the "
              "approval dialog with the whole e-mail; declined, nothing is sent.", an_email_that_asks_first),
    "sums": ("Sums without a model", "Calculations, conversions and counting are worked out exactly and at once.",
             exact_sums),
    "sources": ("An answer with sources", "Current facts are looked up in the app's own browser and answered with "
                "numbered sources.", an_answer_with_sources),
    "table": ("A table that grows", "A table is saved, gets a new row, a total and a chart, all in plain words.",
              a_table_that_grows),
    "links": ("Videos and pages right in the chat", "A link you give becomes a player or a card. Nothing is loaded "
              "from a video site before you press play.", a_video_in_the_chat),
    "deleting": ("Deleting asks first", "The dialog lists exactly what would go, with a tick each. \"Bring it back\" "
                 "gets a deleted file out of the recycle bin again.", deleting_asks_first),
    "document": ("A document from one sentence", "The steps show what is being done; the document opens in the app.",
                 a_document),
}


def film(name: str, base: str, login: dict[str, Any], browser: Any) -> Path:
    folder = DEMO_DIR / "video"
    folder.mkdir(parents=True, exist_ok=True)
    context = browser.new_context(viewport=SIZE, record_video_dir=str(folder), record_video_size=SIZE,
                                  storage_state=login, color_scheme="dark", locale="en-GB")
    page = context.new_page()
    page.goto(f"{base}/chat", wait_until="networkidle")
    page.wait_for_timeout(900)
    SCENES[name][2](Scene(page, base))
    page.wait_for_timeout(900)
    video = page.video
    context.close()
    raw = folder / f"{name}.raw.webm"
    shutil.move(video.path(), raw)
    return raw


def cut(raw: Path, name: str) -> tuple[Path, Path, float]:
    """Shorten the waiting, write the two files and the contact sheet; returns the length in seconds, too."""
    import av
    import numpy as np
    from PIL import Image

    kept: list[Any] = []
    last, still, seen = None, 0.0, False
    with av.open(str(raw)) as src:
        stream = src.streams.video[0]
        fps = float(stream.average_rate or 25)
        for frame in src.decode(stream):
            picture = frame.to_ndarray(format="rgb24")
            small = picture[::8, ::8].astype(np.int16)
            seen = seen or float(small.std()) > 14  # the empty window before the page is there is left out
            if not seen:
                continue
            # a blinking cursor or a spinner is no change; a new line of text is
            moved = last is None or float((np.abs(small - last).max(axis=2) > 24).mean()) > 0.0012
            still = 0.0 if moved else still + 1 / fps
            last = small if moved else last
            if still <= STILL_S:
                kept.append(picture)
    MEDIA.mkdir(parents=True, exist_ok=True)
    webm, webp = MEDIA / f"{name}.webm", MEDIA / f"{name}.webp"
    with av.open(str(webm), "w") as out:
        video = out.add_stream("libvpx-vp9", rate=round(fps))
        video.width, video.height = SIZE["width"], SIZE["height"]
        video.codec_context.pix_fmt = "yuv420p"
        video.codec_context.options = {"crf": "36", "b": "0", "deadline": "good", "cpu-used": "4", "row-mt": "1"}
        for picture in kept:
            for packet in video.encode(av.VideoFrame.from_ndarray(picture, format="rgb24")):
                out.mux(packet)
        for packet in video.encode():
            out.mux(packet)
    every = max(1, round(fps / FPS_WEBP))
    small_frames = [Image.fromarray(p).resize((960, 540), Image.Resampling.LANCZOS) for p in kept[::every]]
    small_frames[0].save(webp, save_all=True, append_images=small_frames[1:], duration=round(1000 * every / fps),
                         loop=0, quality=62, method=4)
    sheets = DEMO_DIR / "frames"
    sheets.mkdir(parents=True, exist_ok=True)
    picks = kept[:: max(1, len(kept) // 11)][:12]
    sheet = Image.new("RGB", (3 * 640, 4 * 360))
    for i, picture in enumerate(picks):
        sheet.paste(Image.fromarray(picture).resize((640, 360)), ((i % 3) * 640, (i // 3) * 360))
    sheet.save(sheets / f"{name}.png")
    return webm, webp, len(kept) / fps


#: Under the README heading, for the tools (the Docs page and its index leave HTML comment lines out)
MARKER = "<!-- demo videos: written by scripts/record_demo.py --docs -->"


def write_docs() -> list[str]:
    """README.md gets the moving pictures (GitHub plays no .webm in a README), docs/DEMO_VIDEOS.md the players of the
    Docs page. Only for scenes that were recorded; running it again replaces what it wrote."""
    made = [(n, *SCENES[n][:2]) for n in SCENES if (MEDIA / f"{n}.webm").is_file() and (MEDIA / f"{n}.webp").is_file()]
    about = "Real chats of a throwaway demo instance with invented data; only the waiting is cut."
    readme = BASE_DIR / "README.md"
    head, rest = readme.read_text(encoding="utf-8").split("## Demo videos\n", 1)
    after = rest.split("\n## ", 1)[1]
    shown = "\n\n".join(f"**{title}.** {what}\n\n![{title}](docs/media/{n}.webp)" for n, title, what in made)
    intro = (f"{about} With a player: `docs/DEMO_VIDEOS.md`, or\n**Docs** (`/help`) in the app. "
             "`scripts/record_demo.py` records them.")
    readme.write_text(f"{head}## Demo videos\n\n{MARKER}\n\n{intro}\n\n{shown}\n\n## {after}", encoding="utf-8",
                      newline="\n")
    players = "\n\n".join(f"## {title}\n\n{what}\n\n![{title}](media/{n}.webm)" for n, title, what in made)
    (BASE_DIR / "docs" / "DEMO_VIDEOS.md").write_text(
        f"# Demo videos\n\n{about} They are recorded by `scripts/record_demo.py`.\n\n{players}\n",
        encoding="utf-8", newline="\n")
    return [n for n, *_ in made]


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("scene", nargs="*", choices=[*SCENES, []], help="which ones (default: all)")
    ap.add_argument("--docs", action="store_true", help="only write the list into README.md and docs/DEMO_VIDEOS.md")
    args = ap.parse_args()
    if args.docs:
        print("in the docs:", ", ".join(write_docs()) or "nothing is recorded yet")
        return 0
    names = args.scene or list(SCENES)
    base, user, password = demo_login()
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport=SIZE)
        page = context.new_page()
        page.goto(f"{base}/auth/login")
        page.fill("input[name=username]", user)
        page.fill("input[name=password]", password)
        page.locator("input[name=password]").press("Enter")
        page.wait_for_url(lambda url: "/auth/login" not in url)
        accept = page.get_by_role("button", name="I understand and accept")
        if accept.count():
            accept.first.click()
            page.wait_for_load_state("networkidle")
        login = context.storage_state()
        context.close()
        for name in names:
            started = time.monotonic()
            webm, webp, seconds = cut(film(name, base, login, browser), name)
            print(f"{name}: {seconds:.0f} s (recorded in {time.monotonic() - started:.0f} s), "
                  f"{webm.stat().st_size // 1024} KB webm, {webp.stat().st_size // 1024} KB webp", flush=True)
        browser.close()
    print(f"now look at the contact sheets in {DEMO_DIR / 'frames'}, then run it again with --docs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
