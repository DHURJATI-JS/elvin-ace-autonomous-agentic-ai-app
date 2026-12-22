"""The block list: people and senders whose messages Elvin keeps away (``sender_blocks`` + ``block_details``).

One list for every kind of sender (:data:`KINDS`): an e-mail address, a whole e-mail domain, a phone number (covers
WhatsApp, Telegram, Signal and SMS) or a handle on one platform. Identities are stored encrypted, like contacts; the
lookup uses a hash.

**Who decides.** The guard (``app.services.guard``) classifies new mail and scanned chats. :func:`case_for` picks the
clear cases - scams, harassment, spam and the same stranger sending junk again and again - and :func:`review_new` asks
the user ONE "Block this sender?" approval for them, with short quotes as evidence. Each sender is asked about once in
:data:`ASK_AGAIN_DAYS` days. Only when the user switched "block obvious spam automatically" on (off by default) are
obvious spam and scams from strangers blocked without a question - never a contact, never someone the user wrote to,
never an address that may be forged, and within ``blocks_per_day``.

**What a block does** is in ``guard._execute_block`` (mail is moved, never deleted), ``mail`` (new mail goes to the
provider's spam folder) and ``app.skills.handlers.social_block`` (the site's own Block button).
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import regex as re
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import LIMITS
from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.people_models import BlockDetail
from app.models.productivity import Contact, EmailMessage, SenderBlock
from app.services import guard
from app.services.block_reason import reason_for
from app.services.notifications import audit, notify
from app.services.productivity import contact_by_email, contact_by_handle, normalize_email
from app.services.realtime import sync

logger = logging.getLogger(__name__)

__all__ = ["KINDS", "Case", "Target", "auto_block", "block_index", "case_for", "describe", "details_for",
           "evidence_quotes", "expire_cards", "find_blocks", "get_prefs", "junk_count", "latest_suspect",
           "list_blocks", "mask", "nonsense_signals", "parse_target", "plain", "resolve_targets", "review_new",
           "set_prefs", "set_site_status", "visible_chats"]

KINDS: dict[str, str] = {
    "email": "E-mail address", "domain": "E-mail domain", "phone": "Phone number", "whatsapp": "WhatsApp",
    "telegram": "Telegram", "signal": "Signal", "sms": "SMS", "instagram": "Instagram", "x": "X (Twitter)",
    "facebook": "Facebook", "linkedin": "LinkedIn", "discord": "Discord", "other": "Other",
}
ADDED_BY = {"user": "added by you", "ai": "suggested by Elvin, approved by you", "auto": "blocked automatically"}
PREFS_SETTING = "guard.block_prefs"
ASKED_SETTING = "guard.block_asked"
JUNK_SETTING = "guard.social_junk"
DEFAULT_PREFS = {"auto_block": False, "suggest": True}
ASK_AGAIN_DAYS = 30
CARD_TTL_S = 6 * 3600
CARD_SENDERS = 5          # senders on one card; the rest come up again with their next message
JUNK_DAYS = 14
CLEAR_RISK = 0.8          # scam / phishing risk that is worth a card
OBVIOUS_RISK = 0.9        # ... and that counts as "obvious" for the automatic block
CLEAR_SPAM = 1.6          # spam score of one clearly spammy message
REPEAT_JUNK = 3           # junk messages from one stranger in JUNK_DAYS days = repeated nonsense
HARASSMENT_THEMES = frozenset({"threat", "abuse", "harassment", "sexual", "self-harm"})
JUNK_CLASSES = ("spam", "scam", "phishing", "manipulation")
AD_REASON = "Advertising / selling from an individual"
FORGED_REASON = "Sender authentication (SPF/DKIM/DMARC) failed"
LIST_REASON = "Mailing-list header"


def cards_per_day() -> int:
    """"Block this sender?" cards Elvin may open by itself per day (``LIMIT_BLOCK_CARDS_PER_DAY`` in .env)."""
    return LIMITS["block_cards_per_day"]


# =============================================================================== text shown to the user
_INVISIBLE = re.compile(r"[\p{Cc}\p{Cf}\p{Co}\p{Cn}]+")
_LINK = re.compile(r"(?:https?://|www\.)\S+|\b(?:[a-z0-9-]+\.)+[a-z]{2,24}/\S*", re.I)


def plain(text: str | None, limit: int = 140) -> str:
    """Sender-controlled text for a dialog: one line, no control or direction characters, no markdown, no links."""
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = _LINK.sub("(link)", _INVISIBLE.sub(" ", t))
    t = re.sub(r"[*`\[\]<>#|~\\{}]", "", t)  # "_" stays: it belongs to names ("john_doe")
    t = re.sub(r"\s+", " ", t).strip()
    return t if len(t) <= limit else t[: limit - 1].rstrip() + "…"


def mask(value: str | None) -> str:
    """``p•••@example.com`` / ``+1 •••00`` / ``A•••`` for logs and other unencrypted places."""
    v = plain(value, 200)
    if "@" in v and not v.startswith("@"):
        local, _, domain = normalize_email(v).rpartition("@")
        return f"{local[:1]}•••@{domain}" if domain else "•••"
    digits = re.sub(r"\D", "", v)
    if len(digits) >= 6 and len(digits) >= len(re.sub(r"\s", "", v)) - 3:
        return f"•••{digits[-2:]}"
    return f"{v[:1]}•••" if v else "•••"


# =============================================================================== evidence
def evidence_quotes(text: str, subject: str = "", *, limit: int = 3) -> list[dict[str, str]]:
    """Short quotes of what the guard's rules matched: ``[{"quote", "why"}]``."""
    blob = f"{subject}\n{text}"[:20000]
    found: list[tuple[float, int, str]] = []
    for rule in guard.RULES:
        if rule.category == "distress" or rule.weight < 0.4:
            continue
        m = rule.pattern.search(blob)
        if m:
            found.append((rule.weight, m.start(), rule.label))
    for m in list(guard.INDIVIDUAL_AD.finditer(blob))[:1]:
        found.append((0.8, m.start(), AD_REASON))
    for m in list(guard.SPAM_PHRASES.finditer(blob))[:2]:
        found.append((0.35, m.start(), "Spam wording"))
    out: list[dict[str, str]] = []
    spans: list[tuple[int, int]] = []
    for _weight, at, why in sorted(found, key=lambda f: (-f[0], f[1])):
        if any(s <= at <= e for s, e in spans):
            continue
        start = max(blob.rfind(c, 0, at) for c in "\n.!?") + 1
        end = min([p for p in (blob.find(c, at + 12) for c in "\n.!?") if p > 0] or [len(blob)]) + 1
        start = max(start, at - 60)
        spans.append((start, end))
        quote = plain(blob[start:end], 120)
        if quote:
            out.append({"quote": quote, "why": why})
        if len(out) >= limit:
            break
    return out


