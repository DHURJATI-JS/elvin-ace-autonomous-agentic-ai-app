"""Blocking a person on the site itself, with the site's own Block button in the app's built-in browser (job
``social.block``, queued only by an approved ``guard.block``).

The browser is the one the user logged in to: Elvin never logs in and never sees a password. Controls are found with
``browser.locate`` (page source + DOM + OCR + vision), because their position and markup change. Checks that the right
person is blocked: the chat row must start with exactly that name (a profile is opened by its address), and the site's
"Block <name>?" must name exactly them - another name, or no name and no sign that the open chat is theirs, cancels.
Success is only reported when the site itself shows the block: a new "You blocked this contact" that was not there
before (a spammer can write that into the chat) or its Unblock button.

Every other ending is said plainly - not logged in, the site looks different, no such chat, not confirmed - together
with the steps to do it by hand. The person stays blocked inside Elvin either way.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import regex as re

from app.services import guard
from app.services.people import plain
from app.skills import tools as registry
from app.skills.tools import ToolContext

logger = logging.getLogger(__name__)

__all__ = ["SITES", "block_on_site", "by_hand", "exactly", "same_person"]

# The approval dialog said "presses the site's own Block": the click on it in this job needs no second dialog.
registry.COVERED_BY_JOB_APPROVAL.setdefault("guard.block", frozenset({"browser.click"}))


@dataclass(frozen=True)
class Site:
    name: str
    url: str                              # "{handle}" = the person's own page, else the chat list (searched)
    menu: tuple[str, ...]                 # the chat's / profile's menu button
    done: tuple[str, ...]                 # page text that proves the block
    by_hand: tuple[str, ...]
    search: tuple[str, ...] = ()
    info: tuple[str, ...] = ()            # opens the person's details, where Block is too
    login: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()         # "this page isn't available"


SITES: dict[str, Site] = {
    "whatsapp": Site(
        "WhatsApp", "https://web.whatsapp.com/", menu=("Menu", "More options"),
        done=("you blocked this contact", "tap to unblock", "click to unblock"),
        search=("Search or start a new chat", "Search name or number", "Search"), info=("Contact info",),
        by_hand=("Open the chat in WhatsApp", "Tap their name at the top", "Scroll down and tap Block")),
    "telegram": Site(
        "Telegram", "https://web.telegram.org/a/", menu=("More actions", "More"),
        done=("unblock user", "you blocked this user", "user is blocked"), search=("Search",),
        info=("View profile", "Open profile"),
        by_hand=("Open the chat in Telegram", "Tap their name, then the ⋮ menu", "Tap Block user")),
    "instagram": Site(
        "Instagram", "https://www.instagram.com/{handle}/", menu=("Options", "More options"),
        done=("unblock",), login=("log in", "sign up", "log into instagram"),
        missing=("page isn't available", "page isn’t available", "profile isn't available"),
        by_hand=("Open their Instagram profile", "Tap ⋯", "Tap Block")),
    "x": Site(
        "X", "https://x.com/{handle}", menu=("More",), done=("is blocked", "unblock"),
        login=("log in", "sign up", "happening now"),
        missing=("account doesn't exist", "account doesn’t exist", "this account doesn"),
        by_hand=("Open their profile on X", "Tap ⋯", "Tap Block")),
}
_INPUT_KINDS = {"input", "textarea", "textbox", "searchbox", "combobox", "contenteditable", "field"}
#: What may follow the name in a chat row: nothing, a time, a date, a day or a status ("Alex 10:42 Hi").
_AFTER_NAME = re.compile(r"^(?:$|\d{1,2}[:.]\d{2}\b|\d{1,2}[/.-]\d{1,2}\b|[·|•]|(?:yesterday|today|now|online|typing|"
                         r"last\s+seen|mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|"
                         r"sat(?:urday)?|sun(?:day)?)\b)", re.I)
_ASKS = re.compile(r"\bblock\s+(?P<who>[^?\n]{1,80}?)\s*\?", re.I)
_NOBODY = re.compile(r"^(?:(?:this|the)\s+)?(?:contact|user|person|account|chat|profile|number|them|him|her)$", re.I)
WAIT_S = 2.0


class _Stop(Exception):
    """The block did not happen on the site: ``status`` for the list, the message for the user."""

    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


def by_hand(platform: str) -> str:
    site = SITES.get(platform)
    return " → ".join(site.by_hand) if site else ""


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\p{Cc}\p{Cf}]+", " ", str(text or ""))).strip().lower()


def exactly(contact: str, shown: Any) -> bool:
    """Is this name or number the person, and nobody else? "Alex" is neither "Alex 2" nor "Alex Smith"."""
    digits = guard.phone_key(contact)
    if digits:
        return guard.phone_key(_norm(shown)) == digits
    name = _norm(contact).lstrip("@")
    return bool(name) and _norm(shown).lstrip("@") == name


def same_person(contact: str, row: Any) -> bool:
    """Does this chat row (name, time, last message) belong to the person?"""
    if exactly(contact, row):
        return True
    shown = _norm(row).lstrip("@")
    digits = guard.phone_key(contact)
    if digits:
        return bool(re.match(r"[+(\d]", shown)) and re.sub(r"\D", "", shown).startswith(digits)
    name = _norm(contact).lstrip("@")
    rest = shown[len(name):]
    return bool(name) and shown.startswith(name) and rest[:1].isspace() and bool(_AFTER_NAME.match(rest.lstrip()))


async def _tool(name: str, ctx: ToolContext, **args: Any) -> dict[str, Any]:
    from app.skills.handlers import social_guard

    res = await social_guard.call_tool(name, ctx, args)
    if res.get("user_took_over"):
        raise _Stop("interrupted", "You took over the browser, so Elvin stopped.")
    if res.get("blocked") and res.get("bot_block"):
        raise _Stop("site_changed", f"The site showed a security check instead of the page: {res.get('error')}")
    if res.get("declined") or social_guard.not_done(res):
        raise _Stop("failed", "The browser asked for another confirmation, so Elvin stopped.")
    if res.get("unavailable"):
        raise _Stop("unavailable", str(res.get("error") or "The built-in browser is not available."))
    return res


async def _pause(ctx: ToolContext, times: float = 1) -> None:
    """Give the page time to react (``WAIT_S`` x ``times``)."""
    seconds = WAIT_S * times
    if "browser.wait" in registry.TOOLS:
        await _tool("browser.wait", ctx, seconds=seconds)
    else:
        await asyncio.sleep(seconds)


async def _page(ctx: ToolContext) -> str:
    """What the page shows, line by line (OCR + reader text)."""
    from app.skills.handlers import social_guard

    return await social_guard.read_page(ctx)


def _shows(page: str, markers: tuple[str, ...]) -> int:
    """How often the page shows any of these texts."""
    text = _norm(page)
    return sum(text.count(m) for m in markers)


def _own_text(c: dict[str, Any], label: str) -> str:
    """The control's text - for an icon button ("⋮") the label it was found by, when that matched exactly."""
    text = str(c.get("text") or "")
    if re.search(r"[\p{L}\p{N}]", text):
        return text
    score = float((((c.get("evidence") or {}).get("dom")) or {}).get("score") or 0.0)
    return label if score >= 0.95 else text


