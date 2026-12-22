"""Chromium runtime of the built-in browser (Playwright), shared by the user (live view) and the AI (tools).

Design
* Playwright runs in ONE dedicated thread with its own event loop (a ProactorEventLoop on Windows, which can
  start subprocesses whatever loop policy the web server uses). Every Playwright object lives there; callers on
  the web loop use :meth:`BrowserRuntime.call`, which marshals a coroutine onto the browser loop. Database work
  and Socket.IO emits always happen on the web ("main") loop.
* Chromium is forced through the in-process SSRF proxy (``--proxy-server`` + ``--proxy-bypass-list=<-loopback>``),
  WebRTC may not use non-proxied UDP, QUIC is off, service workers are blocked (so every request is visible to the
  ``route`` checks: schemes, private literals, ad/tracker hosts).
* The browser is Playwright's bundled Chromium in the new headless mode (or the installed Edge / Chrome, see
  :mod:`app.services.browser.channels`). It presents itself as what it is: nothing changes its user agent,
  ``navigator.webdriver``, automation switches or fingerprint.
* Profile: ONE persistent profile (``DATA_DIR/browser/profile/<channel>``: never inside a static folder, the
  uploads or the workspace the file manager serves) shared by every normal tab, like a real browser - cookies and
  sign-ins survive restarts (WhatsApp / Telegram Web, GitHub). Private tabs share one throw-away context (nothing
  kept, no history) that is closed with its last tab.
* At most ``LIMITS["browser_tabs"]`` tabs. Popups become tabs of their opener's context (or replace the opener page
  when the tab limit is reached).
* Live view: CDP ``Page.startScreencast`` JPEG frames, sent as soon as they arrive (at most ``STREAM_FPS`` a second) as
  binary ``browser.frame`` events straight to each viewer's socket. Every viewer has its own flow control and always
  gets the newest frame; the picture gets lighter for slow viewers and sharp once the page stands still
  (:mod:`app.services.browser.stream`). Nothing is captured while nobody looks.
* Viewer input (mouse/wheel/keys/text) is queued per tab in arrival order and replayed with
  CSS-pixel coordinates; runs of pointer moves and wheel steps are coalesced so a slow page never lags behind. The
  page's text selection is mirrored to the viewer (``browser.selection``) so Ctrl+C copies to the user's clipboard.
* Anti-bot pages (DuckDuckGo's 418 page, Cloudflare challenges, captchas, 429...) are detected on every main-frame
  load (:mod:`app.services.browser.blockpage`) and reported in the tab (``bot_block``).
* Page rules: hidden elements and focus mode (:mod:`app.services.browser.page_rules`) are one script that runs in
  every new document of every tab before the page's own code, in an isolated world the page cannot see
  (:meth:`BrowserRuntime.set_page_script`).
* Copy and paste: the viewer's own clipboard is used by the viewer's browser only. The page side is here: what can
  be copied at a point (:data:`CLIP_JS`, :meth:`BrowserRuntime.image_at_inner`) and typing pasted text into the field
  the user focused (input kind ``paste``, answered with ``browser.paste``). Pasted text is never logged or kept.
* Whose tab: a tab the AI opened becomes the user's as soon as they act in it (an address, a link, back / forward, a
  form, taking over): :meth:`BrowserRuntime.user_acts`. The AI does not use or close it any more, and later pages are
  the user's own visits. Redirects by the site itself change nothing.
* AI driving: AI actions mark the tab "AI is driving" (banner + indicator); the user can take over at any time,
  which makes every further AI action on that tab stop with :class:`UserTookOver` until the user releases it.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import contextlib
import logging
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.config import env, get_settings
from app.core.limits import LIMITS
from app.services.browser import blockpage, channels, netguard
from app.services.browser.proxy import SafeProxy
from app.services.browser.stream import LEVELS, STILL_S, Pacer

logger = logging.getLogger(__name__)

VIEWPORT = {"width": 1280, "height": 800}
STREAM_FPS = max(1, min(60, env("BROWSER_STREAM_FPS", 30, int)))
STREAM_QUALITY = max(20, min(90, env("BROWSER_STREAM_QUALITY", 60, int)))  # while something moves
SHARP_QUALITY = max(STREAM_QUALITY, 88)  # once it stands still
AI_DRIVE_S = 30.0
IDLE_CLOSE_S = 15 * 60
MAX_TYPE_CHARS = 5000
MAX_SELECTION = 100_000
KEY_RE = re.compile(r"^(?:(?:Control|Shift|Alt|Meta|ControlOrMeta)\+){0,3}"
                    r"(?:[A-Za-z0-9]|F(?:[1-9]|1[0-2])|Enter|Tab|Backspace|Delete|Escape|Space|ArrowUp|ArrowDown|"
                    r"ArrowLeft|ArrowRight|Home|End|PageUp|PageDown|Insert|ContextMenu|[-=\[\];',./`\\])$")
#: Playwright's own --disable-features list (playwright 1.66) merged with ours: Chromium keeps only the LAST
#: --disable-features switch, so passing ours separately would silently drop Playwright's.
DISABLED_FEATURES = [
    "AvoidUnnecessaryBeforeUnloadCheckSync", "DestroyProfileOnBrowserClose", "HttpsUpgrades",
    "HttpsFirstBalancedModeAutoEnable", "LensOverlay", "MediaRouter", "PaintHolding",
    "SuppressFullscreenFromUnfocusedView", "ThirdPartyStoragePartitioning", "AvoidCorsURLLoaderRestartOnRedirect",
    "TcpPortRandomizationWin", "OptimizationHints", "NetworkTimeServiceQuerying", "AimEnabled", "PreconnectToSearch",
    "msForceBrowserSignIn", "msEdgeUpdateLaunchServicesPreferredVersion",
    "InterestFeedContentSuggestions", "Translate",
]
LAUNCH_ARGS = [
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-quic",
    "--dns-prefetch-disable",
    "--disable-background-networking",
    "--disable-sync",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-features=" + ",".join(DISABLED_FEATURES),
]
#: Is there a link under the pointer? A middle click opens it in a new tab; anywhere else Chromium would start
#: autoscroll (the page then runs after every pointer move: unusable in a streamed view), so it is not sent.
LINK_AT_JS = ("([x, y]) => { const e = document.elementFromPoint(x, y);"
              " return !!(e && e.closest('a[href], area[href]')); }")
_DEEP_JS = """let e = document.elementFromPoint(x, y);
  while (e && e.shadowRoot) { const i = e.shadowRoot.elementFromPoint(x, y); if (!i || i === e) break; e = i; }"""
#: What a user's click lands on: "link" (it goes somewhere), "control" (it may: a button, a menu, a form) or "".
ACT_AT_JS = "([x, y]) => {" + _DEEP_JS + """
  if (!e) return '';
  if (e.closest('a[href], area[href]')) return 'link';
  if (e.closest('button, input, select, label, summary, [onclick], [role=button], [role=link], [role=menuitem],'
                + ' [role=tab], [role=option]')) return 'control';
  return getComputedStyle(e).cursor === 'pointer' ? 'control' : '';
}"""
#: Is the cursor in a field that takes text? (a frame counts: what is inside it cannot be seen from here)
_FIELD_JS = """const field = () => {
    let a = document.activeElement;
    while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
    if (!a || a === document.body) return null;
    const text = a.tagName === 'TEXTAREA' || a.isContentEditable || a.tagName === 'IFRAME' || (a.tagName === 'INPUT'
      && !/^(?:button|checkbox|radio|range|color|file|submit|reset|image|hidden)$/i.test(a.getAttribute('type') || ''));
    return text && !a.readOnly && !a.disabled ? a : null;
  };"""
FIELD_FOCUSED_JS = "() => {" + _FIELD_JS + " return !!field(); }"
#: What can be copied at a point. ``word``: a long press - select the word there, or put the cursor into the field.
CLIP_JS = "([x, y, word]) => {" + _DEEP_JS + _FIELD_JS + """
  const at = e && e.closest('input, textarea, [contenteditable=""], [contenteditable=true]');
  if (word && at) at.focus();
  else if (word && e && document.caretRangeFromPoint) {
    const r = document.caretRangeFromPoint(x, y), s = window.getSelection();
    const inside = r && s.rangeCount && !s.isCollapsed
      && s.getRangeAt(0).isPointInRange(r.startContainer, r.startOffset);
    if (r && r.startContainer.nodeType === 3 && !inside) {
      s.removeAllRanges(); s.addRange(r);
      s.modify('move', 'backward', 'word'); s.modify('extend', 'forward', 'word');
    }
  }
  const a = e && e.closest('a[href], area[href]');
  const img = e && (e.tagName === 'IMG' ? e : null);
  const href = a ? (a.href && a.href.baseVal !== undefined ? a.href.baseVal : a.href) : '';
  return { link: String(href || '').slice(0, 2000),
           image: img ? String(img.currentSrc || img.src || '').slice(0, 2000) : '',
           has_image: !!img, editable: !!field() };
}"""
IMAGE_AT_JS = "([x, y]) => {" + _DEEP_JS + """
  if (!e || e.tagName !== 'IMG') return null;
  const r = e.getBoundingClientRect();
  return { src: String(e.currentSrc || e.src || ''), box: [r.left, r.top, r.width, r.height] };
}"""
#: A page that follows the user's click or Enter within this time is where the user went.
USER_ACT_S = 5.0
IMAGE_MAX_BYTES = 25_000_000
#: The address of the link under the pointer ("" without one): the live view's status bar shows it.
LINK_HREF_JS = """([x, y]) => {
  let e = document.elementFromPoint(x, y);
  while (e && e.shadowRoot) {
    const inner = e.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === e) break;
    e = inner;
  }
  while (e) {
    const a = e.closest ? e.closest('a[href], area[href]') : null;
    if (a) return String(a.href && a.href.baseVal !== undefined ? a.href.baseVal : a.href).slice(0, 800);
    e = e.getRootNode ? e.getRootNode().host : null;
  }
  return '';
}"""
#: The isolated world the page rules run in: the page's own scripts cannot see or change anything there.
RULES_WORLD = "elvin-page-rules"
#: The text the user selected in the page (never the content of password or other non-text inputs).
SELECTION_JS = """() => {
  const a = document.activeElement;
  if (a && (a.tagName === 'TEXTAREA' || (a.tagName === 'INPUT'
            && /^(?:text|search|url|tel|email|number)$/i.test(a.getAttribute('type') || 'text')))) {
    try { return String(a.value || '').substring(a.selectionStart || 0, a.selectionEnd || 0).slice(0, MAX); }
    catch (e) { return ''; }
  }
  if (a && a.tagName === 'INPUT') return '';
  return String(window.getSelection ? window.getSelection() : '').slice(0, MAX);
}""".replace("MAX", str(MAX_SELECTION))


class BrowserUnavailable(RuntimeError):
    """Chromium/Playwright cannot be used (not installed, disabled, crashed on launch)."""


class TabNotFound(LookupError):
    pass


class TabLimitReached(RuntimeError):
    pass


class UserTookOver(RuntimeError):
    """The user took over this tab: the AI must stop acting on it."""


def browser_dir() -> Path:
    path = get_settings().DATA_DIR / "browser"
    path.mkdir(parents=True, exist_ok=True)
    return path


def profile_root() -> Path:
    """Where the persistent profiles live: ``DATA_DIR/browser/profile`` (one folder per browser channel)."""
    return (get_settings().DATA_DIR / "browser" / "profile").resolve()


def _served_dirs() -> list[tuple[str, Path]]:
    """Folders whose files the app serves or lets the user browse: the profile must never be inside one."""
    from app.core.config import BASE_DIR
    from app.core.static import parse_static_spec
    from app.services import workspace

    settings = get_settings()
    dirs: list[tuple[str, Path]] = [("the workspace (file manager)", workspace.root()),
                                    ("the static folder", Path(settings.STATIC_DIR)),
                                    ("the upload folder", Path(settings.UPLOAD_DIR))]
    for spec in settings.EXTRA_STATIC_DIRS or []:
        with contextlib.suppress(ValueError):
            name, _url, path = parse_static_spec(str(spec))
            folder = Path(os.path.expandvars(os.path.expanduser(path))) if path else BASE_DIR / name
            dirs.append((f"the static folder {name!r}", folder if folder.is_absolute() else BASE_DIR / folder))
    return [(label, folder.resolve()) for label, folder in dirs]


def profile_exposure(path: Path) -> str | None:
    """Why ``path`` may not hold the browser profile (it would be served or browsable), or None when it is safe."""
    path = Path(path).resolve()
    for label, folder in _served_dirs():
        if path == folder or folder in path.parents:
            return f"it is inside {label} ({folder})"
    return None


def profile_dir(channel: str) -> Path | None:
    """The persistent profile folder of ``channel``, or None when it would be exposed (a temporary profile is used)."""
    path = profile_root() / re.sub(r"[^a-z0-9_-]", "", channel.lower())
    reason = profile_exposure(path)
    if reason:
        logger.error("browser profile %s refused: %s - cookies will not be kept", path, reason)
        return None
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class Tab:
    id: str
    owner: str
    context: Any
    page: Any
    created: float = field(default_factory=time.time)
    title: str = ""
    url: str = "about:blank"
    loading: bool = False
    background: bool = False
    private: bool = False
    shared_context: bool = False
    ai_until: float = 0.0
    ai_label: str = ""
    ai_nav_until: float = 0.0
    user_override: bool = False
    handed_over: bool = False  # the AI opened it, the user took it: the AI keeps its hands off
    user_act_at: float = -1e9  # when the user last pressed something that may lead to another page
    blocked: int = 0
    blocked_ads: int = 0
    nav_error: str = ""
    viewport: dict[str, int] = field(default_factory=lambda: dict(VIEWPORT))
    doc_response: Any = None
    doc_status: int | None = None
    doc_chain: list[str] = field(default_factory=list)
    nav_trail: list[str] = field(default_factory=list)
    bot_block: dict[str, Any] | None = None
    marker: str | None = None
    recheck: asyncio.Task | None = None
    requested_url: str = ""  # what the user / the AI asked to open last (the page a block page stands in for)
    can_back: bool = False
    can_forward: bool = False
    file_chooser: Any = None
    file_chooser_at: float = 0.0
    viewers: set[str] = field(default_factory=set)
    cdp: Any = None
    ctl: Any = None
    streaming: bool = False
    sender: asyncio.Task | None = None
    pacer: Pacer = field(default_factory=lambda: Pacer(STREAM_FPS))
    frame: bytes | None = None  # the newest picture (JPEG)
    frame_sharp: bool = False
    frame_seq: int = 0
    scroll_y: float = 0.0
    cast_data: bytes = b""  # the last frame of the screencast
    changed_at: float = 0.0
    last_ack_cdp: float = 0.0
    wake: asyncio.Event | None = None  # a new frame, or a viewer is ready for one
    input_q: asyncio.Queue | None = None
    input_task: asyncio.Task | None = None
    selection: str = ""
    selection_task: asyncio.Task | None = None
    hover: str = ""  # the link under the user's pointer
    hover_task: asyncio.Task | None = None
    rules_id: str | None = None  # the page-rules script registered for this tab's new documents
    middle_dropped: bool = False
    last_used: float = field(default_factory=time.time)
    last_history: str = ""
    scan: dict[str, Any] | None = None

    @property
    def room(self) -> str:
        return f"browser:tab:{self.id}"

    def ai_driving(self) -> bool:
        return self.ai_until > time.time() and not self.user_override

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "owner": self.owner, "title": self.title[:200], "url": self.url[:800],
                "loading": self.loading, "background": self.background, "private": self.private,
                "ai_driving": self.ai_driving(), "ai_label": self.ai_label[:160] if self.ai_driving() else "",
                "user_override": self.user_override, "blocked": self.blocked, "blocked_ads": self.blocked_ads,
                "error": self.nav_error[:300], "file_chooser": self.file_chooser is not None,
                "viewport": self.viewport, "secure": self.url.startswith("https://"), "created": self.created,
                "viewers": len(self.viewers), "can_back": self.can_back, "can_forward": self.can_forward,
                "bot_block": blockpage.describe(self.bot_block) if self.bot_block else None}


Hook = Callable[..., Awaitable[Any]]


class BrowserRuntime:
    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.main_loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._thread_lock = threading.Lock()
        self._ready = threading.Event()
        self._launch_lock: asyncio.Lock | None = None
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None  # the persistent profile shared by every normal tab
        self._private_ctx: Any = None  # the throw-away context of the private tabs
        self._own_browser: Any = None  # a browser launched without a persistent profile (fallback), closed by us
        self.proxy: SafeProxy | None = None
        self.tabs: dict[str, Tab] = {}
        self.order: list[str] = []
        self.ai_tab_id: str | None = None
        self.user_id: int | None = None
        self.adblock = True
        self.last_error: str = ""
        self.launched_at: float | None = None
        self.version: str = ""
        self.channel: str = ""
        self.profile_info: dict[str, Any] = {"persistent": False, "error": ""}
        self._own_pages: set[int] = set()
        self._page_tabs: dict[int, str] = {}
        self._creating = 0
        self._last_active: str | None = None
        self._watchdog: asyncio.Task | None = None
        self._idle_since: float | None = None
        self.hooks: dict[str, Hook] = {}
        self._closing = False
        self._hook_futs: set[Any] = set()
        self._acks: set[asyncio.Future] = set()
        self.page_script = ""  # hidden elements + focus mode (page_rules.py), run in every new document

    # ================================================================== thread plumbing
    def enabled(self) -> tuple[bool, str]:
        if not get_settings().BROWSER_ENABLED:
            return False, "The built-in browser is disabled (BROWSER_ENABLED=false)."
        try:
            import playwright  # noqa: F401
        except ImportError:
            return False, "Playwright is not installed (pip install playwright && playwright install chromium)."
        return True, ""

    def _thread_main(self) -> None:
        loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()  # type: ignore[attr-defined]
        asyncio.set_event_loop(loop)
        self.loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    def _start_thread(self) -> None:
        with self._thread_lock:
            if self._thread is not None and self._thread.is_alive() and self.loop is not None:
                return
            self._ready.clear()
            self._thread = threading.Thread(target=self._thread_main, name="elvin-browser", daemon=True)
            self._thread.start()
        if not self._ready.wait(15):
            raise BrowserUnavailable("the browser thread did not start")

    async def ensure(self) -> None:
        """Start the browser thread + Chromium if needed (called by every public operation)."""
        ok, why = self.enabled()
        if not ok:
            raise BrowserUnavailable(why)
        with contextlib.suppress(RuntimeError):
            self.main_loop = asyncio.get_running_loop()
        if self.loop is None or self._thread is None or not self._thread.is_alive():
            await asyncio.to_thread(self._start_thread)
        assert self.loop is not None
        fut = asyncio.run_coroutine_threadsafe(self._ensure_launched(), self.loop)
        await asyncio.wait_for(asyncio.wrap_future(fut), timeout=120)

    async def call(self, fn: Callable[..., Awaitable[Any]], *args: Any, call_timeout: float = 60.0,
                   **kwargs: Any) -> Any:
        """Run ``fn(*args, **kwargs)`` on the browser loop and return its result."""
        await self.ensure()
        assert self.loop is not None
        fut = asyncio.run_coroutine_threadsafe(fn(*args, **kwargs), self.loop)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), timeout=call_timeout)
        except TimeoutError:
            fut.cancel()
            raise

    def _post_main(self, hook: str, *args: Any) -> None:
        """Run a registered hook (DB writes, logs) on the main loop - fire and forget."""
        fn = self.hooks.get(hook)
        loop = self.main_loop
        if fn is None or loop is None or loop.is_closed() or not loop.is_running():
            return
        coro = fn(*args)
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            coro.close()
            return
        self._hook_futs.add(fut)
        fut.add_done_callback(self._hook_futs.discard)

    async def drain_hooks(self, timeout: float = 10.0) -> None:
        """Wait until the hooks posted so far (history rows, downloads) have finished (tests, shutdown)."""
        pending = [asyncio.wrap_future(f) for f in list(self._hook_futs) if not f.done()]
        if pending:
            await asyncio.wait(pending, timeout=timeout)

    def emit(self, event: str, data: Any, *, room: str | None = None, direct: bool = False) -> Any:
        """Emit a Socket.IO event from any thread (scheduled on the main loop). ``direct``: to a connection of this
        process, past the message queue (Redis) other events go through - for frames."""
        loop = self.main_loop
        if loop is None or loop.is_closed():
            return None
        target = room or (f"user:{self.user_id}" if self.user_id is not None else None)

        async def go() -> None:
            from app.services.realtime import sio

            try:
                await sio.emit(event, data, room=target, **({"ignore_queue": True} if direct else {}))
            except Exception:
                logger.debug("browser emit %s failed", event, exc_info=True)

        try:
            return asyncio.run_coroutine_threadsafe(go(), loop)
        except RuntimeError:
            return None

    def emit_tabs(self) -> None:
        self.emit("browser.tabs", {"tabs": self.tabs_public(), "ai_tab": self.ai_tab_id})

    def emit_tab(self, tab: Tab) -> None:
        self.emit("browser.tab", tab.public())

    # ================================================================== launch / shutdown (browser loop)
    async def _ensure_launched(self) -> None:
        if self._launch_lock is None:
            self._launch_lock = asyncio.Lock()
        async with self._launch_lock:
            if self._browser is not None and self._browser.is_connected() and self._context is not None:
                return
            await self._launch()

    async def _launch(self) -> None:
        from playwright.async_api import async_playwright

        if self.proxy is None:
            self.proxy = SafeProxy(allow_private=netguard.allow_private, adblock=lambda: self.adblock)
            await self.proxy.start()
        tmp = browser_dir() / "tmp-downloads"
        tmp.mkdir(parents=True, exist_ok=True)
        errors: list[str] = []
        try:
            if self._pw is None:
                self._pw = await async_playwright().start()
            for channel in channels.channel_order():
                try:
                    await self._launch_channel(channel, tmp)
                    break
                except Exception as exc:  # noqa: BLE001 - try the next browser
                    first = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
                    errors.append(f"{channel}: {first}"[:300])
                    logger.info("browser channel %s unavailable: %s", channel, first)
                    await self._close_browser()
            else:
                raise RuntimeError("; ".join(errors) or "no browser could be started")
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"[:400]
            logger.error("Chromium launch failed: %s", self.last_error)
            raise BrowserUnavailable(f"Chromium could not start: {self.last_error}. "
                                     "Run: .venv/Scripts/python.exe -m playwright install chromium") from exc
        self.version = self._browser.version
        self.launched_at = time.time()
        self.last_error = ""
        self._browser.on("disconnected", lambda *_: self._on_disconnected())
        self.tabs.clear()
        self.order.clear()
        self._page_tabs.clear()
        if self._watchdog is None or self._watchdog.done():
            self._watchdog = asyncio.ensure_future(self._watchdog_loop())
        logger.info("browser %s %s started (proxy :%s, %s profile)", self.channel, self.version, self.proxy.port,
                    "persistent" if self.profile_info.get("persistent") else "temporary")

    def _context_options(self) -> dict[str, Any]:
        return {"viewport": dict(VIEWPORT), "accept_downloads": True, "service_workers": "block", "locale": "en-US",
                "color_scheme": "light"}

    async def _launch_channel(self, channel: str, tmp: Path) -> None:
        assert self.proxy is not None
        launch = {"channel": channels.playwright_channel(channel), "headless": get_settings().BROWSER_HEADLESS,
                  "args": [f"--proxy-server=http://127.0.0.1:{self.proxy.port}", "--proxy-bypass-list=<-loopback>",
                           *LAUNCH_ARGS],
                  # scrollbars stay visible in the live view (Playwright hides them in headless mode)
                  "ignore_default_args": ["--hide-scrollbars"], "downloads_path": str(tmp), "timeout": 60000}
        context = await self._open_context(launch, self._context_options(), profile_dir(channel))
        self._context, self._browser = context, context.browser  # closed by _close_browser() if anything fails
        self.channel = channel
        await self._setup_context(context, private=False)
        if get_settings().BROWSER_HEADLESS:
            for page in list(context.pages):  # the blank start page of a persistent profile is not a tab
                with contextlib.suppress(Exception):
                    await page.close()

    async def _open_context(self, launch: dict[str, Any], options: dict[str, Any], profile: Path | None) -> Any:
        """The persistent profile (or, when it cannot be used, a temporary one) of a newly launched browser."""
        assert self._pw is not None
        opts = dict(options)
        if profile is not None:
            try:
                context = await self._pw.chromium.launch_persistent_context(str(profile), **launch, **opts)
                self.profile_info = {"persistent": True, "error": ""}
                self._own_browser = None
                return context
            except Exception as exc:
                text = str(exc)
                if any(s in text for s in ("is not found at", "Executable doesn't exist", "not installed")):
                    raise  # this browser is not installed: the caller tries the next one
                first = text.strip().splitlines()[0] if text.strip() else type(exc).__name__
                logger.warning("browser profile %s unavailable (%s) - using a temporary profile", profile, first)
                self.profile_info = {"persistent": False, "error": first[:200]}
        else:
            self.profile_info = {"persistent": False, "error": "the profile folder would be exposed"}
        browser = await self._pw.chromium.launch(**launch)
        try:
            context = await browser.new_context(**opts)
        except Exception:
            with contextlib.suppress(Exception):
                await browser.close()
            raise
        self._own_browser = browser
        return context

    async def _setup_context(self, context: Any, *, private: bool) -> None:
        context.set_default_timeout(15000)
        context.set_default_navigation_timeout(30000)
        await context.route("**/*", self._route)
        context.on("page", lambda p: asyncio.ensure_future(self._on_context_page(p, private=private)))

    async def _close_context(self, context: Any) -> None:
        with contextlib.suppress(Exception):
            await context.close()
        if self._own_browser is not None:
            with contextlib.suppress(Exception):
                await self._own_browser.close()
            self._own_browser = None

    async def _close_browser(self) -> None:
        """Close the private context, the profile and the browser (cookies are written to disk)."""
        private, self._private_ctx = self._private_ctx, None
        if private is not None:
            with contextlib.suppress(Exception):
                await private.close()
        context, self._context = self._context, None
        if context is not None:
            await self._close_context(context)
        elif self._own_browser is not None:
            with contextlib.suppress(Exception):
                await self._own_browser.close()
            self._own_browser = None
        if self._browser is not None:
            with contextlib.suppress(Exception):
                if self._browser.is_connected():
                    await self._browser.close()
        self._browser = None

    def _on_disconnected(self) -> None:
        if not self._closing:
            logger.warning("Chromium disconnected - tabs are gone, it restarts on the next use")
        self._browser = None
        self._context = None
        self._private_ctx = None
        self._own_browser = None
        self.tabs.clear()
        self.order.clear()
        self._page_tabs.clear()
        self.ai_tab_id = None
        self.emit_tabs()

    async def _shutdown_inner(self) -> None:
        self._closing = True
        for tab in list(self.tabs.values()):
            with contextlib.suppress(Exception):
                await self._close_tab_inner(tab.id, emit=False)
        await self._close_browser()
        if self._pw is not None:
            with contextlib.suppress(Exception):
                await self._pw.stop()
            self._pw = None
        if self.proxy is not None:
            with contextlib.suppress(Exception):
                await self.proxy.stop()
            self.proxy = None
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        self._launch_lock = None

    def shutdown_sync(self, timeout: float = 15.0) -> None:
        loop, thread = self.loop, self._thread
        if loop is None or thread is None or not thread.is_alive() or loop.is_closed():
            return
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(self._shutdown_inner(), loop).result(timeout)
        with contextlib.suppress(Exception):
            loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout)
        self.loop = None
        self._thread = None
        self._closing = False

    async def _watchdog_loop(self) -> None:
        """Prune viewers that disconnected, stop idle streams, close Chromium after a long idle time."""
        while True:
            await asyncio.sleep(5)
            try:
                from app.services.realtime import PRESENCE

                live = set(PRESENCE.keys())
                for tab in list(self.tabs.values()):
                    dead = {sid for sid in tab.viewers if sid not in live}
                    for sid in dead:
                        self._drop_viewer(tab, sid)
                    if not tab.viewers and tab.streaming:
                        await self._stop_stream(tab)
                    if tab.ai_until and tab.ai_until < time.time() and tab.ai_label:
                        tab.ai_label = ""
                        self.emit_tab(tab)
                if self.tabs:
                    self._idle_since = None
                elif self._browser is not None:
                    self._idle_since = self._idle_since or time.time()
                    if time.time() - self._idle_since > IDLE_CLOSE_S:
                        logger.info("browser idle for %ss with no tabs: closing Chromium", IDLE_CLOSE_S)
                        self._closing = True
                        await self._close_browser()
                        self._closing = False
                        self._idle_since = None
            except Exception:
                logger.debug("browser watchdog error", exc_info=True)

    # ================================================================== tabs (browser loop)
    def _tab(self, tab_id: str | None) -> Tab:
        tab = self.tabs.get(tab_id or "")
        if tab is None:
            raise TabNotFound(f"browser tab {tab_id!r} does not exist (it may have been closed)")
        return tab

    def _tab_of_page(self, page: Any) -> Tab | None:
        tab_id = self._page_tabs.get(id(page))
        tab = self.tabs.get(tab_id or "")
        return tab if tab is not None and tab.page is page else None

    def tabs_public(self) -> list[dict[str, Any]]:
        return [self.tabs[t].public() for t in self.order if t in self.tabs]

    def tab_limit(self) -> int:
        return min(LIMITS["browser_tabs"], max(1, get_settings().BROWSER_MAX_TABS))

    def _register(self, tab: Tab) -> None:
        self.tabs[tab.id] = tab
        self.order.append(tab.id)
        self._page_tabs[id(tab.page)] = tab.id
        self._own_pages.add(id(tab.page))

    def _unregister(self, tab: Tab) -> None:
        self.tabs.pop(tab.id, None)
        with contextlib.suppress(ValueError):
            self.order.remove(tab.id)
        if self._page_tabs.get(id(tab.page)) == tab.id:
            self._page_tabs.pop(id(tab.page), None)
            self._own_pages.discard(id(tab.page))  # ids are reused once a page object is gone
        if self._last_active == tab.id:
            self._last_active = None

    async def _private_context(self) -> Any:
        if self._private_ctx is None:
            context = await self._browser.new_context(**self._context_options())
            await self._setup_context(context, private=True)
            self._private_ctx = context
        return self._private_ctx

    async def _close_private_if_unused(self) -> None:
        if self._private_ctx is not None and not any(t.private for t in self.tabs.values()):
            context, self._private_ctx = self._private_ctx, None
            with contextlib.suppress(Exception):
                await context.close()  # cookies, storage and cache of the private tabs are gone

    async def _new_tab_inner(self, owner: str, background: bool, private: bool = False) -> dict[str, Any]:
        if len(self.tabs) >= self.tab_limit():
            raise TabLimitReached(f"At most {self.tab_limit()} browser tabs can be open - close one first.")
        context = await self._private_context() if private else self._context
        self._creating += 1
        try:
            page = await context.new_page()
        finally:
            self._creating -= 1
        tab = Tab(id=uuid.uuid4().hex[:10], owner=owner, context=context, page=page, background=background,
                  private=private)
        self._register(tab)
        self._wire_page(tab, page)
        await self._prepare_page(tab)
        if owner == "ai" and not background and not private:
            self.ai_tab_id = tab.id
        self._last_active = tab.id
        self.emit_tabs()
        return tab.public()

    async def _prepare_page(self, tab: Tab) -> None:
        """A control CDP session per page (back/forward state, page rules). Best effort: the page works without it."""
        try:
            tab.ctl = await tab.context.new_cdp_session(tab.page)
        except Exception:
            logger.debug("no control session for tab %s", tab.id, exc_info=True)
        if self.page_script:
            await self._install_page_script(tab)

    async def _install_page_script(self, tab: Tab) -> None:
        """Register the page rules for every new document of the tab and run them in the one it shows now."""
        if tab.ctl is None:
            return
        try:
            old, tab.rules_id = tab.rules_id, None
            if old:
                await tab.ctl.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": old})
            await tab.ctl.send("Page.enable")
            added = await tab.ctl.send("Page.addScriptToEvaluateOnNewDocument",
                                       {"source": self.page_script, "worldName": RULES_WORLD, "runImmediately": True})
            tab.rules_id = added.get("identifier")
        except Exception:
            logger.debug("page rules not installed in tab %s", tab.id, exc_info=True)

    async def _refresh_page_script(self) -> None:
        for tab in list(self.tabs.values()):
            await self._install_page_script(tab)

    async def set_page_script(self, script: str) -> None:
        """The page rules changed (web loop): every open tab gets them now, every new one when it is made. Never
        starts the browser."""
        self.page_script = script
        if self.tabs and self.loop is not None and not self.loop.is_closed():
            fut = asyncio.run_coroutine_threadsafe(self._refresh_page_script(), self.loop)
            await asyncio.wait_for(asyncio.wrap_future(fut), timeout=20)

    def _wire_page(self, tab: Tab, page: Any) -> None:
        page.on("framenavigated", lambda frame: self._on_navigated(tab, frame))
        page.on("domcontentloaded", lambda _p: asyncio.ensure_future(self._on_loaded(tab, final=False)))
        page.on("load", lambda _p: asyncio.ensure_future(self._on_loaded(tab, final=True)))
        page.on("response", lambda resp: self._on_response(tab, resp))
        page.on("download", lambda d: asyncio.ensure_future(self._on_download(tab, d)))
        page.on("filechooser", lambda fc: self._on_file_chooser(tab, fc))
        page.on("dialog", lambda d: asyncio.ensure_future(self._on_dialog(tab, d)))
        page.on("close", lambda _p: asyncio.ensure_future(self._on_page_closed(tab, page)))
        page.on("crash", lambda _p: self._on_crash(tab))

    async def _close_tab_inner(self, tab_id: str, *, emit: bool = True) -> bool:
        tab = self.tabs.get(tab_id)
        if tab is None:
            return False
        self._unregister(tab)
        await self._stop_stream(tab)
        self._cancel_tasks(tab)
        if tab.ctl is not None:
            with contextlib.suppress(Exception):
                await tab.ctl.detach()
        with contextlib.suppress(Exception):
            await tab.page.close()
        if tab.private:
            await self._close_private_if_unused()
        if self.ai_tab_id == tab_id:
            ai_tabs = [t for t in self.order if self.tabs[t].owner == "ai" and not self.tabs[t].background]
            self.ai_tab_id = ai_tabs[-1] if ai_tabs else None
        if emit:
            self.emit_tabs()
        return True

    async def _on_context_page(self, page: Any, *, private: bool) -> None:
        """A page opened by the browser itself (popup, target=_blank): a new tab of the page that opened it."""
        for _ in range(100):  # a page made by _new_tab_inner registers itself as soon as new_page() returns
            if id(page) in self._own_pages or self._creating == 0:
                break
            await asyncio.sleep(0.02)
        if id(page) in self._own_pages:
            return
        opener: Tab | None = None
        with contextlib.suppress(Exception):
            opener_page = await page.opener()
            if opener_page is not None:
                opener = self._tab_of_page(opener_page)
        if opener is None:  # rel=noopener: the tab the user (or the AI) used last in the same kind of context
            last = self.tabs.get(self._last_active or "")
            same = [t for t in self.tabs.values() if t.private == private]
            opener = last if last is not None and last.private == private else (same[-1] if same else None)
        if opener is None:
            with contextlib.suppress(Exception):
                await page.close()
            return
        if len(self.tabs) < self.tab_limit():
            tab = Tab(id=uuid.uuid4().hex[:10], owner=opener.owner, context=page.context, page=page,
                      shared_context=True, background=opener.background, private=private)
            self._register(tab)
            self._wire_page(tab, page)
            await self._prepare_page(tab)
            self._last_active = tab.id
            self.emit_tabs()
            return
        # tab limit reached: open the popup's address in the opener instead
        url = ""
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("domcontentloaded", timeout=5000)
            url = page.url
        with contextlib.suppress(Exception):
            await page.close()
        if url.startswith(("http://", "https://")):
            with contextlib.suppress(Exception):
                netguard.check_navigation_syntax(url)
                await opener.page.goto(url, wait_until="domcontentloaded")

    async def _on_page_closed(self, tab: Tab, page: Any) -> None:
        if self.tabs.get(tab.id) is tab and tab.page is page:
            self._unregister(tab)
            await self._stop_stream(tab)
            self._cancel_tasks(tab)
            if tab.private:
                await self._close_private_if_unused()
            if self.ai_tab_id == tab.id:
                self.ai_tab_id = None
            self.emit_tabs()

    @staticmethod
    def _cancel_tasks(tab: Tab) -> None:
        for task in (tab.input_task, tab.recheck, tab.selection_task, tab.hover_task):
            if task is not None and not task.done():
                task.cancel()

    def _on_crash(self, tab: Tab) -> None:
        tab.nav_error = "This page crashed. Reload it or close the tab."
        tab.loading = False
        self.emit_tab(tab)

    # ------------------------------------------------------------------ page events
    async def _route(self, route: Any) -> None:
        request = route.request
        url = request.url
        verdict = netguard.request_verdict(url, adblock=self.adblock)
        if verdict:
            tab = None
            with contextlib.suppress(Exception):
                tab = self._tab_of_page(request.frame.page)
            if tab is not None:
                tab.blocked += 1
                if verdict == "ad":
                    tab.blocked_ads += 1
                with contextlib.suppress(Exception):
                    if request.is_navigation_request() and request.frame == tab.page.main_frame:
                        tab.nav_error = f"Blocked: {url[:120]} ({verdict})"
            with contextlib.suppress(Exception):
                await route.abort("blockedbyclient")
            return
        with contextlib.suppress(Exception):
            await route.continue_()

    def _on_navigated(self, tab: Tab, frame: Any) -> None:
        try:
            if frame != tab.page.main_frame:
                return
            tab.url = frame.url
            tab.loading = True
            tab.nav_error = ""
            tab.scan = None
            tab.hover = ""
            if tab.owner == "ai" and time.monotonic() - tab.user_act_at < USER_ACT_S:
                self.user_acts(tab.id)  # the button or form the user just used led here
            tab.file_chooser = None
            if tab.url.startswith(("http://", "https://")) and (not tab.nav_trail or tab.nav_trail[-1] != tab.url):
                tab.nav_trail = [*tab.nav_trail[-5:], tab.url]
            self._check_block(tab, url_only=True)  # the title and the page markers are checked once it loaded
            self.emit_tab(tab)
        except Exception:
            logger.debug("navigated handler failed", exc_info=True)

    def _check_block(self, tab: Tab, *, url_only: bool = False) -> None:
        """Is the page in the tab a site's anti-bot block or challenge? (``tab.bot_block``)"""
        if url_only:  # right after a navigation: the title and markers may still be the previous page's; a block
            # still set here belongs to the same document (a new document cleared it in _on_response)
            found = blockpage.detect(tab.url) or tab.bot_block
        else:
            found = blockpage.detect(tab.url, status=tab.doc_status, title=tab.title, marker=tab.marker)
        if found is not None:
            previous = tab.nav_trail[-2] if len(tab.nav_trail) >= 2 and tab.nav_trail[-1] == tab.url else None
            found["url"] = tab.url[:800]
            found["intended_url"] = blockpage.intended_url(tab.url, tab.doc_chain,
                                                           tab.requested_url or previous)[:800]
            if tab.bot_block is None or tab.bot_block.get("url") != found["url"]:
                logger.info("browser tab %s: %s blocks automated browsers (%s)", tab.id, found["host"],
                            found["reason"])
        tab.bot_block = found

    async def _update_nav_state(self, tab: Tab) -> None:
        if tab.ctl is None:
            return
        with contextlib.suppress(Exception):
            history = await tab.ctl.send("Page.getNavigationHistory")
            index, count = int(history.get("currentIndex", 0)), len(history.get("entries") or [])
            tab.can_back, tab.can_forward = index > 0, index < count - 1

    async def _refresh_block(self, tab: Tab) -> bool:
        """Re-read the title and the page's challenge markers and re-check for a bot block (True = it changed)."""
        before = (tab.bot_block or {}).get("reason")
        with contextlib.suppress(Exception):
            tab.title = await tab.page.title()
        marker = None
        with contextlib.suppress(Exception):
            marker = await tab.page.evaluate(blockpage.MARKER_JS)
        tab.marker = str(marker)[:80] if marker else None
        self._check_block(tab)
        return (tab.bot_block or {}).get("reason") != before

    def _schedule_recheck(self, tab: Tab) -> None:
        """Challenges often appear (or set their title) after the load event: look again a little later."""
        if tab.recheck is not None and not tab.recheck.done():
            tab.recheck.cancel()

        async def later(url: str) -> None:
            for delay in (1.5, 4.0):
                await asyncio.sleep(delay)
                if self.tabs.get(tab.id) is not tab or tab.page.url != url:
                    return
                if await self._refresh_block(tab):
                    self.emit_tab(tab)

        tab.recheck = asyncio.ensure_future(later(tab.page.url))

    async def check_block_inner(self, tab_id: str) -> dict[str, Any] | None:
        """The tab's bot block, checked now (the AI tools call this before trusting a page)."""
        tab = self._tab(tab_id)
        if await self._refresh_block(tab):
            self.emit_tab(tab)
        return blockpage.describe(tab.bot_block) if tab.bot_block else None

    async def _on_loaded(self, tab: Tab, *, final: bool) -> None:
        try:
            tab.title = await tab.page.title()
        except Exception:  # noqa: BLE001 - the page may be closing
            tab.title = tab.title or ""
        tab.url = tab.page.url
        if final:
            tab.loading = False
        await self._refresh_block(tab)
        self._schedule_recheck(tab)
        await self._update_nav_state(tab)
        self.emit_tab(tab)
        if tab.url.startswith(("http://", "https://")) and tab.url != tab.last_history and not tab.background \
                and not tab.private:
            tab.last_history = tab.url
            by_ai = tab.ai_nav_until > time.time() or tab.ai_driving()
            self._post_main("history", tab.url, tab.title, by_ai)
        if tab.viewers and tab.cdp is None:
            await self._grab(tab)

    def _on_response(self, tab: Tab, response: Any) -> None:
        try:
            if response.request.resource_type == "document" and response.frame == tab.page.main_frame:
                tab.doc_response = response
                tab.doc_status = int(response.status)
                tab.marker, tab.bot_block = None, None  # a new document: whatever was shown before is gone
                chain: list[str] = []
                request = response.request
                while request is not None and len(chain) < 20:
                    chain.insert(0, request.url)
                    request = request.redirected_from
                tab.doc_chain = chain
                if response.status >= 400 and response.headers.get("x-elvin-blocked"):
                    tab.nav_error = f"Blocked by the network guard: {response.headers.get('x-elvin-blocked')}"
        except Exception:
            logger.debug("response handler failed", exc_info=True)

    async def _on_download(self, tab: Tab, download: Any) -> None:
        by_ai = tab.ai_nav_until > time.time() or tab.ai_driving()
        url = download.url
        name = download.suggested_filename
        self.emit("browser.download", {"tab": tab.id, "status": "downloading", "name": name, "url": url[:300]})
        try:
            failure = await download.failure()
            if failure:
                self.emit("browser.download", {"tab": tab.id, "status": "error", "name": name, "detail": failure})
                return
            path = await download.path()
        except Exception as exc:  # noqa: BLE001 - reported to the user, never raised
            self.emit("browser.download", {"tab": tab.id, "status": "error", "name": name, "detail": str(exc)[:200]})
            return
        self._post_main("download", str(path), name, url, by_ai)

    def _on_file_chooser(self, tab: Tab, chooser: Any) -> None:
        tab.file_chooser = chooser
        tab.file_chooser_at = time.time()
        multiple = False
        with contextlib.suppress(Exception):
            multiple = chooser.is_multiple()
        self.emit("browser.filechooser", {"tab": tab.id, "multiple": multiple})
        self.emit_tab(tab)

    async def _on_dialog(self, tab: Tab, dialog: Any) -> None:
        kind = dialog.type
        self.emit("browser.dialog", {"tab": tab.id, "type": kind, "message": (dialog.message or "")[:500]})
        with contextlib.suppress(Exception):
            if kind in ("alert", "beforeunload"):
                await dialog.accept()
            else:
                await dialog.dismiss()  # confirm()/prompt(): the safe answer is "no"

    # ================================================================== live stream (browser loop)
    async def _start_stream(self, tab: Tab) -> None:
        if tab.streaming:
            return
        tab.wake = tab.wake or asyncio.Event()
        tab.streaming = True
        await self._cast(tab)
        tab.sender = asyncio.ensure_future(self._sender(tab))

    async def _cast(self, tab: Tab) -> None:
        """(Re)start Chromium's screencast in the quality and size the viewers can follow (stream.LEVELS)."""
        quality, scale = LEVELS[tab.pacer.level]
        try:
            if tab.cdp is None:
                cdp = await tab.context.new_cdp_session(tab.page)
                cdp.on("Page.screencastFrame", lambda params: self._on_frame(tab, cdp, params))
                tab.cdp = cdp
            else:
                await tab.cdp.send("Page.stopScreencast")
            tab.cast_data = b""
            await tab.cdp.send("Page.startScreencast", {
                "format": "jpeg", "quality": max(20, int(STREAM_QUALITY * quality)), "everyNthFrame": 1,
                "maxWidth": int(tab.viewport["width"] * scale), "maxHeight": int(tab.viewport["height"] * scale)})
        except Exception:
            logger.debug("screencast unavailable, using screenshots", exc_info=True)
            tab.cdp = None

    async def _stop_stream(self, tab: Tab) -> None:
        tab.streaming = False
        if tab.sender is not None:
            tab.sender.cancel()
            tab.sender = None
        if tab.cdp is not None:
            cdp, tab.cdp = tab.cdp, None
            with contextlib.suppress(Exception):
                await cdp.send("Page.stopScreencast")
            with contextlib.suppress(Exception):
                await cdp.detach()

    def _new_frame(self, tab: Tab, data: bytes, *, sharp: bool) -> None:
        tab.frame, tab.frame_sharp = data, sharp
        tab.frame_seq += 1
        if tab.wake is not None:
            tab.wake.set()

    def _on_frame(self, tab: Tab, cdp: Any, params: dict[str, Any]) -> None:
        try:
            data = base64.b64decode(params["data"])
            tab.scroll_y = (params.get("metadata") or {}).get("scrollOffsetY", 0)
            if data != tab.cast_data:  # the same picture again (a sharp photo makes Chromium repeat it) is no news
                tab.cast_data = data
                tab.changed_at = time.monotonic()
                self._new_frame(tab, data, sharp=False)
        except Exception:
            logger.debug("bad screencast frame", exc_info=True)
        # Chromium sends the next frame only after this ack: a little more often than the stream needs them, so that
        # the newest one is always fresh.
        delay = max(0.0, 0.7 / STREAM_FPS - (time.monotonic() - tab.last_ack_cdp))
        session = params.get("sessionId")

        def ack() -> None:
            tab.last_ack_cdp = time.monotonic()
            with contextlib.suppress(Exception):
                fut = asyncio.ensure_future(cdp.send("Page.screencastFrameAck", {"sessionId": session}))
                self._acks.add(fut)
                fut.add_done_callback(self._acks.discard)

        if delay <= 0:
            ack()
        else:
            asyncio.get_running_loop().call_later(delay, ack)

    async def _sender(self, tab: Tab) -> None:
        """Give every viewer the newest frame as soon as it can take it (stream.Pacer), then a sharp picture once the
        page stands still."""
        pacer = tab.pacer
        assert tab.wake is not None
        while tab.streaming:
            now = time.monotonic()
            for viewer in pacer.due(tab.frame_seq, now) if tab.frame else []:
                self._send_frame(tab, viewer.sid)
                pacer.handed(viewer, tab.frame_seq, now)
            wait = pacer.wake_in(tab.frame_seq, now)
            if tab.frame and not tab.frame_sharp and pacer.viewers:
                still_in = tab.changed_at + STILL_S - now
                if still_in <= 0 and pacer.idle():
                    await self._sharpen(tab)
                    continue
                wait = min(wait, max(0.02, still_in))
            if tab.cdp is None:  # no screencast: poll screenshots (~3 fps)
                wait = min(wait, 0.35)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(tab.wake.wait(), timeout=wait)
            tab.wake.clear()
            if tab.cdp is None:
                await self._grab(tab)
            elif pacer.adapt(time.monotonic()):
                logger.debug("live view of tab %s: level %s", tab.id, pacer.level)
                await self._cast(tab)

    async def _sharpen(self, tab: Tab) -> None:
        """One full-size picture in good quality of the page that stands still."""
        seq = tab.frame_seq
        data = None
        if tab.ctl is not None:
            with contextlib.suppress(Exception):
                shot = await tab.ctl.send("Page.captureScreenshot", {"format": "jpeg", "quality": SHARP_QUALITY,
                                                                     "optimizeForSpeed": True})
                data = base64.b64decode(shot["data"])
        if data is None or tab.frame_seq != seq:  # no photo, or something moved meanwhile: that frame comes first
            tab.frame_sharp = tab.frame_sharp or data is None
            return
        self._new_frame(tab, data, sharp=True)

    async def _grab(self, tab: Tab) -> None:
        with contextlib.suppress(Exception):
            data = await tab.page.screenshot(type="jpeg", quality=SHARP_QUALITY, timeout=5000)
            if data != tab.frame:
                self._new_frame(tab, data, sharp=True)

    def _send_frame(self, tab: Tab, sid: str) -> None:
        """Straight to this viewer's socket: a frame never waits for, or travels through, the message queue."""
        self.emit("browser.frame", {"tab": tab.id, "seq": tab.frame_seq, "w": tab.viewport["width"],
                                    "h": tab.viewport["height"], "scroll_y": tab.scroll_y, "data": tab.frame},
                  room=sid, direct=True)

    async def attach_viewer_inner(self, tab_id: str, sid: str) -> dict[str, Any]:
        tab = self._tab(tab_id)
        tab.viewers.add(sid)
        tab.pacer.add(sid)
        self._last_active = tab.id
        if not tab.streaming:
            await self._start_stream(tab)
        if tab.frame is None:
            await self._grab(tab)
        elif tab.wake is not None:
            tab.wake.set()
        if tab.selection:
            self.emit("browser.selection", {"tab": tab.id, "text": tab.selection}, room=tab.room)
        return tab.public()

    async def detach_viewer_inner(self, tab_id: str, sid: str) -> None:
        tab = self.tabs.get(tab_id)
        if tab is None:
            return
        self._drop_viewer(tab, sid)
        if not tab.viewers:
            await self._stop_stream(tab)

    @staticmethod
    def _drop_viewer(tab: Tab, sid: str) -> None:
        tab.viewers.discard(sid)
        tab.pacer.remove(sid)

    def ack(self, tab_id: str, seq: int, sid: str = "") -> None:
        """The viewer drew frame ``seq`` (called from the web loop)."""
        loop = self.loop
        if loop is None or loop.is_closed() or not isinstance(seq, int):
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._ack_inner, tab_id, seq, sid)

    def _ack_inner(self, tab_id: str, seq: int, sid: str) -> None:
        tab = self.tabs.get(tab_id)
        if tab is not None:
            tab.pacer.drawn(sid, seq, time.monotonic())
            if tab.wake is not None:
                tab.wake.set()

    # ================================================================== user input (browser loop)
    def post_input(self, tab_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """Queue viewer input from the web loop WITHOUT waiting: events reach the tab in the order they arrived."""
        loop = self.loop
        tab = self.tabs.get(tab_id)
        if loop is None or loop.is_closed() or tab is None:
            return {"ok": False, "error": "This tab is gone - pick another tab."}
        if tab.ai_driving():
            return {"ok": False, "error": "The AI is driving this tab - press 'Take over' first."}
        try:
            loop.call_soon_threadsafe(self._enqueue_input, tab_id, event)
        except RuntimeError:
            return {"ok": False, "error": "the browser is restarting"}
        return {"ok": True}

    def _enqueue_input(self, tab_id: str, event: dict[str, Any]) -> bool:
        tab = self.tabs.get(tab_id)
        if tab is None or tab.ai_driving():
            return False
        tab.last_used = time.time()
        self._last_active = tab.id
        if tab.input_q is None:
            tab.input_q = asyncio.Queue(maxsize=400)
            tab.input_task = asyncio.ensure_future(self._input_worker(tab))
        try:
            tab.input_q.put_nowait(event)
        except asyncio.QueueFull:
            logger.debug("input queue of tab %s is full - event dropped", tab.id)
            return False
        return True

    async def user_input_inner(self, tab_id: str, event: dict[str, Any]) -> dict[str, Any]:
        tab = self._tab(tab_id)
        if tab.ai_driving():
            return {"ok": False, "error": "The AI is driving this tab - press 'Take over' first."}
        if not self._enqueue_input(tab_id, event):
            return {"ok": False, "error": "input queue full"}
        return {"ok": True}

    async def _input_worker(self, tab: Tab) -> None:
        assert tab.input_q is not None
        queue = tab.input_q
        held: dict[str, Any] | None = None
        while True:
            event = held or await queue.get()
            held = None
            while not queue.empty():  # coalesce runs of moves / wheel steps: the page never lags behind
                nxt = queue.get_nowait()
                if event.get("kind") == "move" and nxt.get("kind") == "move":
                    event = nxt
                elif event.get("kind") == "wheel" and nxt.get("kind") == "wheel":
                    event = {**nxt, "dx": float(event.get("dx", 0)) + float(nxt.get("dx", 0)),
                             "dy": float(event.get("dy", 0)) + float(nxt.get("dy", 0))}
                else:
                    held = nxt
                    break
            try:
                await self._apply_input(tab, event)
            except Exception:
                logger.debug("input event failed", exc_info=True)
            if event.get("kind") in ("up", "click", "key", "type", "paste"):
                self._schedule_selection(tab)

    def _xy(self, tab: Tab, event: dict[str, Any]) -> tuple[float, float]:
        x = float(event.get("x", 0))
        y = float(event.get("y", 0))
        return (max(0.0, min(x, tab.viewport["width"] - 1)), max(0.0, min(y, tab.viewport["height"] - 1)))

    async def _apply_input(self, tab: Tab, event: dict[str, Any]) -> None:
        kind = event.get("kind")
        page = tab.page
        button = event.get("button") if event.get("button") in ("left", "right", "middle") else "left"
        clicks = max(1, min(3, int(event.get("clicks") or 1)))
        if button == "middle" and kind in ("down", "up", "click"):
            if kind == "up" and tab.middle_dropped:
                tab.middle_dropped = False
                return
            if kind in ("down", "click"):
                over_link = False
                with contextlib.suppress(Exception):
                    over_link = bool(await page.evaluate(LINK_AT_JS, list(self._xy(tab, event))))
                if not over_link:
                    tab.middle_dropped = kind == "down"
                    return
        if tab.owner == "ai" and button != "right":
            await self._note_user_act(tab, kind, event)
        if kind == "move":
            await page.mouse.move(*self._xy(tab, event))
            self._schedule_hover(tab, self._xy(tab, event))
        elif kind == "down":
            await page.mouse.move(*self._xy(tab, event))
            await page.mouse.down(button=button, click_count=clicks)
        elif kind == "up":
            await page.mouse.move(*self._xy(tab, event))
            await page.mouse.up(button=button, click_count=clicks)
        elif kind == "click":
            x, y = self._xy(tab, event)
            await page.mouse.click(x, y, button=button, click_count=clicks)
        elif kind == "wheel":
            await page.mouse.move(*self._xy(tab, event))
            dx = max(-3000.0, min(3000.0, float(event.get("dx", 0))))
            dy = max(-3000.0, min(3000.0, float(event.get("dy", 0))))
            await page.mouse.wheel(dx, dy)
        elif kind == "type":
            text = str(event.get("text", ""))[:MAX_TYPE_CHARS]
            if text:
                await page.keyboard.insert_text(text) if len(text) > 1 else await page.keyboard.type(text)
        elif kind == "paste":
            text = str(event.get("text", ""))
            ready = bool(text and await page.evaluate(FIELD_FOCUSED_JS))
            if ready:
                await page.keyboard.insert_text(text)
            self.emit("browser.paste", {"tab": tab.id, "ok": ready, "chars": len(text) if ready else 0,
                                        "cut": bool(event.get("cut"))}, room=tab.room)
        elif kind == "key":
            key = str(event.get("key", ""))
            if KEY_RE.match(key):
                await page.keyboard.press(key)

    async def _note_user_act(self, tab: Tab, kind: Any, event: dict[str, Any]) -> None:
        """The user clicks or presses Enter in a tab the AI opened: a link makes it theirs now (a new tab it opens is
        theirs too), a button or a form when it leads to another page."""
        if kind in ("up", "click"):
            what = ""
            with contextlib.suppress(Exception):
                what = str(await tab.page.evaluate(ACT_AT_JS, list(self._xy(tab, event))) or "")
            if what == "link":
                self.user_acts(tab.id)
            elif what == "control":
                tab.user_act_at = time.monotonic()
        elif (kind == "key" and str(event.get("key", "")).endswith("Enter")) or (
                kind == "type" and "\n" in str(event.get("text", ""))):
            tab.user_act_at = time.monotonic()

    def _schedule_selection(self, tab: Tab) -> None:
        if not tab.viewers:
            return
        if tab.selection_task is not None and not tab.selection_task.done():
            tab.selection_task.cancel()
        tab.selection_task = asyncio.ensure_future(self._push_selection(tab))

    async def _push_selection(self, tab: Tab) -> None:
        await asyncio.sleep(0.12)
        text = ""
        with contextlib.suppress(Exception):
            text = str(await tab.page.evaluate(SELECTION_JS) or "")
        if text != tab.selection:
            tab.selection = text
            self.emit("browser.selection", {"tab": tab.id, "text": text}, room=tab.room)

    def _schedule_hover(self, tab: Tab, point: tuple[float, float]) -> None:
        """Once the pointer rests: which link is under it? (``browser.hover``, shown in the status bar)"""
        if not tab.viewers:
            return
        if tab.hover_task is not None and not tab.hover_task.done():
            tab.hover_task.cancel()

        async def look() -> None:
            await asyncio.sleep(0.12)
            href = ""
            with contextlib.suppress(Exception):
                href = str(await tab.page.evaluate(LINK_HREF_JS, list(point)) or "")
            if href != tab.hover:
                tab.hover = href
                self.emit("browser.hover", {"tab": tab.id, "url": href}, room=tab.room)

        tab.hover_task = asyncio.ensure_future(look())

    async def clip_info_inner(self, tab_id: str, x: float, y: float, word: bool = False) -> dict[str, Any]:
        """What can be copied at a point of the page view: the selection, a link's address, a picture; and whether the
        cursor is in a field (for Paste). Waits for the clicks that were sent before it."""
        tab = self._tab(tab_id)
        for _ in range(25):
            if tab.input_q is None or tab.input_q.empty():
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.04)
        info = await tab.page.evaluate(CLIP_JS, [x, y, word]) or {}
        return {**info, "text": await self.selection_inner(tab_id)}

    async def image_at_inner(self, tab_id: str, x: float, y: float) -> bytes | None:
        """The picture at a point: the bytes the page already loaded (nothing is fetched again), else a photo of that
        part of the page. None when there is no picture."""
        tab = self._tab(tab_id)
        found = await tab.page.evaluate(IMAGE_AT_JS, [x, y])
        if not found:
            return None
        if tab.ctl is not None and str(found["src"]).startswith(("http://", "https://")):
            with contextlib.suppress(Exception):
                await tab.ctl.send("Page.enable")
                frame = (await tab.ctl.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
                got = await tab.ctl.send("Page.getResourceContent", {"frameId": frame, "url": found["src"]})
                data = base64.b64decode(got["content"]) if got.get("base64Encoded") else got["content"].encode()
                if 0 < len(data) <= IMAGE_MAX_BYTES:
                    return data
        left, top, width, height = found["box"]
        left, top = max(0.0, left), max(0.0, top)
        clip = {"x": left, "y": top, "width": max(1.0, min(width, tab.viewport["width"] - left)),
                "height": max(1.0, min(height, tab.viewport["height"] - top))}
        return await tab.page.screenshot(type="png", clip=clip, timeout=15000)

    async def selection_inner(self, tab_id: str) -> str:
        """The page's current text selection (what Ctrl+C in the live view copies)."""
        tab = self._tab(tab_id)
        text = ""
        with contextlib.suppress(Exception):
            text = str(await tab.page.evaluate(SELECTION_JS) or "")
        tab.selection = text
        return text

    # ================================================================== AI driving state
    def mark_ai(self, tab_id: str, label: str) -> None:
        tab = self.tabs.get(tab_id)
        if tab is None:
            return
        if tab.user_override:
            raise UserTookOver("You took over this tab, so the AI stopped. Press 'Let AI continue' to hand it back.")
        if tab.handed_over:
            raise UserTookOver("You are using this tab yourself now - the AI works in a tab of its own.")
        tab.ai_until = time.time() + AI_DRIVE_S
        tab.ai_nav_until = time.time() + 20
        tab.ai_label = label[:160]
        tab.last_used = time.time()
        self.emit_tab(tab)

    def end_ai(self, tab_id: str) -> None:
        tab = self.tabs.get(tab_id)
        if tab is not None:
            tab.ai_until = 0.0
            tab.ai_label = ""
            self.emit_tab(tab)

    def takeover(self, tab_id: str) -> dict[str, Any]:
        tab = self._tab(tab_id)
        tab.user_override = True
        tab.ai_until = 0.0
        tab.ai_label = ""
        self._to_user(tab)
        self.emit_tab(tab)
        return tab.public()

    def release(self, tab_id: str) -> dict[str, Any]:
        """The user hands the tab (back) to the AI."""
        tab = self._tab(tab_id)
        tab.user_override = False
        if tab.handed_over:
            tab.handed_over, tab.owner, self.ai_tab_id = False, "ai", tab.id
            self.emit_tabs()
        self.emit_tab(tab)
        return tab.public()

    def user_acts(self, tab_id: str) -> None:
        """The user went somewhere in this tab (address, link, back / forward, form): an AI tab becomes theirs. While
        the AI is working in it, that is taking over."""
        tab = self.tabs.get(tab_id)
        if tab is None or tab.owner != "ai":
            return
        if tab.ai_driving():
            self.takeover(tab_id)
        else:
            self._to_user(tab)

    def _to_user(self, tab: Tab) -> None:
        if tab.owner != "ai":
            return
        tab.owner, tab.handed_over, tab.background = "user", True, False
        tab.ai_until = tab.ai_nav_until = 0.0  # what is visited from now on is the user's
        tab.ai_label = ""
        if self.ai_tab_id == tab.id:
            others = [t for t in self.order if self.tabs[t].owner == "ai" and not self.tabs[t].background]
            self.ai_tab_id = others[-1] if others else None
        self.emit_tabs()  # every device redraws its tab strip

    def ai_action(self, tab_id: str, kind: str, label: str, *, point: tuple[int, int] | None = None,
                  box: list[int] | None = None) -> None:
        """Show an AI action in the live view (cursor ripple / highlighted box)."""
        self.emit("browser.ai", {"tab": tab_id, "kind": kind, "label": label[:160],
                                 "point": list(point) if point else None, "box": box})

    # ================================================================== operations (browser loop)
    async def goto_inner(self, tab_id: str, url: str, *, by_ai: bool = False, wait: str = "domcontentloaded",
                         timeout: float = 30000) -> dict[str, Any]:
        tab = self._tab(tab_id)
        tab.nav_error = ""
        tab.requested_url = url
        if by_ai:
            tab.ai_nav_until = time.time() + 20
        status = None
        try:
            response = await tab.page.goto(url, wait_until=wait, timeout=timeout)
            status = response.status if response is not None else None
            if response is not None and response.headers.get("x-elvin-blocked"):
                tab.nav_error = f"Blocked by the network guard: {response.headers['x-elvin-blocked']}"
        except Exception as exc:  # noqa: BLE001 - every navigation error is shown
            message = str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__
            reason = None
            if self.proxy is not None:
                from urllib.parse import urlsplit

                reason = self.proxy.last_refusal_for(urlsplit(url).hostname or "")
            tab.nav_error = f"Blocked by the network guard: {reason}" if reason else message
        tab.url = tab.page.url
        with contextlib.suppress(Exception):
            tab.title = await tab.page.title()
        tab.loading = False
        await self._refresh_block(tab)
        await self._update_nav_state(tab)
        self.emit_tab(tab)
        return {**tab.public(), "status": status}

    async def history_inner(self, tab_id: str, action: str) -> dict[str, Any]:
        tab = self._tab(tab_id)
        with contextlib.suppress(Exception):
            if action == "back":
                await tab.page.go_back(wait_until="domcontentloaded", timeout=20000)
            elif action == "forward":
                await tab.page.go_forward(wait_until="domcontentloaded", timeout=20000)
            elif action == "reload":
                await tab.page.reload(wait_until="domcontentloaded", timeout=30000)
            elif action == "stop":
                await tab.page.evaluate("window.stop()")
        tab.url = tab.page.url
        with contextlib.suppress(Exception):
            tab.title = await tab.page.title()
        tab.loading = False
        await self._refresh_block(tab)
        await self._update_nav_state(tab)
        self.emit_tab(tab)
        return tab.public()

    async def screenshot_inner(self, tab_id: str, *, fmt: str = "png", full_page: bool = False) -> bytes:
        tab = self._tab(tab_id)
        if fmt == "jpeg":
            return await tab.page.screenshot(type="jpeg", quality=80, full_page=full_page, timeout=15000)
        return await tab.page.screenshot(type="png", full_page=full_page, timeout=15000)

    async def evaluate_inner(self, tab_id: str, script: str, arg: Any = None) -> Any:
        tab = self._tab(tab_id)
        return await tab.page.evaluate(script, arg)

    async def html_inner(self, tab_id: str) -> dict[str, Any]:
        """Live DOM HTML + the original document source (view-source) when still available."""
        tab = self._tab(tab_id)
        live = ""
        with contextlib.suppress(Exception):
            live = await tab.page.content()
        source = None
        if tab.doc_response is not None:
            with contextlib.suppress(Exception):
                body = await tab.doc_response.body()
                source = body[:3_000_000].decode("utf-8", errors="replace")
        return {"url": tab.page.url, "title": tab.title, "live": live, "source": source}

    async def click_point_inner(self, tab_id: str, x: float, y: float, *, button: str = "left",
                                clicks: int = 1) -> None:
        tab = self._tab(tab_id)
        x = max(0.0, min(float(x), tab.viewport["width"] - 1))
        y = max(0.0, min(float(y), tab.viewport["height"] - 1))
        await tab.page.mouse.move(x, y, steps=4)
        await tab.page.mouse.click(x, y, button=button, click_count=clicks)

    async def dom_locator_box_inner(self, tab_id: str, dom_index: int) -> list[int] | None:
        tab = self._tab(tab_id)
        loc = tab.page.locator(f'[data-elvin-dom="{int(dom_index)}"]').first
        with contextlib.suppress(Exception):
            await loc.scroll_into_view_if_needed(timeout=4000)
        box = None
        with contextlib.suppress(Exception):
            bb = await loc.bounding_box(timeout=3000)
            if bb:
                box = [int(bb["x"]), int(bb["y"]), int(bb["width"]), int(bb["height"])]
        return box

    async def click_dom_inner(self, tab_id: str, dom_index: int, *, timeout: float = 8000) -> dict[str, Any]:
        tab = self._tab(tab_id)
        loc = tab.page.locator(f'[data-elvin-dom="{int(dom_index)}"]').first
        if await loc.count() == 0:
            return {"ok": False, "error": "element is gone (the page changed) - scan again"}
        box = None
        with contextlib.suppress(Exception):
            await loc.scroll_into_view_if_needed(timeout=4000)
            bb = await loc.bounding_box(timeout=3000)
            if bb:
                box = [int(bb["x"]), int(bb["y"]), int(bb["width"]), int(bb["height"])]
        try:
            await loc.click(timeout=timeout)
            return {"ok": True, "box": box, "via": "dom"}
        except Exception as exc:  # noqa: BLE001 - fall back to a point click
            if box:  # covered/animated: click the centre of its box
                await self.click_point_inner(tab_id, box[0] + box[2] / 2, box[1] + box[3] / 2)
                return {"ok": True, "box": box, "via": "point", "note": str(exc).splitlines()[0][:160]}
            return {"ok": False, "error": str(exc).splitlines()[0][:200]}

    async def fill_dom_inner(self, tab_id: str, dom_index: int, text: str, *, clear: bool = True) -> dict[str, Any]:
        tab = self._tab(tab_id)
        loc = tab.page.locator(f'[data-elvin-dom="{int(dom_index)}"]').first
        if await loc.count() == 0:
            return {"ok": False, "error": "field is gone (the page changed) - scan again"}
        try:
            await loc.scroll_into_view_if_needed(timeout=4000)
            await loc.click(timeout=6000)
            if clear:
                await loc.fill("", timeout=6000)
            await loc.press_sequentially(text[:MAX_TYPE_CHARS], delay=12, timeout=60000)
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            return {"ok": False, "error": str(exc).splitlines()[0][:200]}

    async def type_inner(self, tab_id: str, text: str) -> None:
        tab = self._tab(tab_id)
        await tab.page.keyboard.type(text[:MAX_TYPE_CHARS], delay=12)

    async def press_inner(self, tab_id: str, key: str) -> None:
        if not KEY_RE.match(key or ""):
            raise ValueError(f"unsupported key {key!r} (e.g. Enter, Tab, Escape, ArrowDown, Control+a)")
        tab = self._tab(tab_id)
        await tab.page.keyboard.press(key)

    async def scroll_inner(self, tab_id: str, dx: float, dy: float) -> dict[str, Any]:
        tab = self._tab(tab_id)
        await tab.page.mouse.move(tab.viewport["width"] / 2, tab.viewport["height"] / 2)
        await tab.page.mouse.wheel(max(-5000.0, min(5000.0, dx)), max(-5000.0, min(5000.0, dy)))
        await asyncio.sleep(0.35)
        pos = await tab.page.evaluate("[Math.round(scrollX), Math.round(scrollY), "
                                      "document.documentElement.scrollHeight, innerHeight]")
        return {"scroll_x": pos[0], "scroll_y": pos[1], "doc_height": pos[2], "view_height": pos[3]}

    async def wait_inner(self, tab_id: str, *, seconds: float | None = None, text: str | None = None,
                         state: str | None = None) -> dict[str, Any]:
        tab = self._tab(tab_id)
        if text:
            try:
                await tab.page.get_by_text(text, exact=False).first.wait_for(state="visible",
                                                                             timeout=int((seconds or 15) * 1000))
                return {"found": True}
            except Exception:  # noqa: BLE001 - not found in time
                return {"found": False}
        if state:
            with contextlib.suppress(Exception):
                await tab.page.wait_for_load_state(state, timeout=int((seconds or 15) * 1000))
            return {"state": state}
        await asyncio.sleep(max(0.0, min(float(seconds or 1.0), 60.0)))
        return {"waited": seconds}

    async def set_files_inner(self, tab_id: str, paths: list[str], *, dom_index: int | None = None) -> dict[str, Any]:
        tab = self._tab(tab_id)
        if tab.file_chooser is not None and dom_index is None:
            chooser, tab.file_chooser = tab.file_chooser, None
            await chooser.set_files(paths)
            self.emit_tab(tab)
            return {"ok": True, "via": "file chooser", "count": len(paths)}
        selector = f'[data-elvin-dom="{int(dom_index)}"]' if dom_index is not None else "input[type=file]"
        loc = tab.page.locator(selector).first
        if await loc.count() == 0:
            return {"ok": False, "error": "no file input on this page"}
        await loc.set_input_files(paths, timeout=30000)
        return {"ok": True, "via": "file input", "count": len(paths)}

    async def set_viewport_inner(self, tab_id: str, width: int, height: int) -> dict[str, Any]:
        tab = self._tab(tab_id)
        tab.viewport = {"width": max(320, min(int(width), 1920)), "height": max(320, min(int(height), 1200))}
        await tab.page.set_viewport_size(tab.viewport)
        if tab.streaming:
            await self._stop_stream(tab)
            await self._start_stream(tab)
        self.emit_tab(tab)
        return tab.public()

    async def page_info_inner(self, tab_id: str) -> dict[str, Any]:
        tab = self._tab(tab_id)
        with contextlib.suppress(Exception):
            tab.title = await tab.page.title()
        tab.url = tab.page.url
        return tab.public()

    async def cookies_inner(self, tab_id: str, urls: list[str]) -> list[dict[str, Any]]:
        """Cookies the tab's context holds for ``urls`` (tests and diagnostics; values are never logged)."""
        tab = self._tab(tab_id)
        return await tab.context.cookies(urls)

    # ================================================================== public wrappers (any loop)
    def status(self) -> dict[str, Any]:
        ok, why = self.enabled()
        return {"enabled": ok, "reason": why or self.last_error, "running": self._browser is not None,
                "version": self.version, "tabs": len(self.tabs), "tab_limit": self.tab_limit(),
                "ai_tab": self.ai_tab_id, "adblock": self.adblock,
                "browser": {"channel": self.channel},
                "profile": {"persistent": bool(self.profile_info.get("persistent")),
                            "error": str(self.profile_info.get("error") or "")},
                "private_tabs": sum(1 for t in self.tabs.values() if t.private),
                "stream_fps": STREAM_FPS,
                "proxy": {"port": self.proxy.port if self.proxy else None,
                          **(self.proxy.stats.public() if self.proxy else {})}}

    async def new_tab(self, url: str | None = None, *, owner: str = "user", background: bool = False,
                      by_ai: bool = False, private: bool = False) -> dict[str, Any]:
        tab = await self.call(self._new_tab_inner, owner, background, private)
        if url and url != "about:blank":
            tab = await self.call(self.goto_inner, tab["id"], url, by_ai=by_ai, timeout=40000, call_timeout=50)
        return tab

    async def close_tab(self, tab_id: str) -> bool:
        return await self.call(self._close_tab_inner, tab_id)

    def get_tab(self, tab_id: str | None) -> Tab:
        return self._tab(tab_id)


_RUNTIME: BrowserRuntime | None = None


def get_runtime() -> BrowserRuntime:
    global _RUNTIME
    if _RUNTIME is None:
        _RUNTIME = BrowserRuntime()
        atexit.register(_RUNTIME.shutdown_sync)
    return _RUNTIME