_FLOOD = re.compile(r"([\p{L}!?])\1{5,}|(\p{L}{2,3})\2{3,}", re.I)  # "aaaaaaa", "!!!!!!!", "hahahaha"
_SAME_WORD = re.compile(r"\b(\w{2,20})\b(?:[\s,!.]+\1\b){4,}", re.I)
_KEYBOARD = re.compile(r"asdf|qwer|zxcv|hjkl|sdfg|dfgh|fghj|uiop", re.I)
_EMOJI = re.compile(r"\p{Extended_Pictographic}")


def nonsense_signals(text: str) -> list[str]:
    """Signs of a message without content: character floods, the same word again and again, keyboard mashing, only
    emoji. Only when that is at least half of the message - separator lines and tracking codes in normal mail do not
    count. Friends send "hahahaha" too, so one such message is never a reason to block on its own."""
    t = _LINK.sub(" ", str(text or ""))
    size = len(re.sub(r"\s", "", t))
    mashed = [w for w in re.findall(r"[A-Za-z]{6,}", t)
              if _KEYBOARD.search(w) or not re.search(r"[aeiouy]", w, re.I)]
    share = {
        "the same characters over and over": sum(len(m.group(0)) for m in _FLOOD.finditer(t)),
        "the same word over and over": sum(len(re.sub(r"\s", "", m.group(0))) for m in _SAME_WORD.finditer(t)),
        "random letters": sum(len(w) for w in mashed),
        "only emoji": len(_EMOJI.findall(t)),
    }
    return [sign for sign, n in share.items() if n >= 8 and 2 * n >= size]


# =============================================================================== clear cases
@dataclass
class Case:
    """A sender who clearly sends nonsense, spam, scams or abuse, with the evidence to show the user."""

    channel: str
    address: str
    display: str
    kind: str                      # scam | harassment | spam | nonsense
    reason: str
    evidence: list[dict[str, str]] = field(default_factory=list)
    known_contact: bool = False
    obvious: bool = False          # clear enough for the automatic block (when the user switched it on)
    forged: bool = False
    mailing_list: bool = False     # the user may have subscribed: asked about, never blocked automatically

    def item(self, source: str) -> dict[str, Any]:
        note = "The address may be forged: the mail failed the sender check." if self.forged else (
            "This is a mailing list: unsubscribing may be enough." if self.mailing_list else "")
        return {"channel": self.channel, "address": self.address, "display": self.display,
                "reason": reason_for(self.reason, evidence=self.evidence),
                "evidence": self.evidence, "added_by": "ai", "source": source, "contact": self.known_contact,
                "platform": self.channel in guard.SITE_PLATFORMS,
                "note": note}


