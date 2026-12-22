"""Built-in skill "social-guard": WhatsApp Web / Telegram Web through the built-in browser tools (or the device
agent), with the same message guard as e-mail.

* The user logs in himself (QR code in the live browser view) - the AI never handles credentials.
* ``scan(platform)``: opens the platform in the AI browser tab, reads the visible chat list (OCR + reader text),
  classifies every preview (ads/promotions from individuals, spam, scams, manipulation, lying cues...), hides
  harmful content for the user's wellbeing (sensitivities in the profile), notifies about urgent chats and asks
  ONE batched approval to block harmful contacts on the platform.
* ``request_send(platform, contact, text)``: sending always needs an approval (kind ``social.send``) and the daily
  limit LIMITS['social_posts_per_day']; the approved job types the message, presses Enter and verifies that the
  text appears in the chat before reporting success. A step that only *asked* for an approval (``done: False`` /
  ``status: awaiting_approval``) means nothing was sent - it is reported as waiting, never as sent. On a device the
  final "type + Enter" runs as already approved when the social.send approval covers exactly this text, contact
  and device (no second dialog).
* Borderline messages and wording only an AI can judge (paraphrased guilt-trips, subtle lies) get the same
  background AI review as e-mail (``guard.review_social``); its verdict is kept across re-scans.
* Platform blocks (from ``guard.block`` approvals) run as ``social.block`` jobs (``social_block.py``);
  ``SenderBlock.platform_blocked`` is only set when the page confirms the block.
* Chats of blocked people are left out of scans, views and notifications. Clear spam, scams and harassment bring up a
  "Block this sender?" card (``app.services.people``).
* Background tracking: every SOCIAL_POLL_S seconds platforms with a logged-in session are re-scanned (background
  lane) so urgent messages and harmful content are noticed even when the user is not looking.
* Browser/device tools are looked up in the tool registry at runtime; when they are missing every function reports
  "browser tools unavailable" instead of failing.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import regex as re
from sqlalchemy import func, select, update

from app.core.config import env
from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.productivity import AuditLog
from app.services import guard, people
from app.services.approvals import approval_executor, create_approval
from app.services.block_reason import for_wellbeing
from app.services.notifications import audit, notify
from app.services.productivity import contact_by_handle
from app.services.queue import JobContext, enqueue, job_handler, scrub_error
from app.services.startup import on_startup, spawn
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext, user_text

logger = logging.getLogger(__name__)

PLATFORMS: dict[str, dict[str, Any]] = {
    "whatsapp": {
        "name": "WhatsApp", "url": "https://web.whatsapp.com/",
        "login": ("use whatsapp on your computer", "scan the qr code", "log into whatsapp web", "steps to log in",
                  "link with phone number", "log in with phone number", "keep me signed in"),
        "ready": ("search or start a new chat", "search or start new chat", "chats", "archived", "unread"),
        "search": "Search or start a new chat", "input": "Type a message", "menu": "Menu",
    },
    "telegram": {
        "name": "Telegram", "url": "https://web.telegram.org/a/",
        "login": ("log in to telegram by qr code", "scan from mobile telegram", "log in by phone number",
                  "sign in to telegram", "log in to telegram"),
        "ready": ("all chats", "search", "saved messages", "chats"),
        "search": "Search", "input": "Message", "menu": "More actions",
    },
}
SCAN_TOOLS = ("browser.open", "browser.read")
SEND_TOOLS = ("browser.open", "browser.read", "browser.type", "browser.click", "browser.press")
BLOCK_TOOLS = ("browser.open", "browser.read", "browser.type", "browser.locate", "browser.click")
DEVICE_SCAN_TOOLS = ("device.open_url", "device.command")
DEVICE_SEND_TOOLS = ("device.open_url", "device.click_text", "device.type")
SOCIAL_POLL_S = 900
MAX_ITEMS = 80
TIME_TOKEN = re.compile(r"^(?:\d{1,2}[:.]\d{2}(?:\s?[ap]\.?m\.?)?|yesterday|today|now|just now|monday|tuesday|"
                        r"wednesday|thursday|friday|saturday|sunday|mon|tue|wed|thu|fri|sat|sun|"
                        r"\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?|\d{1,2}\s+[a-z]{3,9}\.?(?:\s+\d{4})?|"
                        r"[a-z]{3,9}\.?\s+\d{1,2}(?:,\s*\d{4})?)$", re.I)
_NOISE = re.compile(r"^(?:chats?|archived|unread|groups|contacts|status|channels|communities|search.*|all chats|"
                    r"settings|new chat|menu|filter|favou?rites|personal|work|online|typing…?|typing\.\.\.)$", re.I)
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


# =============================================================================== tool plumbing
def _registry() -> Any:
    from app.skills import tools as registry

    return registry


def _have(names: tuple[str, ...]) -> tuple[bool, str]:
    reg = _registry()
    missing = [n for n in names if n not in reg.TOOLS]
    if missing:
        return False, f"browser tools unavailable ({', '.join(missing)} not installed)"
    for n in names:
        ok, why = reg.available(n)
        if not ok:
            return False, f"browser tools unavailable: {why}"
    return True, ""


def tool_status() -> dict[str, Any]:
    browser_ok, browser_why = _have(SCAN_TOOLS)
    send_ok, send_why = _have(SEND_TOOLS)
    device_ok, device_why = _have(DEVICE_SCAN_TOOLS)
    return {"browser": browser_ok, "browser_send": send_ok, "device": device_ok,
            "reason": "" if browser_ok else (f"{browser_why}; device agent available" if device_ok else browser_why),
            "send_reason": send_why, "device_reason": device_why}


def tools_ready(kind: str = "scan", device: str | None = None) -> tuple[bool, str]:
    if device:
        return _have(DEVICE_SCAN_TOOLS if kind == "scan" else DEVICE_SEND_TOOLS)
    ok, why = _have(SCAN_TOOLS if kind == "scan" else SEND_TOOLS)
    return ok, (why or "")


async def _call(name: str, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """Call a registry tool; never raises (missing tools and failures become {"ok": False})."""
    reg = _registry()
    if name not in reg.TOOLS:
        return {"ok": False, "unavailable": True, "error": f"browser tools unavailable ({name} not installed)"}
    try:
        res = await reg.call(name, ctx, args)
    except reg.ToolError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a third-party tool failure must not crash the guard
        logger.warning("tool %s failed: %s", name, exc)
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
    return res if isinstance(res, dict) else {"ok": True, "result": res}


def text_of(result: Any) -> str:
    """Plain text from whatever a browser/device tool returned (reader text, OCR lines, nested results)."""
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        return "\n".join(text_of(x) for x in result if x is not None)
    if isinstance(result, dict):
        for key in ("text", "content", "markdown", "ocr_text"):
            if isinstance(result.get(key), str) and result[key].strip():
                return result[key]
        for key in ("lines", "items", "boxes", "words", "results", "elements"):
            if isinstance(result.get(key), list) and result[key]:
                parts = []
                for x in result[key]:
                    if isinstance(x, dict):
                        parts.append(str(x.get("text") or x.get("label") or x.get("value") or ""))
                    else:
                        parts.append(str(x))
                return "\n".join(p for p in parts if p)
        if isinstance(result.get("result"), (dict, list, str)):
            return text_of(result["result"])
    return ""


def login_state(platform: str, text: str) -> str:
    low = (text or "").lower()
    cfg = PLATFORMS[platform]
    if any(m in low for m in cfg["login"]):
        return "needs_login"
    if any(m in low for m in cfg["ready"]):
        return "logged_in"
    return "unknown"


def parse_chats(text: str) -> list[dict[str, Any]]:
    """Chat-list rows from visible text: name, time, last message preview, unread count (best effort)."""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln and len(ln) <= 500]
    chats: list[dict[str, Any]] = []
    seen: set[str] = set()
    i = 0
    while i < len(lines) - 1 and len(chats) < MAX_ITEMS:
        name, when = lines[i], lines[i + 1]
        if TIME_TOKEN.match(when) and not TIME_TOKEN.match(name) and not _NOISE.match(name) and len(name) <= 80:
            preview, unread, j = "", 0, i + 2
            if j < len(lines) and not (j + 1 < len(lines) and TIME_TOKEN.match(lines[j + 1])):
                preview = lines[j]
                j += 1
                if j < len(lines) and re.fullmatch(r"\d{1,4}", lines[j]) and not (
                        j + 1 < len(lines) and TIME_TOKEN.match(lines[j + 1])):
                    unread = int(lines[j])
                    j += 1
            key = f"{name}|{preview}"
            if key not in seen:
                seen.add(key)
                chats.append({"contact": name, "time": when, "text": preview, "unread": unread,
                              "outgoing": bool(re.match(r"^(?:you|du|vous|tú)\s*:", preview, re.I))})
            i = j
            continue
        i += 1
    return chats


def _item_id(platform: str, contact: str, text: str) -> str:
    return hashlib.sha256(f"{platform}|{contact}|{text}".encode()).hexdigest()[:16]


# =============================================================================== scanning
async def _read_page(ctx: ToolContext) -> str:
    parts = []
    ocr = await _call("browser.ocr", ctx, {"limit": 200}) if "browser.ocr" in _registry().TOOLS else {}
    if ocr.get("ok"):
        parts.append(text_of(ocr))
    read = await _call("browser.read", ctx, {"limit": 12000})
    if read.get("ok"):
        parts.append(text_of(read))
    return "\n".join(p for p in parts if p)


async def _collect_browser(platform: str, ctx: ToolContext) -> dict[str, Any]:
    cfg = PLATFORMS[platform]
    opened = await _call("browser.open", ctx, {"url": cfg["url"]})
    if not opened.get("ok"):
        return {"ok": False, "unavailable": bool(opened.get("unavailable")),
                "error": opened.get("error") or f"could not open {cfg['name']} Web"}
    if "browser.wait" in _registry().TOOLS:
        await _call("browser.wait", ctx, {"seconds": 5})
    text = await _read_page(ctx)
    state = login_state(platform, text)
    if state == "needs_login":
        return {"ok": False, "needs_login": True, "logged_in": False,
                "error": f"Log in to {cfg['name']} Web yourself: open the Browser page and scan the QR code in the "
                         "live view with your phone. The AI never handles your login."}
    return {"ok": True, "logged_in": state == "logged_in", "text": text, "via": "browser"}


async def call_tool(name: str, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """:func:`_call` for the other social handlers."""
    return await _call(name, ctx, args)


async def read_page(ctx: ToolContext) -> str:
    return await _read_page(ctx)


async def open_platform(platform: str, ctx: ToolContext) -> dict[str, Any]:
    """Open WhatsApp Web / Telegram Web and read it: ``needs_login`` | ``logged_in`` | an error."""
    return await _collect_browser(platform, ctx)


def not_done(res: dict[str, Any]) -> bool:
    return _not_done(res)


async def _collect_device(platform: str, device: str, ctx: ToolContext) -> dict[str, Any]:
    cfg = PLATFORMS[platform]
    opened = await _call("device.open_url", ctx, {"device": device, "url": cfg["url"]})
    if not opened.get("ok"):
        return {"ok": False, "error": opened.get("error") or f"could not open {cfg['name']} on {device}"}
    await asyncio.sleep(6)
    ocr = await _call("device.command", ctx, {"device": device, "action": "ocr_screen", "args": {}})
    if not ocr.get("ok"):
        return {"ok": False, "error": ocr.get("error") or "the device could not read its screen"}
    text = text_of(ocr)
    state = login_state(platform, text)
    if state == "needs_login":
        return {"ok": False, "needs_login": True, "logged_in": False,
                "error": f"Log in to {cfg['name']} Web on {device} yourself (scan the QR code)."}
    return {"ok": True, "logged_in": state == "logged_in", "text": text, "via": f"device:{device}"}


async def scan(platform: str, *, ctx: ToolContext | None = None, device: str | None = None,
               background: bool = False) -> dict[str, Any]:
    """Read recent chats and classify them. Harmful content is hidden when the user has sensitivities."""
    platform = (platform or "").strip().lower()
    if platform not in PLATFORMS:
        return {"ok": False, "error": f"unknown platform '{platform}' (whatsapp or telegram)"}
    ctx = ctx or ToolContext(skill="social-guard")
    ok, why = tools_ready("scan", device)
    if not ok:
        return {"ok": False, "unavailable": True, "error": why}
    await ctx.say(f"Opening {PLATFORMS[platform]['name']} Web to check recent chats")
    got = await (_collect_device(platform, device, ctx) if device else _collect_browser(platform, ctx))
    now = datetime.now(UTC)
    if not got.get("ok"):
        if got.get("needs_login"):
            await guard.save_social_scan(platform, {"at": now.isoformat(), "logged_in": False, "items": [],
                                                    "error": got["error"]})
        return got
    chats = parse_chats(got["text"])
    previous = {}
    async with get_sessionmaker()() as db:
        old = await guard.get_social_scan(db, platform) or {}
        await db.commit()
    for it in old.get("items") or []:
        previous[it.get("id")] = it
    asked = set(old.get("asked") or [])
    sens: list[str] = []
    items: list[dict[str, Any]] = []
    counts = {"hidden": 0, "blocked": 0, "flagged": 0, "urgent": 0}
    async with get_sessionmaker()() as db:
        sens = await guard.sensitivities(db)
        reviews = await guard.social_reviews(db, platform)
        blocks = await people.block_index(db)
        await db.commit()
    to_review: list[str] = []
    cases: list[people.Case] = []
    for chat in chats:
        contact, preview = chat["contact"], chat["text"]
        iid = _item_id(platform, contact, preview)
        if blocks.match(platform, contact) is not None:  # blocked people are not read, listed or announced
            counts["blocked"] += 1
            continue
        async with get_sessionmaker()() as db:
            known = await contact_by_handle(db, platform, contact)
            await db.commit()
        if chat["outgoing"] or not preview:
            v = guard.Verdict()
        else:
            v = await guard.classify(None, text=preview, sender=contact, channel=platform, known_contact=bool(known))
            if iid in reviews:  # the AI already gave its second opinion on exactly this message
                v = guard.merge_review(v, reviews[iid])
            elif guard.needs_ai_review(v, preview, platform) and len(to_review) < guard.SOCIAL_REVIEW_MAX:
                to_review.append(iid)
        hide, labels = guard.wellbeing_decision(v, sens)
        item = {"id": iid, "contact": contact, "time": chat["time"], "unread": chat["unread"],
                "outgoing": chat["outgoing"], "classification": v.classification, "risk_score": v.risk_score,
                "reasons": v.reasons[:6], "techniques": v.techniques[:4], "known_contact": bool(known),
                "blocked": False, "hidden": bool(hide),
                "content_warning": guard.content_warning(labels, sens) if hide else "", "text": preview[:1000],
                "new": iid not in previous, "ai_reviewed": iid in reviews, "review_queued": iid in to_review}
        if hide:
            counts["hidden"] += 1
        elif v.harmful:
            counts["flagged"] += 1
        elif v.classification == "urgent" and item["new"]:
            counts["urgent"] += 1
            await notify(f"{PLATFORMS[platform]['name']}: urgent message from {contact[:60]}", preview[:200],
                         level="urgent", kind="social", link="/mail#social")
        if v.harmful and not hide and item["new"]:
            await notify(f"{PLATFORMS[platform]['name']}: possible {v.classification} from {contact[:60]}",
                         ", ".join(v.reasons[:2])[:300], level="warn", kind="guard", link="/mail#social")
        items.append(item)
        if item["new"] and not hide and not chat["outgoing"] and people.is_junk(v.classification, v.reasons, preview):
            async with get_sessionmaker()() as db:
                junk = await people.social_junk(db, platform, contact, iid)
                await db.commit()
            case = people.case_for(v, channel=platform, address=contact, text=preview, known_contact=bool(known),
                                   junk=junk)
            if case is not None:
                cases.append(case)
    approval_id = None
    to_block = [i for i in items if i["hidden"] and i["id"] not in asked]
    if to_block:
        try:
            appr = await guard.request_block(
                [{"channel": platform, "address": i["contact"], "display": i["contact"], "added_by": "ai",
                  "source": "scan", "reason": for_wellbeing(i), "platform": True} for i in to_block],
                title=f"Block {len(to_block)} {PLATFORMS[platform]['name']} "
                f"contact(s) whose messages were hidden for your wellbeing", batch=True,
                chat_id=ctx.chat_id, skill="social-guard")
            approval_id = appr.id
            asked |= {i["id"] for i in to_block}
        except guard.GuardError as exc:
            logger.info("social batch approval not created: %s", exc)
    data = {"at": now.isoformat(), "logged_in": bool(got.get("logged_in")), "via": got.get("via"),
            "items": items, "asked": sorted(asked)[-500:], "counts": counts}
    await guard.save_social_scan(platform, data)
    review_job = None
    if to_review:  # after saving: the review job reads the stored items
        try:
            review_job = await guard.queue_social_review(platform, to_review)
        except Exception as exc:  # noqa: BLE001 - the scan result stands; the review is a second opinion
            logger.warning("social AI review not queued: %s", exc)
    await guard.digest({"hidden": counts["hidden"], "flagged": counts["flagged"]},
                       source=PLATFORMS[platform]["name"], link="/mail#social")
    await people.expire_cards()
    card = await people.review_new(cases, source="scan", chat_id=ctx.chat_id)
    await audit("social.scan", platform, {"chats": len(items), **counts, "background": background,
                                          "ai_reviews_queued": len(to_review) if review_job else 0}, actor="ai")
    return {"ok": True, "platform": platform, "logged_in": data["logged_in"], "chats": len(items), "counts": counts,
            "approval_id": approval_id or card["approval_id"],
            "block_card": {"asked": card["asked"], "blocked_automatically": card["auto"]},
            "ai_review": {"queued": len(to_review) if review_job else 0,
                                                      "job_id": review_job},
            "items": [public_item(i) for i in items[:30]],
            "note": "Detection is heuristic (borderline messages get an AI second opinion in the background); "
                    "nothing is blocked or sent without your approval."}


def public_item(item: dict[str, Any], reveal: bool = False) -> dict[str, Any]:
    out = {k: v for k, v in item.items() if k != "text"}
    out["text"] = item.get("text", "") if (reveal or not item.get("hidden")) else ""
    return out


# =============================================================================== sending (approval)
async def sends_today(db: Any) -> int:
    since = datetime.now(UTC) - timedelta(hours=24)
    done = int((await db.execute(select(func.count()).select_from(AuditLog).where(
        AuditLog.action == "social.sent", AuditLog.created_at >= since))).scalar_one())
    pending = int((await db.execute(select(func.count()).select_from(Approval).where(
        Approval.kind == "social.send", Approval.status.in_(("pending", "approved"))))).scalar_one())
    return done + pending


async def request_send(platform: str, contact: str, text: str, *, ctx: ToolContext | None = None,
                       device: str | None = None) -> dict[str, Any]:
    """Ask the user to approve a message (kind ``social.send``). Nothing is sent before the approval."""
    platform = (platform or "").strip().lower()
    if platform not in PLATFORMS:
        return {"ok": False, "error": f"unknown platform '{platform}' (whatsapp or telegram)"}
    contact = _CTRL.sub("", contact or "").strip()
    text = _CTRL.sub("", text or "").strip()
    if not contact or len(contact) > 200:
        return {"ok": False, "error": "Say who to send it to (contact name or number, max 200 characters)."}
    if not text or len(text) > 4000:
        return {"ok": False, "error": "The message must be 1-4000 characters."}
    ok, why = tools_ready("send", device)
    if not ok:
        return {"ok": False, "unavailable": True, "error": why}
    async with get_sessionmaker()() as db:
        if await sends_today(db) >= LIMITS["social_posts_per_day"]:
            return {"ok": False, "limit": True,
                    "error": f"Daily limit reached: {LIMITS['social_posts_per_day']} social messages per day."}
        if (await people.block_index(db)).match(platform, contact) is not None:
            return {"ok": False, "error": f"{contact} is blocked - unblock first if you really want to write."}
        await db.commit()
    name = PLATFORMS[platform]["name"]
    appr = await create_approval(
        "social.send", f"Send a {name} message to {contact[:60]}",
        f"**{name}** message to **{contact}**{f' (via device {device})' if device else ''}.\n\nThe AI types it in "
        "the chat and presses Enter only after you approve, then checks that it appears in the chat.",
        payload={"platform": platform, "contact": contact, "text": text, "device": device},
        preview={"text": f"To: {contact} ({name})\n\n{text}"}, risk="medium",
        chat_id=ctx.chat_id if ctx else None, skill="social-guard")
    return {"ok": True, "sent": False, "status": "awaiting_approval", "approval_id": appr.id,
            "message": "Waiting for your approval - nothing has been sent yet."}


@approval_executor("social.send")
async def _execute_send(db: Any, appr: Approval) -> dict[str, Any]:
    payload = dict(appr.payload or {})
    payload["approval_id"] = appr.id
    await db.commit()
    job_id = await enqueue("social.send", payload, title=f"Send {payload.get('platform', '')} message",
                           enforce_limit=False)
    return {"ok": True, "queued": True, "sent": False, "job_id": job_id,
            "message": "Approved - the message is being typed; you get a notification with the result."}


AWAITING_STATES = ("awaiting_approval", "pending_approval", "waiting_for_approval")


def _not_done(res: dict[str, Any]) -> bool:
    """A tool result that only asked for an approval (or did not finish): nothing happened yet."""
    return (res.get("done") is False or str(res.get("status") or "") in AWAITING_STATES
            or bool(res.get("pending_approval")) or bool(res.get("awaiting_approval")))


def _waiting(res: dict[str, Any], where: str, step: str, *, final: bool) -> dict[str, Any]:
    """The honest result for a send that stopped at an approval: not sent, waiting (or not finished)."""
    approval_id = res.get("approval_id")
    if not approval_id and str(res.get("status") or "") not in AWAITING_STATES and not res.get("pending_approval") \
            and not res.get("awaiting_approval"):
        return {"ok": False, "sent": False, "verified": False,
                "error": f"{step} did not finish on {where} ({res.get('status') or 'not done'}) - nothing was sent."}
    message = (f"Waiting for your approval on {where} - nothing has been sent yet." if final else
               f"{where} asked for your approval for an earlier step ({step}) - nothing has been sent yet; ask again "
               "to send the message after approving it.")
    return {"ok": True, "sent": False, "awaiting_approval": True, "status": "awaiting_approval",
            "approval_id": approval_id, "verified": False, "message": message}


async def _browser_send(platform: str, contact: str, text: str, ctx: ToolContext) -> dict[str, Any]:
    cfg = PLATFORMS[platform]
    got = await _collect_browser(platform, ctx)
    if not got.get("ok"):
        return got
    steps = [("browser.type", {"text": contact, "target": cfg["search"]}),
             ("browser.wait", {"seconds": 2}),
             ("browser.click", {"target": contact}),
             ("browser.wait", {"seconds": 2}),
             ("browser.type", {"text": text, "target": cfg["input"]}),
             ("browser.press", {"key": "Enter"}),
             ("browser.wait", {"seconds": 3})]
    for name, args in steps:
        if name == "browser.wait" and name not in _registry().TOOLS:
            await asyncio.sleep(args["seconds"])
            continue
        res = await _call(name, ctx, args)
        if not res.get("ok"):
            return {"ok": False, "sent": False, "error": f"{name} failed: {res.get('error') or 'unknown error'}"}
        if _not_done(res):
            return _waiting(res, "the built-in browser", name, final=name == "browser.press")
    page = (await _read_page(ctx)).lower()
    probe = re.sub(r"\s+", " ", text).strip().lower()[:60]
    verified = bool(probe) and probe in re.sub(r"\s+", " ", page)
    if not verified:
        return {"ok": False, "sent": "unknown", "verified": False,
                "error": "Typed the message and pressed Enter, but it could not be found in the chat afterwards - "
                         "please check the chat in the Browser page."}
    return {"ok": True, "sent": True, "verified": True}


async def _covering_approval(approval_id: Any, platform: str, contact: str, text: str,
                             device: str | None) -> Approval | None:
    """The decided ``social.send`` approval when it showed exactly this platform, contact, text and device."""
    try:
        async with get_sessionmaker()() as db:
            appr = await db.get(Approval, int(approval_id)) if approval_id else None
            await db.commit()
    except (TypeError, ValueError):
        return None
    if appr is None or appr.kind != "social.send" or appr.status not in ("approved", "executed"):
        return None
    p = appr.payload or {}
    if (p.get("platform"), p.get("contact"), p.get("text"), p.get("device") or None) != (platform, contact, text,
                                                                                         device or None):
        return None
    return appr


async def _preapproved_final_type(platform: str, contact: str, text: str, device: str, approval_id: Any,
                                  ctx: ToolContext) -> dict[str, Any] | None:
    """The user already approved sending exactly this message (``social.send``): run the final "type + Enter" on
    the device as approved - no second dialog for the same message. None = not covered (the device tool asks)."""
    appr = await _covering_approval(approval_id, platform, contact, text, device)
    if appr is None:
        return None
    try:
        from app.services import devices as dev
    except Exception:  # noqa: BLE001 - device control not installed: the tool path reports it
        return None
    args = {"text": text[:2000], "target": PLATFORMS[platform]["input"], "enter": True}
    try:
        async with get_sessionmaker()() as db:
            target = await dev.resolve_device(db, device, kinds=("agent",))
            await db.commit()
        rec = await dev.record_preapproved(target, "type_text", args, via_approval_id=appr.id, chat_id=ctx.chat_id,
                                           skill="social-guard")
        cmd = await dev.execute_approved(rec, user_id=ctx.user_id, wait=True)
    except dev.DeviceError as exc:
        return {"ok": False, "done": False, "error": exc.detail}
    except Exception as exc:  # noqa: BLE001 - another module's API: fall back to the tool (it asks again)
        logger.warning("pre-approved device send unavailable (%s) - the device tool asks instead", exc)
        return None
    status = str(cmd.get("status") or "")
    if status == "awaiting_approval":  # e.g. the device wants the password for this: still waiting
        return {"ok": True, "done": False, "status": "awaiting_approval",
                "approval_id": cmd.get("approval_id") or getattr(rec, "id", None)}
    ok = status == "ok"
    with contextlib.suppress(Exception):
        async with get_sessionmaker()() as db:
            await db.execute(update(Approval).where(Approval.id == rec.id, Approval.status == "approved")
                             .values(status="executed" if ok else "failed",
                                     result={"ok": ok, "status": status, "command_id": cmd.get("id")}))
            await db.commit()
    return {"ok": ok, "done": ok, "status": status, "error": None if ok else (cmd.get("error") or status)}


async def _device_send(platform: str, contact: str, text: str, device: str, ctx: ToolContext,
                       *, approval_id: Any = None) -> dict[str, Any]:
    cfg = PLATFORMS[platform]
    steps = [("device.open_url", {"device": device, "url": cfg["url"]}),
             ("device.click_text", {"device": device, "text": cfg["search"][:120]}),
             ("device.type", {"device": device, "text": contact}),
             ("device.click_text", {"device": device, "text": contact[:120]}),
             ("device.type", {"device": device, "text": text[:2000], "target": cfg["input"], "enter": True})]
    for index, (name, args) in enumerate(steps):
        final = index == len(steps) - 1
        res = await _preapproved_final_type(platform, contact, text, device, approval_id, ctx) if final else None
        if res is None:
            res = await _call(name, ctx, args)
        if not res.get("ok"):
            return {"ok": False, "sent": False, "error": f"{name} failed on {device}: {res.get('error')}"}
        if _not_done(res):  # only an approval was requested: nothing was typed or sent
            return _waiting(res, device, name, final=final)
        if name == "device.open_url":
            await asyncio.sleep(6)
    return {"ok": True, "sent": True, "verified": False,
            "message": f"Typed and sent on {device}; the device agent cannot confirm delivery."}


def _job_ctx(ctx: JobContext) -> ToolContext:
    async def say(message: str) -> None:
        await ctx.step(message)

    return ToolContext(job_id=ctx.job_id, chat_id=ctx.chat_id, user_id=ctx.user_id, skill="social-guard",
                       step=say, log=say)


@job_handler("social.send", lane="interactive", timeout_s=600, max_attempts=1, title="Send social message")
async def _send_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    platform, contact, text = payload.get("platform", ""), payload.get("contact", ""), payload.get("text", "")
    device = payload.get("device")
    async with get_sessionmaker()() as db:
        done_today = int((await db.execute(select(func.count()).select_from(AuditLog).where(
            AuditLog.action == "social.sent", AuditLog.created_at >= datetime.now(UTC) - timedelta(hours=24))))
            .scalar_one())
        await db.commit()
    if done_today >= LIMITS["social_posts_per_day"]:
        result = {"ok": False, "sent": False, "error": "daily social message limit reached"}
    elif platform not in PLATFORMS:
        result = {"ok": False, "sent": False, "error": "unknown platform"}
    else:
        tctx = _job_ctx(ctx)
        ok, why = tools_ready("send", device)
        if not ok:
            result = {"ok": False, "sent": False, "unavailable": True, "error": why}
        else:
            result = await (_device_send(platform, contact, text, device, tctx, approval_id=payload.get("approval_id"))
                            if device else _browser_send(platform, contact, text, tctx))
    name = PLATFORMS.get(platform, {}).get("name", platform)
    if result.get("awaiting_approval") or (result.get("ok") and result.get("sent") is not True):
        # Waiting for an approval: NOT sent - never audited or announced as sent.
        result = {**result, "sent": False}
        await audit("social.send_waiting", f"{platform}:{contact}"[:300],
                    {"approval_id": payload.get("approval_id"), "waiting_for": result.get("approval_id")},
                    actor="ai")
        await notify(f"{name} message to {contact[:60]} is waiting for your approval",
                     str(result.get("message") or "Nothing has been sent yet.")[:300], level="info", kind="social",
                     link="/devices" if device else "/browser")
    elif result.get("ok"):
        await audit("social.sent", f"{platform}:{contact}"[:300], {"verified": result.get("verified", False),
                                                                   "approval_id": payload.get("approval_id")},
                    actor="ai")
        await notify(f"{name} message sent to {contact[:60]}", text[:200], level="success", kind="social")
    else:
        await audit("social.send_failed", f"{platform}:{contact}"[:300], {"error": str(result.get("error"))[:300]},
                    actor="ai")
        await notify(f"{name} message to {contact[:60]} NOT sent", scrub_error(result.get("error") or "", 300),
                     level="warn", kind="social", link="/browser")
    return result


# =============================================================================== platform block
async def _approved_block(payload: dict[str, Any]) -> bool:
    """Did the user approve blocking exactly this person on exactly this site?"""
    try:
        approval_id = int(payload.get("approval_id") or 0)
    except (TypeError, ValueError):
        return False
    async with get_sessionmaker()() as db:
        appr = await db.get(Approval, approval_id) if approval_id else None
        await db.commit()
    if appr is None or appr.kind != "guard.block" or appr.status not in ("approved", "executed"):
        return False

    def sites(it: dict[str, Any]) -> list[str]:  # approvals from before "sites" only say "platform": true
        return it.get("sites") or ([str(it.get("channel"))] if it.get("platform") else [])

    return any(it.get("address") == payload.get("contact") and payload.get("platform") in sites(it)
               for it in (appr.payload or {}).get("items") or [])


@job_handler("social.block", lane="interactive", timeout_s=900, max_attempts=1, title="Block contact on platform")
async def _block_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    from app.services import people
    from app.skills.handlers import social_block

    platform, contact = str(payload.get("platform") or ""), str(payload.get("contact") or "")
    shown = people.plain(payload.get("display") or contact, 60)
    name = guard.PLATFORM_NAMES.get(platform, platform)
    ok, why = _have(BLOCK_TOOLS)
    if not await _approved_block(payload):
        result: dict[str, Any] = {"ok": False, "status": "failed", "by_hand": "",
                                  "error": "No approval for blocking this person there - nothing was done."}
    elif not ok:
        result = {"ok": False, "status": "unavailable", "unavailable": True, "error": why,
                  "by_hand": social_block.by_hand(platform)}
    else:
        await ctx.step(f"Blocking {shown} on {name}")
        result = await social_block.block_on_site(platform, contact, _job_ctx(ctx))
    steps = f" By hand: {result['by_hand']}." if result.get("by_hand") else ""
    await people.set_site_status(payload.get("block_id"), platform, result["status"],
                                 "" if result.get("ok") else f"{result.get('error')}{steps}")
    if result.get("ok"):
        await notify(f"Blocked {shown} on {name}",
                     f"{name} now shows them as blocked." if not result.get("already") else
                     f"They were already blocked on {name}.", level="success", kind="guard", link="/mail#blocks")
    else:
        await notify(f"Not blocked on {name}: {shown}",
                     f"{result.get('error')}{steps} Elvin still hides their messages.",
                     level="warn", kind="guard", link="/mail#blocks")
    return result


# =============================================================================== jobs + background tracking
@job_handler("social.scan", lane="interactive", timeout_s=600, max_attempts=1, title="Scan social chats")
async def _scan_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await scan(str(payload.get("platform") or "whatsapp"), ctx=_job_ctx(ctx), device=payload.get("device"),
                      background=bool(payload.get("background")))


async def _tracking_loop() -> None:
    await asyncio.sleep(60)
    interval = max(120, int(env("SOCIAL_POLL_S", SOCIAL_POLL_S, int)))
    while True:
        try:
            ok, _why = tools_ready("scan")
            if ok:
                for platform in PLATFORMS:
                    async with get_sessionmaker()() as db:
                        session = await guard.social_session(db, platform)
                        await db.commit()
                    if session.get("logged_in"):
                        slot = int(datetime.now(UTC).timestamp() // interval)
                        await enqueue("social.scan", {"platform": platform, "background": True},
                                      title=f"Background check: {PLATFORMS[platform]['name']}", lane="background",
                                      enforce_limit=False, idempotency_key=f"social-scan-{platform}-{slot}")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("social tracking tick failed")
        await asyncio.sleep(interval)


@on_startup
async def start_social_tracking(settings: Any) -> None:
    spawn(_tracking_loop(), "social-tracking")


# =============================================================================== skill handler
async def check_text(text: str, *, platform: str = "email") -> dict[str, Any]:
    """Classify a pasted message with the guard (cheap signals + knowledge base)."""
    channel = platform if platform in guard.CHANNELS else "other"
    v = await guard.classify(None, text=text[:20000], channel=channel)
    return {"ok": True, **v.as_dict(),
            "note": "Heuristic signals, not proof - nothing was blocked or sent."}


@skill_handler("social-guard")
async def run(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """Manifest tasks: scan_email | scan_social(platform) | check(text) | send(platform, contact, text) |
    block(platform?, address|contact, reason?). Also: teach (or any request like "this is a new manipulation
    technique: ...") and status. ``request`` = the user's whole message."""
    task = str(args.get("task") or args.get("action") or "").lower()
    request = str(args.get("request") or "")
    platform = str(args.get("platform") or "").lower()
    taught = guard.parse_teach(request) or guard.parse_teach(str(args.get("text") or ""))
    if task == "teach" or (taught and task not in ("send", "block")):
        parsed = taught or {}
        domain = str(args.get("domain") or parsed.get("domain") or "manipulation")
        description = str(args.get("description") or parsed.get("description") or args.get("text") or request)
        try:
            return await guard.teach(domain=domain, description=description, title=args.get("title"),
                                     examples=args.get("examples"), ctx=ctx)
        except guard.GuardError as exc:
            return {"ok": False, "error": str(exc)}
    if task in ("scan_email", "scan_inbox"):
        from app.skills.handlers.email_assistant import scan_inbox

        return await scan_inbox(ctx, int(args.get("limit") or 50))
    if task in ("scan_social", "scan") or (not task and platform in PLATFORMS):
        target = platform or "whatsapp"
        if target not in PLATFORMS:
            return {"ok": False, "error": f"Scanning works for WhatsApp Web and Telegram Web, not '{target}'."}
        return await scan(target, ctx=ctx, device=args.get("device"))
    if task == "check":
        text = str(args.get("text") or request).strip()
        if not text:
            return {"ok": False, "error": "Paste the message to check."}
        return await check_text(text, platform=platform or "email")
    if task == "send":
        if platform and platform not in PLATFORMS:
            return {"ok": False, "error": f"Sending works on WhatsApp and Telegram, not '{platform}'."}
        return await request_send(platform or "whatsapp", str(args.get("contact") or ""),
                                  str(args.get("text") or ""), ctx=ctx, device=args.get("device"))
    if task == "block":
        channel = platform if platform in guard.CHANNELS else ("email" if not platform else "other")
        address = str(args.get("address") or args.get("contact") or "")
        try:
            appr = await guard.request_block([{"channel": channel, "address": address,
                                               "reason": str(args.get("reason") or ""), "source": "chat",
                                               "platform": channel in guard.SITE_PLATFORMS}],
                                             chat_id=ctx.chat_id, skill="social-guard", request=user_text(ctx))
        except guard.GuardError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "status": "awaiting_approval", "approval_id": appr.id, "blocked": False,
                "message": "Waiting for your approval - nothing is blocked yet."}
    if task == "status" or not task:
        async with get_sessionmaker()() as db:
            sessions = {p: await guard.social_session(db, p) for p in PLATFORMS}
            await db.commit()
        return {"ok": True, "tools": tool_status(), "sessions": sessions}
    return {"ok": False, "error": f"unknown task '{task}' (scan_email, scan_social, check, send, block, teach)"}
