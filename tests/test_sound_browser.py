"""Sound in a real browser (headless Chromium): the global mute (button, Alt+M, every page, remembered per device,
players / speech / live talk / notification sounds), replies spoken part by part, and the Characters page (the built-in
Elvin Ace, "Use in all chats", the voice test and reset).

The pages are the real ones, rendered by the app; ``page.route`` answers every request: static files from app/static,
the characters API by the app itself (through the logged-in TestClient), speech with a short tone. The browser tests
are skipped when Chromium is not installed."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

import pytest

from tests.conftest import api_headers, run_db
from tests.test_characters_builtin import only_elvin_ace
from tests.test_media_characters import create
from tests.test_media_generation import disable_llm, speech_wav
from tests.test_system_page_browser import KINDS, ORIGIN, STATIC

TONE = speech_wav(1.0)
LONG_TONE = speech_wav(30.0)
HOOKS = """
window.__beeps = 0; window.__said = [];
const tone = BaseAudioContext.prototype.createOscillator;
BaseAudioContext.prototype.createOscillator = function () { window.__beeps += 1; return tone.call(this); };
SpeechSynthesis.prototype.speak = function (utterance) { window.__said.push(utterance.text); };
"""
REPLY = """## Your day
- Water the plants
- Call Priya at five [1]

```py
print("never read aloud")
```

That is the plan for this morning. """ + " ".join(
    f"Step {n} is a calm and simple sentence that takes a little while to say out loud." for n in range(1, 13))


@pytest.fixture(autouse=True)
def _no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    disable_llm(monkeypatch)


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            chromium = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        except Exception as exc:  # no browser installed on this machine
            pytest.skip(f"Chromium is not available: {exc}")
        yield chromium
        chromium.close()


class Site:
    """The app behind ``page.route``: what the page asked to be spoken, and how speech is answered."""

    def __init__(self, browser: Any, client: Any) -> None:
        self.client = client
        self.context = browser.new_context(viewport={"width": 1280, "height": 900})
        self.context.add_init_script(HOOKS)
        self.context.route(f"{ORIGIN}/**", self.route)
        self.spoken: list[dict[str, Any]] = []
        self.speech_status = 200
        self.note = ""
        self.problems: list[str] = []

    def route(self, r: Any) -> Any:
        url = urlparse(r.request.url)
        if url.path.startswith("/static/"):
            f = STATIC / url.path[len("/static/"):]
            kind = KINDS.get(f.suffix, "application/octet-stream")
            return r.fulfill(status=200 if f.is_file() else 404, body=f.read_bytes() if f.is_file() else b"",
                             headers={"content-type": kind})
        if url.path == "/tone.wav":
            return r.fulfill(status=200, body=LONG_TONE, headers={"content-type": "audio/wav"})
        if url.path == "/api/voice/speak":
            self.spoken.append(json.loads(r.request.post_data or "{}"))
            if self.speech_status != 200:
                return r.fulfill(status=self.speech_status, body='{"detail": "no voice"}',
                                 headers={"content-type": "application/json"})
            headers = {"content-type": "audio/wav", "x-voice-engine": "kokoro", "x-voice-name": "af_heart"}
            return r.fulfill(status=200, body=TONE, headers={**headers, **({"x-voice-note": self.note}
                                                                           if self.note else {})})
        if url.path.startswith(("/api/characters", "/api/voice/kokoro-voices")) or url.path == "/characters":
            return self._from_app(r, url)
        if url.path == "/api/settings/prefs":
            body: dict[str, Any] = {"prefs": {"notifications": {"sound": True, "speak": True}}}
        elif url.path == "/api/voice/status":
            body = {"stt": {"available": False, "reason": "test"}, "voice": {"available": False},
                    "kokoro": {"configured": True}}
        else:
            body = {"items": [], "next_offset": None, "unread": 0, "ok": True}
        return r.fulfill(status=200, body=json.dumps(body), headers={"content-type": "application/json"})

    def _from_app(self, r: Any, url: Any) -> Any:
        headers = {**api_headers(self.client), "content-type": r.request.headers.get("content-type", "")}
        if url.path == "/characters":
            headers["Accept"] = "text/html"
        answer = self.client.request(r.request.method, f"{url.path}?{url.query}", content=r.request.post_data_buffer,
                                     headers=headers)
        return r.fulfill(status=answer.status_code, body=answer.content,
                         headers={"content-type": answer.headers.get("content-type", "text/html")})

    def open(self) -> Any:
        page = self.context.new_page()
        page.on("pageerror", lambda e: self.problems.append(str(e)))
        page.goto(f"{ORIGIN}/characters")
        page.wait_for_selector("#characters-grid [data-builtin=true]", timeout=15_000)
        return page


@pytest.fixture
def site(browser, auth_client):
    s = Site(browser, auth_client)
    yield s
    s.context.close()
    run_db(auth_client, only_elvin_ace)  # on the app's loop: Playwright's own loop runs in this thread
    assert s.problems == []


def mute_state(page: Any) -> tuple[str | None, bool]:
    button = page.locator("#mute-button")
    return button.get_attribute("aria-pressed"), button.locator("[data-sound=off]").is_visible()


def sync_characters(page: Any) -> None:
    """What Socket.IO delivers after a change (the server sends it; there is no socket in this harness)."""
    page.evaluate("""() => import("/static/js/core/realtime.js").then(({ emitLocal }) =>
      emitLocal("sync", { entity: "character", action: "update", id: 0, data: {} }))""")


def mute_title(page: Any) -> str:
    """The button's description (while it is hovered, core/tooltips.js keeps it in data-tip-title)."""
    return page.locator("#mute-button").evaluate("(b) => b.title || b.dataset.tipTitle || ''")


