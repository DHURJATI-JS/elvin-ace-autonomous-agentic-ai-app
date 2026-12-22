"""Mail + guard: the /mail page and its JSON APIs (folders, threads, drafts, AI drafting, approval-based sending,
blocking, wellbeing quarantine, teaching new techniques, social-media guard)."""

from __future__ import annotations

import importlib
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from app.core.guards import page, page_args, spam_guard
from app.core.limits import LIMITS
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.productivity import EmailMessage, SenderBlock
from app.services import approvals as approvals_svc
from app.services import guard, people
from app.services import mail as mail_svc
from app.services.notifications import audit
from app.services.queue import enqueue
from app.services.realtime import sync

router = APIRouter(tags=["mail"])
ROUTER_ORDER = 61
NAV = [{"label": "Mail", "href": "/mail", "icon": "mail", "order": 50, "group": "Life"}]


def _err(exc: Exception) -> HTTPException:
    if isinstance(exc, mail_svc.MailLimit):
        return HTTPException(429, str(exc))
    return HTTPException(400, str(exc))


def _social() -> Any:
    try:
        return importlib.import_module("app.skills.handlers.social_guard")
    except ImportError as exc:  # pragma: no cover - the module ships with the app
        raise HTTPException(503, f"social guard unavailable: {exc}") from exc


async def _row(db: Any, email_id: int) -> EmailMessage:
    row = await db.get(EmailMessage, email_id)
    if row is None:
        raise HTTPException(404, "e-mail not found")
    return row


# =============================================================================== page + status
@router.get("/mail", response_class=HTMLResponse, name="mail_page")
async def mail_page(user: CurrentUser) -> Response:
    return render("mail/index.html", {"title": "Mail", "folders": mail_svc.FOLDERS, "classes": guard.CLASSES,
                                      "tones": mail_svc.TONES, "status": mail_svc.status(), "limits": LIMITS})