async def _find(ctx: ToolContext, labels: tuple[str, ...], accept: Callable[[str], bool]) -> dict[str, Any] | None:
    """The control whose own text passes ``accept``. Several (a chat list and a chat both have a menu): the one
    furthest to the right, which belongs to the open chat."""
    for label in labels:
        res = await _tool("browser.locate", ctx, target=label)
        if not res.get("ok"):
            continue
        hits = [c for c in [res, *(res.get("alternatives") or [])]
                if accept(_own_text(c, label)) and str(c.get("kind") or "").lower() not in _INPUT_KINDS]
        if hits:
            hit = max(hits, key=lambda c: (c.get("box") or [0])[0])
            return {"element_id": hit.get("element_id"), "point": hit.get("point"),
                    "text": str(hit.get("text") or label)}
    return None


async def _click(ctx: ToolContext, found: dict[str, Any]) -> bool:
    if found.get("element_id"):
        args: dict[str, Any] = {"element_id": int(found["element_id"])}
    elif found.get("point"):
        args = {"x": float(found["point"][0]), "y": float(found["point"][1])}
    else:
        args = {"target": found["text"]}
    return bool((await _tool("browser.click", ctx, **args)).get("ok"))


async def _open_chat(site: Site, platform: str, contact: str, ctx: ToolContext) -> None:
    from app.skills.handlers import social_guard

    got = await social_guard.open_platform(platform, ctx)
    if got.get("needs_login"):
        raise _Stop("needs_login", f"You are not logged in to {site.name} in Elvin's browser. Log in there yourself "
                                   "(Browser page, scan the QR code), then try again.")
    if got.get("unavailable"):
        raise _Stop("unavailable", str(got.get("error") or "The built-in browser is not available."))
    if not got.get("ok"):
        raise _Stop("failed", f"{site.name} could not be opened: {got.get('error') or 'no answer'}")
    if not got.get("logged_in"):
        raise _Stop("site_changed", f"{site.name} looks different from what Elvin knows: it could not see your chats.")
    for label in site.search:
        if (await _tool("browser.type", ctx, text=contact, target=label)).get("ok"):
            break
    else:
        raise _Stop("site_changed", f"{site.name} looks different from what Elvin knows: no search box.")
    await _pause(ctx)
    row = await _find(ctx, (contact,), lambda t: same_person(contact, t))
    if row is None:
        raise _Stop("not_found", f"Elvin found no {site.name} chat that is exactly “{contact}”.")
    if not await _click(ctx, row):
        raise _Stop("failed", f"The chat with {contact} could not be opened.")