# ------------------------------------------------------------------------------------------------ the mute
@pytest.mark.parametrize("path", ["/chat", "/live", "/live/immersive", "/media", "/characters", "/system", "/files"])
def test_the_mute_button_is_on_every_page(auth_client, path):
    html = auth_client.get(path, headers={"accept": "text/html"}).text
    start = html.index('id="mute-button"')
    tag = html[html.rindex("<button", 0, start):html.index(">", start)]
    assert 'data-action="toggle-mute"' in tag and "Alt+M" in tag and "music and video" in tag, path


def test_mute_stops_players_keeps_new_ones_silent_and_is_remembered(site):
    page = site.open()
    page.evaluate("""async () => {
      document.body.insertAdjacentHTML("beforeend", '<audio id="song" src="/tone.wav" loop></audio>'
        + '<video id="cam" muted></video><textarea id="box"></textarea>');
      await document.getElementById("song").play();
    }""")
    song = "document.getElementById('song')"
    assert mute_state(page) == ("false", False) and "click to mute everything" in mute_title(page)
    page.click("#mute-button")
    assert mute_state(page) == ("true", True) and "Sound is off" in mute_title(page)
    assert page.evaluate(f"[{song}.paused, {song}.muted]") == [True, True]  # stopped at once
    page.evaluate(f"{song}.play()")  # pressing play while muted: silent, and the page says why
    page.wait_for_selector("#toasts >> text=Sound is off on this device")
    page.evaluate(f"{song}.muted = false")  # ... also when it is turned up with the player's own button
    page.wait_for_function(f"{song}.muted === true")

    youtube = "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"
    address = page.evaluate("(url) => import('/static/js/core/mute.js').then((m) => m.playerUrl(url))", youtube)
    assert address.startswith(youtube) and "enablejsapi=1" in address and "mute=1" in address  # obeys the switch

    page.reload()  # remembered, on every page of this device
    page.wait_for_selector("#characters-grid [data-builtin=true]")
    assert mute_state(page) == ("true", True)
    other = site.open()
    assert mute_state(other) == ("true", True)
    other.evaluate("document.body.insertAdjacentHTML('beforeend', '<video id=\"cam\" muted></video>"
                   "<audio id=\"song\" src=\"/tone.wav\"></audio><textarea id=\"box\"></textarea>')")
    other.evaluate("document.getElementById('song').play()")
    other.wait_for_function("document.getElementById('song').muted")
    other.focus("#box")
    other.keyboard.press("Alt+m")  # the keyboard works while typing, and writes nothing
    assert mute_state(other) == ("false", False) and other.input_value("#box") == ""
    assert other.evaluate("[document.getElementById('song').muted, document.getElementById('cam').muted]") == [
        False, True]  # its sound is back; a player the page keeps muted itself stays muted
    page.wait_for_function("document.getElementById('mute-button').getAttribute('aria-pressed') === 'false'")