@router.get("/api/mail/status")
async def api_status(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    body = mail_svc.status()
    body["counts"] = await mail_svc.folder_counts(db)
    body["blocked_senders"] = int((await db.execute(select(func.count()).select_from(SenderBlock))).scalar_one())
    sens = await guard.sensitivities(db)
    body["wellbeing"] = {"active": bool(sens), "sensitivities": sens}
    return body


# =============================================================================== messages
class MessagePatch(BaseModel):
    read: bool | None = None
    flagged: bool | None = None
    folder: str | None = Field(default=None, max_length=16)


@router.get("/api/mail/messages")
async def api_messages(user: CurrentUser, db: DbSession, folder: str = "inbox", q: str = "", classification: str = "",
                       unread: bool | None = None, offset: int = 0, limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    try:
        items, more = await mail_svc.list_messages(db, folder=folder, q=q, classification=classification,
                                                   unread=unread, offset=off, limit=lim)
    except mail_svc.MailError as exc:
        raise _err(exc) from exc
    return page(items, off, lim, more)


@router.get("/api/mail/messages/{email_id}")
async def api_message(email_id: int, user: CurrentUser, db: DbSession, reveal: bool = False) -> dict[str, Any]:
    row = await _row(db, email_id)
    shown = not row.hidden_for_wellbeing or reveal
    changed = False
    if shown and not row.read:
        row.read = True
        changed = True
    data = mail_svc.email_dict(row, full=True, reveal=reveal)
    if row.folder == "outbox":
        data["send_state"] = (await mail_svc.send_states(db, [row.id])).get(row.id)
    data["thread_size"] = int((await db.execute(select(func.count()).select_from(EmailMessage).where(
        EmailMessage.thread_id == row.thread_id, or_(EmailMessage.folder != "blocked", EmailMessage.id == row.id))))
        .scalar_one()) if row.thread_id else 1
    await db.commit()
    if changed:
        await sync(user.id, "email", "update", row.id, {"id": row.id, "read": True})
    return data


@router.patch("/api/mail/messages/{email_id}")
async def api_patch_message(email_id: int, body: MessagePatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await _row(db, email_id)
    if body.read is not None:
        row.read = body.read
    if body.flagged is not None:
        row.flagged = body.flagged
    if body.folder is not None and body.folder != row.folder:
        if body.folder not in mail_svc.USER_MOVE_TARGETS or row.folder in ("sent", "drafts", "outbox"):
            raise HTTPException(400, f"Cannot move this e-mail to '{body.folder}'.")
        if body.folder == "inbox":
            row.hidden_for_wellbeing = False
        row.folder = body.folder
    await db.commit()
    data = mail_svc.email_dict(row)
    await sync(user.id, "email", "update", row.id, data)
    return data


@router.post("/api/mail/messages/{email_id}/restore")
async def api_restore(email_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Quarantine / spam / blocked / trash -> inbox (the quarantine is always reversible)."""
    row = await _row(db, email_id)
    if row.folder not in ("quarantine", "spam", "blocked", "trash"):
        raise HTTPException(400, "Only quarantined, spam, blocked or trashed e-mails can be restored.")
    row.folder = "inbox"
    row.hidden_for_wellbeing = False
    await db.commit()
    data = mail_svc.email_dict(row)
    await sync(user.id, "email", "update", row.id, data)
    return data


@router.delete("/api/mail/messages/{email_id}")
async def api_delete_message(email_id: int, user: CurrentUser, db: DbSession,
                             permanent: bool = False) -> dict[str, Any]:
    """Move to the trash, or delete permanently (drafts / trash). The UI confirms in a dialog first."""
    row = await _row(db, email_id)
    if permanent or row.folder in ("trash", "drafts", "outbox"):
        await db.delete(row)
        await db.commit()
        await sync(user.id, "email", "delete", email_id)
        return {"ok": True, "deleted": True}
    if row.folder == "sent":
        raise HTTPException(400, "Sent e-mails are kept; delete them permanently if you really want to.")
    row.folder = "trash"
    await db.commit()
    await sync(user.id, "email", "update", row.id, {"id": row.id, "folder": "trash"})
    return {"ok": True, "deleted": False, "folder": "trash"}


@router.get("/api/mail/thread")
async def api_thread(user: CurrentUser, db: DbSession, id: str = "") -> dict[str, Any]:
    if not id or len(id) > 300:
        raise HTTPException(400, "thread id required")
    everything = await mail_svc.thread_messages(db, id, include_blocked=True)
    rows = [r for r in everything if r.folder != "blocked"]
    if not rows:  # opened from the Blocked folder: the whole conversation is theirs
        rows = everything
    return {"items": [mail_svc.email_dict(r, full=True) for r in rows], "thread_id": id,
            "from_blocked": len(everything) - len(rows)}


@router.post("/api/mail/messages/{email_id}/reclassify")
async def api_reclassify(email_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await _row(db, email_id)
    await db.commit()  # classification may commit elsewhere: start the write below on a fresh snapshot
    v = await guard.classify(None, text=row.body, subject=row.subject, sender=row.from_addr)
    keep_ai = [r for r in (row.reasons or []) if str(r).startswith(("AI review", "Hidden for your wellbeing"))]
    row.classification = v.classification
    row.risk_score = v.risk_score
    row.reasons = (keep_ai + list(v.reasons))[:20]
    await db.commit()
    data = mail_svc.email_dict(row)
    await sync(user.id, "email", "update", row.id, data)
    return {**data, "verdict": v.as_dict()}


class RescanBody(BaseModel):
    limit: int = Field(default=50, ge=1, le=200)


@router.post("/api/mail/rescan")
async def api_rescan(body: RescanBody, user: CurrentUser) -> dict[str, Any]:
    return await mail_svc.rescan(body.limit)


@router.post("/api/mail/poll")
async def api_poll(request: Request, user: CurrentUser) -> dict[str, Any]:
    if not mail_svc.imap_configured():
        raise HTTPException(400, "IMAP is not configured - add IMAP_HOST, IMAP_USER and IMAP_PASSWORD to .env.")
    job_id = await enqueue("mail.poll", {}, title="Check e-mail", lane="background", user_id=user.id,
                           enforce_limit=False, idempotency_key=request.headers.get("x-idempotency-key") or None)
    return {"ok": True, "job_id": job_id}


# =============================================================================== drafts
class DraftBody(BaseModel):
    to: str = Field(default="", max_length=5000)
    subject: str = Field(default="", max_length=mail_svc.SUBJECT_MAX)
    body: str = Field(default="", max_length=mail_svc.BODY_MAX)
    reply_to_id: int | None = None


class DraftPatch(BaseModel):
    to: str | None = Field(default=None, max_length=5000)
    subject: str | None = Field(default=None, max_length=mail_svc.SUBJECT_MAX)
    body: str | None = Field(default=None, max_length=mail_svc.BODY_MAX)


class AiDraftBody(BaseModel):
    draft_id: int | None = None
    to: str = Field(default="", max_length=5000)
    subject: str = Field(default="", max_length=mail_svc.SUBJECT_MAX)
    intent: str = Field(min_length=3, max_length=2000)
    tone: str = Field(default="friendly", max_length=20)
    reply_to_id: int | None = None
    effort: str = Field(default="low", pattern="^(low|medium|high|max)$")


class RewriteBody(BaseModel):
    tone: str = Field(default="friendly", max_length=20)
    instruction: str = Field(default="", max_length=1000)


@router.post("/api/mail/drafts")
async def api_create_draft(body: DraftBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        row = await mail_svc.create_draft(db, to=body.to, subject=body.subject, body=body.body,
                                          reply_to_id=body.reply_to_id)
    except mail_svc.MailError as exc:
        raise _err(exc) from exc
    await db.commit()
    data = mail_svc.email_dict(row, full=True)
    await sync(user.id, "email", "create", row.id, mail_svc.email_dict(row))
    return data


@router.patch("/api/mail/drafts/{email_id}")
async def api_patch_draft(email_id: int, body: DraftPatch, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await _row(db, email_id)
    try:
        await mail_svc.update_draft(db, row, to=body.to, subject=body.subject, body=body.body)
    except mail_svc.MailError as exc:
        raise _err(exc) from exc
    await db.commit()
    data = mail_svc.email_dict(row, full=True)
    await sync(user.id, "email", "update", row.id, mail_svc.email_dict(row))
    return data


@router.post("/api/mail/drafts/{email_id}/send")
async def api_send_draft(email_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Never sends directly: creates the approval (kind mail.send) shown on every device."""
    row = await _row(db, email_id)
    try:
        appr = await mail_svc.request_send(db, row)
    except mail_svc.MailError as exc:
        raise _err(exc) from exc
    return {"ok": True, "status": "awaiting_approval", "approval": approvals_svc.serialize(appr)}


@router.post("/api/mail/drafts/ai")
async def api_ai_draft(body: AiDraftBody, request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    await spam_guard(user.id, f"mail-ai:{body.intent}")
    try:
        if body.draft_id:
            row = await _row(db, body.draft_id)
            if row.folder not in ("drafts", "outbox"):
                raise HTTPException(400, "Only drafts can be written by the AI.")
            if body.to:
                await mail_svc.update_draft(db, row, to=body.to)
        else:
            row = await mail_svc.create_draft(db, to=body.to, subject=body.subject, reply_to_id=body.reply_to_id)
    except mail_svc.MailError as exc:
        raise _err(exc) from exc
    await db.commit()
    await sync(user.id, "email", "create", row.id, mail_svc.email_dict(row))
    job_id = await enqueue("mail.ai_draft", {"draft_id": row.id, "intent": body.intent, "tone": body.tone,
                                             "mode": "draft", "effort": body.effort},
                           title="AI e-mail draft", user_id=user.id,
                           idempotency_key=request.headers.get("x-idempotency-key") or None)
    return {"ok": True, "draft_id": row.id, "job_id": job_id}


@router.post("/api/mail/drafts/{email_id}/rewrite")
async def api_rewrite(email_id: int, body: RewriteBody, request: Request, user: CurrentUser,
                      db: DbSession) -> dict[str, Any]:
    row = await _row(db, email_id)
    if row.folder not in ("drafts", "outbox"):
        raise HTTPException(400, "Only drafts can be rewritten.")
    if not (row.body or "").strip():
        raise HTTPException(400, "The draft is empty - use 'Write with AI' first.")
    await spam_guard(user.id, f"mail-rewrite:{email_id}:{body.tone}:{body.instruction}")
    job_id = await enqueue("mail.ai_draft", {"draft_id": row.id, "intent": body.instruction, "tone": body.tone,
                                             "mode": "rewrite"}, title=f"Rewrite e-mail ({body.tone})",
                           user_id=user.id, idempotency_key=request.headers.get("x-idempotency-key") or None)
    return {"ok": True, "draft_id": row.id, "job_id": job_id}


# =============================================================================== guard: block / teach / quarantine
class BlockBody(BaseModel):
    reason: str = Field(default="", max_length=300)
    delete_messages: bool = False


class ManualBlock(BaseModel):
    channel: str = Field(default="email", max_length=16)
    address: str = Field(min_length=1, max_length=320)
    reason: str = Field(default="", max_length=300)
    platform: bool = False  # also press the site's own Block (a phone number: on WhatsApp)


class SiteBlock(BaseModel):
    platform: str = Field(max_length=16)


class BlockPrefs(BaseModel):
    auto_block: bool | None = None
    suggest: bool | None = None


class TeachBody(BaseModel):
    domain: str = Field(default="manipulation", max_length=32)
    description: str = Field(min_length=8, max_length=4000)
    title: str | None = Field(default=None, max_length=200)
    examples: list[str] = Field(default_factory=list, max_length=10)
    phrases: list[str] = Field(default_factory=list, max_length=50)
    email_id: int | None = None


@router.post("/api/mail/messages/{email_id}/block")
async def api_block_sender(email_id: int, body: BlockBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await _row(db, email_id)
    address = mail_svc.normalize_email(row.from_addr)
    ids = [row.id] if body.delete_messages else []
    if body.delete_messages:
        others = (await db.execute(select(EmailMessage.id).where(
            EmailMessage.sender_hash == row.sender_hash, EmailMessage.folder.not_in(("sent", "drafts", "outbox")))
            .limit(500))).scalars().all() if row.sender_hash else []
        ids = sorted({*ids, *others})
    quotes = [] if row.hidden_for_wellbeing or row.classification not in people.JUNK_CLASSES \
        else people.evidence_quotes(row.body, row.subject)
    reason = body.reason or (f"{row.classification} e-mail" if row.classification in people.JUNK_CLASSES else "")
    await db.commit()
    try:
        appr = await guard.request_block([{"channel": "email", "address": address, "display": row.from_addr or address,
                                           "reason": reason, "evidence": quotes, "source": "mail"}],
                                         delete_email_ids=ids)
    except guard.GuardError as exc:
        raise HTTPException(429 if "limit" in str(exc).lower() else 400, str(exc)) from exc
    return {"ok": True, "status": "awaiting_approval", "approval": approvals_svc.serialize(appr)}


@router.post("/api/mail/blocks")
async def api_manual_block(body: ManualBlock, user: CurrentUser) -> dict[str, Any]:
    sites = ["whatsapp"] if body.platform and body.channel == "phone" else []
    try:
        appr = await guard.request_block([{"channel": body.channel, "address": body.address, "reason": body.reason,
                                           "platform": body.platform, "sites": sites}], reason=body.reason)
    except guard.GuardError as exc:
        raise HTTPException(429 if "limit" in str(exc).lower() else 400, str(exc)) from exc
    return {"ok": True, "status": "awaiting_approval", "approval": approvals_svc.serialize(appr)}


@router.get("/api/mail/blocks")
async def api_blocks(user: CurrentUser, db: DbSession, channel: str = "", q: str = "", offset: int = 0,
                     limit: int = 30) -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    items, more = await people.list_blocks(db, channel=channel[:16], q=q[:200], offset=off, limit=lim)
    body = page(items, off, lim, more)
    body["today"] = await guard.blocks_today(db)
    body["limit_per_day"] = LIMITS["blocks_per_day"]
    return body


@router.post("/api/mail/blocks/{block_id}/site")
async def api_block_on_site(block_id: int, body: SiteBlock, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Ask to press the site's own Block for someone who is on the list (again, e.g. after logging in there)."""
    block = await db.get(SenderBlock, block_id)
    if block is None:
        raise HTTPException(404, "block not found")
    info = people.describe(block, (await people.details_for(db, [block_id])).get(block_id))
    await db.commit()
    if body.platform not in info["site_options"]:
        raise HTTPException(400, f"Elvin cannot block this {info['kind'].lower()} there.")
    try:
        appr = await guard.request_block([{"channel": block.channel, "address": info["identity"],
                                           "display": block.display, "reason": block.reason, "sites": [body.platform]}])
    except guard.GuardError as exc:
        raise HTTPException(429 if "limit" in str(exc).lower() else 400, str(exc)) from exc
    return {"ok": True, "status": "awaiting_approval", "approval": approvals_svc.serialize(appr)}


@router.get("/api/guard/settings")
async def api_block_prefs(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return {**await people.get_prefs(db), "kinds": people.KINDS, "counts": await people.counts(db),
            "today": await guard.blocks_today(db), "limit_per_day": LIMITS["blocks_per_day"],
            "cards_per_day": people.cards_per_day()}


@router.put("/api/guard/settings")
async def api_set_block_prefs(body: BlockPrefs, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    prefs = await people.set_prefs(db, auto_block=body.auto_block, suggest=body.suggest)
    await audit("guard.settings", "", prefs, actor="user", db=db)
    await db.commit()
    await sync(user.id, "guard_settings", "update", None, prefs)
    return prefs


@router.delete("/api/mail/blocks/{block_id}")
async def api_unblock(block_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    block = await db.get(SenderBlock, block_id)
    if block is None:
        raise HTTPException(404, "block not found")
    info = await guard.unblock(db, block)
    await db.commit()
    await sync(user.id, "sender_block", "delete", block_id, info)
    await sync(user.id, "email", "bulk", None, {"reason": "unblock"})
    return {"ok": True, **info}


@router.post("/api/mail/quarantine/cleanup")
async def api_quarantine_cleanup(user: CurrentUser) -> dict[str, Any]:
    appr = await guard.quarantine_batch(force=True)
    if appr is None:
        return {"ok": True, "status": "nothing_to_do"}
    return {"ok": True, "status": "awaiting_approval", "approval": approvals_svc.serialize(appr)}


@router.post("/api/mail/teach")
async def api_teach(body: TeachBody, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    examples = list(body.examples)
    source_ref = None
    if body.email_id:
        row = await _row(db, body.email_id)
        if row.body and not row.hidden_for_wellbeing:
            examples.append(row.body[:1000])
        source_ref = f"email:{row.id}"
    await db.commit()
    try:
        result = await guard.teach(domain=body.domain, description=body.description, title=body.title,
                                   examples=examples, phrases=body.phrases, source_ref=source_ref)
    except guard.GuardError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # the knowledge tool reports its own validation problems
        raise HTTPException(400, f"Could not save the technique: {exc}") from exc
    return result


class TeachParse(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


@router.post("/api/mail/teach/parse")
async def api_teach_parse(body: TeachParse, user: CurrentUser) -> dict[str, Any]:
    """'This is a new manipulation technique: …' -> {domain, description} (to prefill the teach form)."""
    parsed = guard.parse_teach(body.text)
    return {"ok": parsed is not None, **(parsed or {})}


# =============================================================================== social guard
class SocialSend(BaseModel):
    contact: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=4000)


@router.get("/api/guard/social")
async def api_social(user: CurrentUser, db: DbSession, reveal: str = "") -> dict[str, Any]:
    """Last scan per platform. Text hidden for the user's wellbeing is only returned for ``reveal=<item id>``."""
    social = _social()
    out: dict[str, Any] = {"tools": social.tool_status(), "platforms": {}}
    for platform in guard.SOCIAL_PLATFORMS:
        scan = dict(await guard.get_social_scan(db, platform) or {})
        shown, scan["from_blocked"] = await people.visible_chats(db, platform, scan.get("items") or [])
        scan["items"] = [social.public_item(i, reveal=bool(reveal) and i.get("id") == reveal) for i in shown]
        scan.pop("asked", None)
        out["platforms"][platform] = {"session": await guard.social_session(db, platform), "scan": scan}
    return out


@router.post("/api/guard/social/{platform}/scan")
async def api_social_scan(platform: str, request: Request, user: CurrentUser) -> dict[str, Any]:
    if platform not in guard.SOCIAL_PLATFORMS:
        raise HTTPException(404, "unknown platform")
    social = _social()
    ok, why = social.tools_ready()
    if not ok:
        raise HTTPException(503, why)
    job_id = await enqueue("social.scan", {"platform": platform}, title=f"Scan {platform.title()} chats",
                           user_id=user.id, idempotency_key=request.headers.get("x-idempotency-key") or None)
    return {"ok": True, "job_id": job_id}


@router.post("/api/guard/social/{platform}/send")
async def api_social_send(platform: str, body: SocialSend, user: CurrentUser) -> dict[str, Any]:
    if platform not in guard.SOCIAL_PLATFORMS:
        raise HTTPException(404, "unknown platform")
    social = _social()
    result = await social.request_send(platform, body.contact, body.text)
    if not result.get("ok"):
        raise HTTPException(429 if result.get("limit") else 400, result.get("error") or "refused")
    return result