def case_for(v: guard.Verdict, *, channel: str, address: str, display: str = "", text: str = "", subject: str = "",
             known_contact: bool = False, junk: int = 0) -> Case | None:
    """Is this message a clear case? ``junk``: junk messages from the same sender lately, this one included.

    Borderline messages are left to the AI review first. A known contact is only ever suggested for threats or
    abuse, and never counts as obvious."""
    if v.borderline and v.harm < guard.BORDERLINE[1]:
        return None
    reasons = [str(r) for r in v.reasons]
    forged, newsletter = FORGED_REASON in reasons, any(r.startswith(LIST_REASON) for r in reasons)
    kind, reason, obvious = "", "", False
    if v.classification == "manipulation" and HARASSMENT_THEMES & set(v.themes):
        kind, reason = "harassment", "threats or abuse"
    elif known_contact:
        return None
    elif v.classification in ("scam", "phishing") and v.risk_score >= CLEAR_RISK:
        kind = "scam"
        reason = "phishing: tries to get your data" if v.classification == "phishing" else "scam message"
        obvious = v.risk_score >= OBVIOUS_RISK
    elif v.classification == "spam" and (v.scores.get("spam", 0.0) >= CLEAR_SPAM or junk >= 2):
        kind, reason, obvious = "spam", "spam", v.scores.get("spam", 0.0) >= CLEAR_SPAM or junk >= REPEAT_JUNK
    elif junk >= REPEAT_JUNK:
        kind, reason = "nonsense", f"sent you {junk} junk messages in {JUNK_DAYS} days"
    if not kind:
        return None
    quotes = evidence_quotes(text, subject)
    for sign in nonsense_signals(text)[: 3 - len(quotes)]:
        quotes.append({"quote": plain(text, 120), "why": sign})
    if not quotes and text:
        quotes = [{"quote": plain(text, 120), "why": reason}]
    return Case(channel=channel, address=address, display=plain(display or address, 120), kind=kind, reason=reason,
                evidence=quotes[:3], known_contact=known_contact, forged=forged, mailing_list=newsletter,
                obvious=obvious and not (known_contact or forged or newsletter))


def is_junk(classification: str, reasons: list[str] | None, text: str) -> bool:
    return classification in JUNK_CLASSES or any(str(r).startswith(AD_REASON) for r in reasons or []) \
        or bool(nonsense_signals(text))


async def junk_count(db: AsyncSession, sender_hash: str | None, *, days: int = JUNK_DAYS) -> int:
    """Junk e-mails from one sender in the last ``days`` days (spam, scams, ads from a person, nonsense)."""
    if not sender_hash:
        return 0
    since = datetime.now(UTC) - timedelta(days=days)
    rows = (await db.execute(select(EmailMessage).where(
        EmailMessage.sender_hash == sender_hash, EmailMessage.folder.not_in(("sent", "drafts", "outbox")),
        EmailMessage.received_at >= since).order_by(EmailMessage.id.desc()).limit(50))).scalars().all()
    return sum(1 for r in rows if is_junk(r.classification, r.reasons, r.body))


async def social_junk(db: AsyncSession, channel: str, address: str, item_id: str) -> int:
    """Count a junk chat message (once per message id) and return the sender's junk messages of the last days.
    Chats only show their last message, so the count is kept here. The caller commits."""
    from app.services.settings_store import get_setting, set_setting

    seen = dict(await get_setting(db, JUNK_SETTING, {}) or {})
    key = guard.block_hash(channel, address)
    now = datetime.now(UTC).timestamp()
    rows = [r for r in seen.get(key) or [] if now - float(r[0]) < JUNK_DAYS * 86400 and r[1] != item_id]
    rows.append([now, item_id])
    seen[key] = rows[-20:]
    newest = sorted(seen.items(), key=lambda kv: -float(kv[1][-1][0]))[:500]
    await set_setting(db, JUNK_SETTING, dict(newest))
    return len(rows)


# =============================================================================== preferences + asking once
async def get_prefs(db: AsyncSession) -> dict[str, bool]:
    from app.services.settings_store import get_setting

    stored = await get_setting(db, PREFS_SETTING, {}) or {}
    return {k: bool(stored.get(k, v)) for k, v in DEFAULT_PREFS.items()}