async def _open_profile(site: Site, contact: str, ctx: ToolContext) -> None:
    from app.skills.handlers import social_guard

    handle = contact.strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_.]{1,30}", handle):
        raise _Stop("not_found", f"“{contact}” is not a {site.name} handle.")
    opened = await _tool("browser.open", ctx, url=site.url.format(handle=handle))
    if not opened.get("ok"):
        raise _Stop("failed", f"{site.name} could not be opened: {opened.get('error') or 'no answer'}")
    await _pause(ctx, 2)
    page = await _page(ctx)
    if "browser.scan" in registry.TOOLS:  # "Log in" is a button: not part of the page's text
        page += "\n" + social_guard.text_of(await _tool("browser.scan", ctx, limit=60))
    if _shows(page, site.missing):
        raise _Stop("not_found", f"{site.name} has no profile @{handle} (or it already hides from you).")
    if sum(_shows(page, (m,)) for m in site.login) >= 2 or "accounts/login" in str(opened.get("url") or ""):
        raise _Stop("needs_login", f"You are not logged in to {site.name} in Elvin's browser. Log in there yourself "
                                   "on the Browser page, then try again.")


def _is_block(text: str, contact: str) -> bool:
    """"Block", "Block user", "Block <this person>" - never "Report", "Block and report", "Unblock" or another name."""
    m = re.match(r"^(?:🚫\s*)?block\b(?P<who>.*)$", _norm(text))
    if not m or "report" in m.group("who"):
        return False
    who = m.group("who").strip(" ?:")
    return not who or bool(_NOBODY.match(who)) or exactly(contact, who)


async def _unblock_shown(ctx: ToolContext) -> bool:
    """The site offers "Unblock" for the open person: they are blocked there."""
    return await _find(ctx, ("Unblock",), lambda t: _norm(t).split(" ")[0].strip("🚫") == "unblock") is not None


async def _press_block(site: Site, contact: str, ctx: ToolContext) -> bool:
    """Menu → Block → confirm; False when the site already offers Unblock (nothing is pressed then)."""
    def block_button(text: str) -> bool:
        return _is_block(text, contact)

    before = _shows(await _page(ctx), site.done)

    menu = await _find(ctx, site.menu, lambda t: _norm(t) in {_norm(m) for m in site.menu})
    if menu is None or not await _click(ctx, menu):
        raise _Stop("site_changed", f"{site.name} looks different from what Elvin knows: no menu button.")
    await _pause(ctx, 0.5)
    control = await _find(ctx, ("Block",), block_button)
    if control is None and await _unblock_shown(ctx):
        return False
    if control is None and site.info:  # some versions keep Block on the person's details page
        info = await _find(ctx, site.info, lambda t: _norm(t) in {_norm(i) for i in site.info})
        if info is not None and await _click(ctx, info):
            await _pause(ctx)
            await _tool("browser.scroll", ctx, dy=1500)
            control = await _find(ctx, (f"Block {contact}", "Block"), block_button)
            if control is None and await _unblock_shown(ctx):
                return False
    if control is None or not await _click(ctx, control):
        raise _Stop("site_changed", f"{site.name} looks different from what Elvin knows: no Block button.")
    await _pause(ctx, 0.5)
    page = await _page(ctx)
    if _shows(page, site.done) > before:
        return True  # this version blocks without asking
    named = [w for m in _ASKS.finditer(page) if not _NOBODY.match(w := m.group("who").strip())]
    if named and not any(exactly(contact, w) for w in named):
        await _tool("browser.press", ctx, key="Escape")
        raise _Stop("wrong_person", f"{site.name} was about to block “{plain(named[0], 60)}”, not “{contact}”. Elvin "
                                    "cancelled.")
    if not named and site.search and not any(exactly(contact, line) for line in page.splitlines()):
        await _tool("browser.press", ctx, key="Escape")
        raise _Stop("wrong_person", f"{site.name} does not say who it would block, and Elvin is not sure the open chat "
                                    f"is “{contact}”. Elvin cancelled.")
    confirm = await _find(ctx, ("Block",), block_button)
    if confirm is None or not await _click(ctx, confirm):
        raise _Stop("site_changed", f"{site.name} looks different from what Elvin knows: no button to confirm.")
    await _pause(ctx)
    if _shows(await _page(ctx), site.done) <= before and not await _unblock_shown(ctx):
        raise _Stop("unverified", f"Elvin pressed Block, but {site.name} does not confirm it. Please check there.")
    return True


async def block_on_site(platform: str, contact: str, ctx: ToolContext) -> dict[str, Any]:
    """Press the site's Block for exactly this person: ``{"ok", "status", "error"?, "by_hand"}``."""
    site = SITES.get(platform)
    if site is None:
        return {"ok": False, "status": "unavailable", "by_hand": "",
                "error": f"Elvin cannot block people on {guard.PLATFORM_NAMES.get(platform, platform)} itself."}
    try:
        if site.search:
            await _open_chat(site, platform, contact, ctx)
        else:
            await _open_profile(site, contact, ctx)
        await _pause(ctx)
        await ctx.say(f"Pressing Block on {site.name}")
        pressed = await _press_block(site, contact, ctx)
    except _Stop as stop:
        return {"ok": False, "status": stop.status, "error": str(stop), "by_hand": by_hand(platform),
                "needs_login": stop.status == "needs_login"}
    return {"ok": True, "status": "blocked", "already": not pressed, "by_hand": by_hand(platform)}