def test_replies_are_spoken_part_by_part_and_mute_ends_them(site):
    page = site.open()
    speak = """(text) => import("/static/js/voice.js").then(async (voice) => {
      window.__ended = 0;
      const handle = await voice.speak(text, { onEnd: () => { window.__ended += 1; } });
      return handle && { engine: handle.engine };
    })"""
    assert page.evaluate(speak, REPLY) == {"engine": "kokoro"}
    assert len(site.spoken) <= 2  # it speaks while only the first part (and the next one) was made
    first = site.spoken[0]["text"]
    assert first.startswith("Your day. Water the plants. Call Priya at five.") and len(first) < 130
    page.wait_for_function("performance.now() && true")
    while len(site.spoken) < 3:
        page.wait_for_timeout(200)
    page.click("#mute-button")
    page.wait_for_function("window.__ended === 1", timeout=3000)
    made = len(site.spoken)
    page.wait_for_timeout(1500)
    assert len(site.spoken) == made  # nothing more is made or played
    everything = " ".join(b["text"] for b in site.spoken)
    assert "never read aloud" not in everything and "[1]" not in everything and "code block" in everything

    assert page.evaluate(speak, "Are you there?") is None  # Speak says so instead of playing
    page.wait_for_selector("#toasts >> text=Sound is off on this device")
    assert len(site.spoken) == made
    page.click("#mute-button")
    site.note = "Echo's cloned voice failed, so Elvin Ace's voice speaks instead."
    page.evaluate(speak, "Are you there?")
    page.wait_for_selector("#toasts >> text=Elvin Ace's voice speaks instead")
    site.speech_status = 503
    assert page.evaluate(speak, "First line. Second line.") == {"engine": "browser"}
    assert page.evaluate("window.__said") == ["First line. Second line."]


def test_live_talk_and_notification_sounds_obey_the_mute(site):
    page = site.open()
    page.evaluate("""async () => {
      const { LiveEngine } = await import("/static/js/live/engine.js");
      window.engine = new LiveEngine({ mode: "ptt" });
      await window.engine.start();
      window.engine.beginReply();
      window.engine.say("The build is ready, and every test passed.");
    }""")
    page.wait_for_function("window.engine.speaking && window.engine.speech.current", timeout=10_000)
    page.keyboard.press("Alt+m")
    assert page.evaluate("window.engine.speaking") is False  # silent at once
    made = len(site.spoken)
    page.evaluate("window.engine.say('And there is more.')")
    assert page.evaluate("window.engine.speaking") is False and len(site.spoken) == made
    page.evaluate("window.engine.stop()")

    ring = """() => import("/static/js/core/realtime.js").then(({ emitLocal }) =>
      emitLocal("notify", { level: "urgent", title: "Reminder", body: "Tea is ready" }))"""
    page.evaluate(ring)
    assert page.evaluate("[window.__beeps, window.__said.length]") == [0, 0]
    page.keyboard.press("Alt+m")
    page.evaluate(ring)
    assert page.evaluate("[window.__beeps, window.__said[0]]") == [1, "Reminder. Tea is ready"]


# ------------------------------------------------------------------------------------------------ the Characters page
def test_characters_page_default_marker_builtin_and_voice_test(site, auth_client):
    name = "Nova Sound"
    create(auth_client, name=name, kokoro_voice="bf_emma")
    page = site.open()
    elvin = page.locator("#characters-grid [data-builtin=true]")
    nova = page.locator("#characters-grid article", has_text=name)
    assert "Built-in" in elvin.inner_text() and "Speaks in all chats" in elvin.inner_text()
    assert elvin.locator("button", has_text="Delete").count() == 0 and nova.locator("button", has_text="Delete").count()
    assert elvin.locator("img").evaluate("(img) => img.complete && img.naturalWidth > 0")

    nova.locator("button", has_text="Use in all chats").click()
    page.wait_for_selector("#toasts >> text=now speaks in every chat")
    sync_characters(page)
    page.wait_for_selector(f"#characters-grid article[data-default=true]:has-text('{name}')")
    assert page.locator("#characters-grid article[data-default=true]").count() == 1
    assert elvin.locator("button", has_text="Use in all chats").count() == 1  # can be chosen again

    elvin.locator("button", has_text="Voice").last.click()
    page.wait_for_selector("#builtin-note:visible")
    assert page.locator("#character-form [name=persona]").is_disabled() and page.locator("#avatar-label").is_hidden()
    page.select_option("#kokoro-voice", "af_nicole")
    page.click("#voice-test")
    page.wait_for_function("() => !document.getElementById('voice-test').disabled")
    assert site.spoken[-1]["voice"] == "af_nicole" and "character_id" not in site.spoken[-1]
    page.click("#save-btn")
    page.wait_for_selector("#editor", state="hidden")
    sync_characters(page)
    page.wait_for_selector("#characters-grid [data-builtin=true] >> text=Kokoro · af_nicole")
    page.locator("#characters-grid [data-builtin=true] button", has_text="Voice").last.click()
    page.click("#voice-reset")
    page.wait_for_selector("#editor", state="hidden")
    sync_characters(page)
    page.wait_for_selector("#characters-grid [data-builtin=true] >> text=Kokoro · af_heart")