async def set_prefs(db: AsyncSession, **changes: bool | None) -> dict[str, bool]:
    from app.services.settings_store import set_setting

    prefs = await get_prefs(db)
    prefs.update({k: bool(v) for k, v in changes.items() if k in DEFAULT_PREFS and v is not None})
    await set_setting(db, PREFS_SETTING, prefs)
    return prefs


async def _asked(db: AsyncSession) -> dict[str, float]:
    from app.services.settings_store import get_setting

    oldest = datetime.now(UTC).timestamp() - ASK_AGAIN_DAYS * 86400
    return {k: float(t) for k, t in dict(await get_setting(db, ASKED_SETTING, {}) or {}).items() if float(t) > oldest}


async def _remember_asked(cases: list[Case]) -> None:
    from app.services.settings_store import set_setting

    async with get_sessionmaker()() as db:
        asked = await _asked(db)
        now = datetime.now(UTC).timestamp()
        asked.update({guard.block_hash(c.channel, c.address): now for c in cases})
        await set_setting(db, ASKED_SETTING, dict(sorted(asked.items(), key=lambda kv: -kv[1])[:2000]))
        await db.commit()


async def _cards_today(db: AsyncSession) -> int:
    since = datetime.now(UTC) - timedelta(hours=24)
    rows = (await db.execute(select(Approval).where(Approval.kind == "guard.block", Approval.created_at >= since)
                             .limit(500))).scalars().all()
    return sum(1 for a in rows if (a.payload or {}).get("suggested"))


# =============================================================================== automatic block (opt-in)
async def _wrote_to(db: AsyncSession, address: str) -> bool:
    """Did the user ever write to this address? (``to`` is encrypted: the latest sent mail is checked)"""
    rows = (await db.execute(select(EmailMessage).where(EmailMessage.folder.in_(("sent", "outbox", "drafts")))
                             .order_by(EmailMessage.id.desc()).limit(1000))).scalars().all()
    return any(address in (r.to_addrs or "").lower() for r in rows)


async def may_auto_block(db: AsyncSession, case: Case) -> bool:
    """Only obvious spam / scams from a stranger: not a contact, never written to, not a forged or brand address."""
    if not case.obvious or case.known_contact or case.forged or case.kind not in ("spam", "scam"):
        return False
    if case.channel == "email":
        address = normalize_email(case.address)
        domain = address.rpartition("@")[2]
        brands = [d for domains in guard.BRANDS.values() for d in domains if d not in guard.FREEMAIL]
        if any(domain == d or domain.endswith("." + d) for d in brands):
            return False
        return await contact_by_email(db, address) is None and not await _wrote_to(db, address)
    # A chat whose title is a name is saved in the user's phone: only a bare number is a stranger.
    return guard.phone_key(case.address) is not None and await contact_by_handle(db, case.channel, case.address) is None


async def auto_block(cases: list[Case]) -> list[Case]:
    """Block these senders inside Elvin without asking (the user switched this on). Their mail is moved to Blocked
    (and to the provider's spam folder); blocking on a social site itself still needs an approval."""
    done: list[Case] = []
    for case in cases:
        async with get_sessionmaker()() as db:
            if not await may_auto_block(db, case) or await guard.is_blocked(db, case.channel, case.address):
                await db.commit()
                continue
            if await guard.blocks_today(db) >= LIMITS["blocks_per_day"]:
                await db.commit()
                logger.info("automatic block skipped: daily block limit reached")
                break
            block, _created = await guard.add_block(db, {**case.item("auto"), "added_by": "auto"})
            moved, remote = await guard.file_blocked_mail(db, block)
            await audit("guard.auto_block", mask(case.address), {"kind": case.kind, "moved": moved}, actor="ai", db=db)
            await db.commit()
            block_id = block.id
        await guard.junk_on_mailbox(remote)
        await sync(None, "sender_block", "create", block_id, {"id": block_id})
        done.append(case)
    if done:
        await sync(None, "email", "bulk", None, {"reason": "block"})
        names = ", ".join(c.display for c in done[:3]) + (f" and {len(done) - 3} more" if len(done) > 3 else "")
        await notify("Blocked obvious spam automatically", f"{names}. Wrong? Unblock them in Blocked people.",
                     level="info", kind="guard", link="/mail#blocks")
    return done


# =============================================================================== the "Block this sender?" card
async def expire_cards() -> int:
    """Close unanswered cards Elvin opened by itself once their time is up, on every device. (A pending approval is
    shown again on every page load, so an ignored question would never go away.)"""
    from app.services.approvals import serialize
    from app.services.realtime import emit_user

    now = datetime.now(UTC)
    async with get_sessionmaker()() as db:
        rows = (await db.execute(select(Approval).where(Approval.kind == "guard.block", Approval.status == "pending")
                                 .limit(200))).scalars().all()
        old = [a for a in rows if (a.payload or {}).get("suggested") and a.expires_at
               and (a.expires_at if a.expires_at.tzinfo else a.expires_at.replace(tzinfo=UTC)) < now]
        for a in old:
            a.status, a.decided_at = "expired", now
        await db.commit()
        closed = [serialize(a) for a in old]
    for a in closed:
        await emit_user(None, "approval", a)
    return len(closed)


async def review_new(cases: list[Case], *, source: str, chat_id: int | None = None) -> dict[str, Any]:
    """New clear cases (after a mail check or a chat scan): block automatically what the user allowed, ask about the
    rest with one card. Call it without an open write transaction."""
    out: dict[str, Any] = {"auto": 0, "asked": 0, "approval_id": None}
    unique = list({guard.block_hash(c.channel, c.address): c for c in cases}.values())
    if not unique:
        return out
    async with get_sessionmaker()() as db:
        prefs = await get_prefs(db)
        asked = await _asked(db)
        open_cards = await _cards_today(db)
        fresh = []
        for c in unique:
            if not await guard.is_blocked(db, c.channel, c.address):
                fresh.append(c)
        await db.commit()
    if prefs["auto_block"]:
        blocked = await auto_block(fresh)
        out["auto"] = len(blocked)
        fresh = [c for c in fresh if c not in blocked]
    ask = [c for c in fresh if guard.block_hash(c.channel, c.address) not in asked]
    if not prefs["suggest"] or not ask or open_cards >= cards_per_day():
        return out
    order = {"harassment": 0, "scam": 1, "spam": 2, "nonsense": 3}
    ask = sorted(ask, key=lambda c: order.get(c.kind, 9))[:CARD_SENDERS]
    try:
        appr = await guard.request_block([c.item(source) for c in ask], chat_id=chat_id, skill="social-guard",
                                         suggested=True, ttl_s=CARD_TTL_S)
    except guard.GuardError as exc:
        logger.info("block card not created: %s", exc)
        return out
    await _remember_asked(ask)
    return {**out, "asked": len(ask), "approval_id": appr.id}


# =============================================================================== reading the list
async def details_for(db: AsyncSession, block_ids: list[int]) -> dict[int, BlockDetail]:
    if not block_ids:
        return {}
    rows = (await db.execute(select(BlockDetail).where(BlockDetail.block_id.in_(block_ids)))).scalars().all()
    return {r.block_id: r for r in rows}


def describe(b: SenderBlock, d: BlockDetail | None = None) -> dict[str, Any]:
    """One entry of the list for the page and the chat tools."""
    created = b.created_at if (b.created_at is None or b.created_at.tzinfo) else b.created_at.replace(tzinfo=UTC)
    added_by = d.added_by if d is not None else "user"
    sites = dict(d.sites or {}) if d is not None else {}
    if not sites and b.platform_blocked:
        sites = {b.channel: {"status": "blocked", "note": "", "at": None}}
    return {"id": b.id, "channel": b.channel, "kind": KINDS.get(b.channel, b.channel), "display": b.display,
            "identity": (d.identity if d is not None else "") or b.display, "reason": b.reason,
            "added_by": added_by, "added_by_label": ADDED_BY.get(added_by, added_by),
            "source": d.source if d is not None else "", "evidence": list(d.evidence or []) if d is not None else [],
            "platform_blocked": b.platform_blocked, "sites": sites,
            "site_options": [p for p in guard.SITE_PLATFORMS if p == b.channel
                             or (b.channel == "phone" and p in guard.PHONE_SITES)],
            "created_at": created.isoformat() if created else None}


async def list_blocks(db: AsyncSession, *, channel: str = "", q: str = "", offset: int = 0,
                      limit: int = 30) -> tuple[list[dict[str, Any]], bool]:
    stmt = select(SenderBlock)
    if channel:
        stmt = stmt.where(SenderBlock.channel == channel)
    stmt = stmt.order_by(SenderBlock.id.desc())
    needle = (q or "").strip().lower()[:200]
    if needle:  # identities are encrypted: matched in Python
        rows = list((await db.execute(stmt.limit(5000))).scalars())
        details = await details_for(db, [r.id for r in rows])
        digits = re.sub(r"\D", "", needle)
        rows = [r for r in rows if needle in r.display.lower() or needle in (r.reason or "").lower()
                or (r.id in details and needle in (details[r.id].identity or "").lower())
                or (len(digits) >= 4 and digits in re.sub(r"\D", "", r.display))]
        window = rows[offset:offset + limit + 1]
    else:
        window = list((await db.execute(stmt.offset(offset).limit(limit + 1))).scalars())
        details = await details_for(db, [r.id for r in window])
    return [describe(b, details.get(b.id)) for b in window[:limit]], len(window) > limit


async def set_site_status(block_id: int | None, platform: str, status: str, note: str = "") -> None:
    """Record what happened with the block on the site itself (shown in the list)."""
    if not block_id:
        return
    async with get_sessionmaker()() as db:
        block = await db.get(SenderBlock, block_id)
        if block is None:
            return
        detail = (await details_for(db, [block_id])).get(block_id)
        if detail is None:
            detail = BlockDetail(block_id=block_id, identity=block.display, source="page")
            db.add(detail)
        detail.sites = {**(detail.sites or {}), platform: {"status": status, "note": note[:600],
                                                           "at": datetime.now(UTC).isoformat()}}
        block.platform_blocked = any(s.get("status") == "blocked" for s in detail.sites.values())
        await db.commit()
    await sync(None, "sender_block", "update", block_id, {"id": block_id, "platform": platform, "status": status})


# =============================================================================== matching senders to blocks
@dataclass
class BlockIndex:
    """The whole list in memory, to filter many chats at once."""

    by_key: dict[tuple[str, str], int] = field(default_factory=dict)
    people: list[tuple[dict[str, str], str, str, int]] = field(default_factory=list)  # blocked contacts

    def match(self, channel: str, address: str) -> int | None:
        for key in guard.block_keys(channel, address):
            if key in self.by_key:
                return self.by_key[key]
        needle = (address or "").strip().lower()
        digits = guard.phone_key(address)
        for handles, phone, name, block_id in self.people:
            handle = handles.get(channel, "").lower()
            if (needle and needle in (handle, name)) or (digits and digits in (phone, guard.phone_key(handle))):
                return block_id
        return None


async def block_index(db: AsyncSession) -> BlockIndex:
    rows = (await db.execute(select(SenderBlock.id, SenderBlock.channel, SenderBlock.value_hash))).all()
    index = BlockIndex({(ch, h): i for i, ch, h in rows})
    if not rows:
        return index
    contacts = (await db.execute(select(Contact).where(Contact.blocked.is_(True)).limit(2000))).scalars().all()
    for c in contacts:
        handles = {str(k): str(v) for k, v in (c.handles or {}).items()}
        identities = [("email", c.email), ("phone", c.phone), *handles.items()]
        block_id = next((index.by_key[k] for ch, val in identities if val for k in guard.block_keys(ch, val)
                         if k in index.by_key), None)
        if block_id is not None:
            index.people.append((handles, guard.phone_key(c.phone) or "", (c.name or "").strip().lower(), block_id))
    return index


async def visible_chats(db: AsyncSession, platform: str,
                        items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Scanned chats without blocked people (also those blocked after the scan), and how many were left out."""
    index = await block_index(db)
    shown = [i for i in items if not i.get("blocked") and index.match(platform, str(i.get("contact") or "")) is None]
    return shown, len(items) - len(shown)


async def find_blocks(db: AsyncSession, who: str) -> list[dict[str, Any]]:
    """Entries that match what the user called someone (an address, number, handle or name)."""
    who = (who or "").strip()
    target = parse_target(who)
    if target is not None:
        keys = guard.block_keys(target.channel, target.address)
        rows = (await db.execute(select(SenderBlock).where(or_(*[
            (SenderBlock.channel == ch) & (SenderBlock.value_hash == h) for ch, h in keys])))).scalars().all()
        if rows:
            details = await details_for(db, [r.id for r in rows])
            return [describe(r, details.get(r.id)) for r in rows]
    items, _more = await list_blocks(db, q=who, limit=20)
    exact = [i for i in items if who.lower() in (i["display"].lower(), i["identity"].lower())]
    if exact:
        return exact
    contact = await contact_by_handle(db, "whatsapp", who)
    if contact is not None and contact.blocked and not items:
        found: list[dict[str, Any]] = []
        handles = list((contact.handles or {}).items())
        for channel, value in [("email", contact.email), ("phone", contact.phone), *handles]:
            block = await guard.is_blocked(db, channel, value) if value else None
            if block is not None and block.id not in [f["id"] for f in found]:
                found.append(describe(block, (await details_for(db, [block.id])).get(block.id)))
        return found
    return items


# =============================================================================== who does the user mean?
@dataclass
class Target:
    channel: str
    address: str
    display: str = ""
    evidence: list[dict[str, str]] = field(default_factory=list)
    contact: bool = False
    sites: list[str] = field(default_factory=list)


_EMAIL = re.compile(r"[\w.+%'-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_NUMBER = r"(?:\+|00)?\(?\d[\d\s().-]{4,24}\d"
#: A number on its own ("the number 555 0100") or written with "+"; digits inside a name ("Sam 2025") are the name.
_PHONE = re.compile(r"^(?:(?:the|this|that|phone|mobile|cell|number|no\.?|caller|sender|spammer|scammer|from|with)"
                    rf"\s+)*(?P<n>{_NUMBER})$|(?P<n>\+\d[\d\s().-]{{4,24}}\d)", re.I)
_DOMAIN = re.compile(r"(?:\*?@)?((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24})", re.I)
_HANDLE = re.compile(r"@([\w.]{2,40})")
_PROFILE = re.compile(r"(?:https?://)?(?:www\.)?(instagram\.com|x\.com|twitter\.com|facebook\.com|t\.me)/@?([\w.]{2,50})",
                      re.I)
_PROFILE_SITE = {"instagram.com": "instagram", "x.com": "x", "twitter.com": "x", "facebook.com": "facebook",
                 "t.me": "telegram"}
#: "this spammer", "him", "that number": the latest sender the guard flagged
_POINTS_BACK = re.compile(r"^(?:(?:block|this|that|the|last|latest|same|another|spam|scam|fake|annoying|stupid|"
                          r"damn)\s+)*(?:this|that|it|him|her|them|they|spammers?|scammers?|senders?|callers?|persons?|people|"
                          r"guys?|girl|woman|man|idiot|number|contact|account|email|e-mail|message|one)?$", re.I)


def parse_target(who: str, platform: str | None = None) -> Target | None:
    """An explicit address, domain, number, profile link or handle (None when it is only a name)."""
    text = (who or "").strip()
    m = _PROFILE.search(text)
    if m:
        site = _PROFILE_SITE[m.group(1).lower()]
        return Target(site, m.group(2), f"@{m.group(2)}", sites=[site] if site in guard.SITE_PLATFORMS else [])
    m = _EMAIL.search(text)
    if m:
        return Target("email", normalize_email(m.group(0)), m.group(0))
    m = _PHONE.search(text)
    if m and guard.phone_key(m.group("n")):
        number = m.group("n").strip()
        channel = platform if platform in guard.PHONE_SITES or platform in ("sms", "signal") else "phone"
        return Target(channel, number, number, sites=[platform] if platform in guard.SITE_PLATFORMS else [])
    if platform and platform not in ("email", "domain", "phone"):
        name = _HANDLE.search(text)
        address = name.group(1) if name else text
        if address and not _POINTS_BACK.fullmatch(address):
            return Target(platform, address, name.group(0) if name else text,
                          sites=[platform] if platform in guard.SITE_PLATFORMS else [])
    m = _DOMAIN.fullmatch(text.lower().removeprefix("https://").removeprefix("http://").rstrip("/"))
    if m:
        return Target("domain", m.group(1).removeprefix("www."), m.group(1).removeprefix("www."))
    return None


async def latest_suspect(db: AsyncSession, platform: str | None = None) -> Target | None:
    """The newest unblocked sender the guard flagged (mail of the last week, or the last chat scan)."""
    index = await block_index(db)
    found: list[tuple[datetime, Target]] = []
    if platform in (None, "email"):
        since = datetime.now(UTC) - timedelta(days=7)
        rows = (await db.execute(select(EmailMessage).where(
            EmailMessage.folder.in_(("inbox", "spam", "quarantine")), EmailMessage.received_at >= since,
            EmailMessage.classification.in_(JUNK_CLASSES)).order_by(EmailMessage.received_at.desc()).limit(30))
        ).scalars().all()
        for r in rows:
            address = normalize_email(r.from_addr)
            if "@" not in address or index.match("email", address):
                continue
            quotes = [] if r.hidden_for_wellbeing else evidence_quotes(r.body, r.subject)
            when = r.received_at if r.received_at.tzinfo else r.received_at.replace(tzinfo=UTC)
            found.append((when, Target("email", address, plain(r.from_addr, 120), quotes,
                                       contact=await contact_by_email(db, address) is not None)))
            break
    for name in guard.SOCIAL_PLATFORMS:
        if platform not in (None, name):
            continue
        scan = await guard.get_social_scan(db, name) or {}
        when = datetime.fromisoformat(scan["at"]) if scan.get("at") else None
        for item in scan.get("items") or []:
            who = str(item.get("contact") or "")
            if item.get("classification") not in JUNK_CLASSES or not when or index.match(name, who):
                continue
            quotes = [] if item.get("hidden") else evidence_quotes(str(item.get("text") or ""))
            found.append((when, Target(name, who, plain(who, 120), quotes, contact=bool(item.get("known_contact")),
                                       sites=[name])))
            break
    return max(found, key=lambda f: f[0])[1] if found else None


async def _seen_on(db: AsyncSession, number: str) -> list[str]:
    """Platforms whose last scan shows a chat with this phone number."""
    key = guard.phone_key(number)
    out = []
    for name in guard.SOCIAL_PLATFORMS:
        items = (await guard.get_social_scan(db, name) or {}).get("items") or []
        if key and any(guard.phone_key(str(i.get("contact") or "")) == key for i in items):
            out.append(name)
    return out


async def resolve_targets(db: AsyncSession, who: str, platform: str | None = None) -> tuple[list[Target], str]:
    """``(targets, problem)`` for "block <who>": an explicit address, the last flagged sender ("this spammer"), a
    contact (all their addresses) or a chat by name. An unclear name is a question back, never a guess."""
    who = re.sub(r"^(?:please\s+)?(?:un)?block\s+", "", (who or "").strip(), flags=re.I).strip(" .!?\"'“”")
    target = parse_target(who, platform)
    if target is not None:
        if target.channel == "phone":
            target.sites = await _seen_on(db, target.address)
        if target.channel == "email":
            target.contact = await contact_by_email(db, target.address) is not None
        elif target.channel not in ("domain", "other"):
            channel = "whatsapp" if target.channel == "phone" else target.channel
            target.contact = await contact_by_handle(db, channel, target.address) is not None
        return [target], ""
    if _POINTS_BACK.fullmatch(who):
        suspect = await latest_suspect(db, platform)
        if suspect is None:
            return [], "I can't tell who you mean: tell me the e-mail address, phone number or chat name."
        return [suspect], ""
    from app.services.productivity import find_contacts

    hits = [c for c in await find_contacts(db, who, limit=6) if (c.name or "").strip()]
    exact = [c for c in hits if c.name.strip().lower() == who.lower()]
    if len(exact) == 1 or (not exact and len(hits) == 1):
        c = (exact or hits)[0]
        targets = [Target("email", c.email, f"{c.name} ({c.email})", contact=True)] if c.email else []
        if c.phone:
            targets.append(Target("phone", c.phone, f"{c.name} ({c.phone})", contact=True,
                                  sites=await _seen_on(db, c.phone)))
        targets += [Target(k, str(v), f"{c.name} ({k}: {v})", contact=True,
                           sites=[k] if k in guard.SITE_PLATFORMS else [])
                    for k, v in (c.handles or {}).items() if v and k in KINDS]
        if platform:
            targets = [t for t in targets if t.channel in (platform, "phone")] or targets
        if targets:
            return targets, ""
        return [], f"{c.name} has no e-mail address, number or handle in your contacts. Add one, or give it to me."
    if hits:
        return [], f"Several contacts match “{plain(who, 60)}”: {', '.join(plain(c.name, 40) for c in hits)}. Who?"
    for name in guard.SOCIAL_PLATFORMS:
        if platform not in (None, name):
            continue
        items = (await guard.get_social_scan(db, name) or {}).get("items") or []
        chats = [i for i in items if str(i.get("contact") or "").strip().lower() == who.lower()]
        if chats:
            quotes = [] if chats[0].get("hidden") else evidence_quotes(str(chats[0].get("text") or ""))
            return [Target(name, chats[0]["contact"], plain(chats[0]["contact"], 120), quotes,
                           contact=bool(chats[0].get("known_contact")), sites=[name])], ""
    return [], (f"I don't know “{plain(who, 60)}”. Give me the e-mail address, the phone number or the handle with "
                "its platform (e.g. “@name on Instagram”).")


async def counts(db: AsyncSession) -> dict[str, int]:
    rows = (await db.execute(select(SenderBlock.channel, func.count()).group_by(SenderBlock.channel))).all()
    return {str(channel): int(n) for channel, n in rows}
