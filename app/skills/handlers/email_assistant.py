"""Built-in skill "email-assistant": draft (AI, in a tone), reply, rewrite, approval-gated send, triage, guard scan,
block senders and teach new scam/manipulation techniques. Sending and blocking always end in an approval dialog."""

from __future__ import annotations

from typing import Any

import regex as re

from app.db.session import get_sessionmaker
from app.models.productivity import EmailMessage
from app.services import guard
from app.services import mail as mail_svc
from app.services.realtime import sync
from app.skills import routing
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext, user_text

#: What stands in "to" when nobody was named: a plan has to put something there
_NOBODY = re.compile(
    r"\W*(?:(?:the|your|an?|any)\s+)?(?:unknown|unspecified|n/?a|none|null|nobody|no\s?one|someone|somebody|anyone|tbd|"
    r"to\s+be\s+\w+|recipients?|receiver|addressee|person|people|contact|name|e-?mail|him|her|them)"
    r"(?:['’]s)?(?:[\s_-]+(?:names?|e-?mail|address(?:es)?|unknown|here))*\W*", re.I)
#: An address nobody has. It counts only when the user wrote it.
_MADE_UP = re.compile(r".*@(?:[\w-]+\.)*(?:example|your[\w-]*|domain|company|test|placeholder)\.\w+>?\s*"
                      r"|.*\b(?:recipient|someone|your[\w.]*|unknown|placeholder)@.*", re.I)


_ADDRESS = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
_TO_NAME = re.compile(r"\bto\s+(?P<who>(?:my\s+)?\p{L}[\p{L}\p{M}.'’ -]{1,60}?)\s*"
                      r"(?=[.!?,]|\b(?:please|now|today|and)\b|$)", re.I)


def _said(ctx: ToolContext) -> str:
    """The user's message this call answers; "" for a scheduled one (its exact e-mail was approved before)."""
    extra = ctx.extra if isinstance(ctx.extra, dict) else {}
    return "" if extra.get("scheduled_task_id") else str(extra.get("user_text") or "")


async def _said_recipient(ctx: ToolContext) -> str:
    """Who the user named in this message. The plan left it out: "send it to anna@..." ended with "no recipient yet"
    (live, 2026-12-20). A name counts when it is a contact with an address."""
    addresses = list(dict.fromkeys(_ADDRESS.findall(_said(ctx))))
    if addresses:
        return ", ".join(addresses)
    for m in reversed(list(_TO_NAME.finditer(_said(ctx)))):
        people, unknown = await resolve_recipients(m.group("who"))
        if people and not unknown:
            return people
    return ""


#: "Change e-mail draft 44 “Meeting on Friday” to be more formal": the request names the draft, the rest says how
_CHANGE_OF_DRAFT = re.compile(
    r"^\W*(?:please\s+)?(?:change|make|rewrite|reword|edit|update|adjust|revise|improve)\s+"
    r"(?:(?:the|my|this|that|it)\s+)?(?:e-?mail\s+)?(?:draft\s+)?(?:\d+\b\s*)?(?:[“\"][^”\"\n]{0,200}[”\"]\s*)?(?:to\s+)?",
    re.I)


def _asked_change(ctx: ToolContext) -> str:
    """How the user wants the draft changed, in their own words ("be more formal and suggest Tuesday instead"), when
    the plan left it out: the step failed with "Say what to change" and the answer showed a text it had made up
    (live, 2026-12-21). "" when the message asks for no change."""
    said = " ".join(_said(ctx).split())
    m = _CHANGE_OF_DRAFT.match(said)
    return said[m.end():].strip(" .!?")[:1000] if m is not None else ""


def _send_unasked(ctx: ToolContext) -> bool:
    """Did the user's message ask for nothing like sending (the skill's ``when_asked`` words for email.send)? A
    scheduled run has no message: its exact e-mail was approved when it was scheduled."""
    said = _said(ctx)
    return bool(said) and "email.send" in routing.unasked({"email.send"}, said)


def _named(ctx: ToolContext, to: str) -> str:
    """Who the user named: without a placeholder ("unknown", "Recipient") or an address the model made up."""
    said = _said(ctx).lower()
    out = []
    for part in (p.strip() for p in (to or "").replace(";", ",").split(",")):
        address = part.rsplit("<", 1)[-1].strip(" >").lower()
        if part and not _NOBODY.fullmatch(part) and not (said and _MADE_UP.fullmatch(part) and address not in said):
            out.append(part)
    return ", ".join(out)


async def resolve_recipients(to: str) -> tuple[str, list[str]]:
    """'Priya, bob@example.org' -> ('Priya Sharma <priya@example.org>, bob@example.org', unknown_names)."""
    from app.services.productivity import find_contacts

    parts = [p.strip() for p in (to or "").replace(";", ",").split(",") if p.strip()]
    resolved: list[str] = []
    unknown: list[str] = []
    async with get_sessionmaker()() as db:
        for part in parts:
            if "@" in part:
                resolved.append(part)
                continue
            hits = [c for c in await find_contacts(db, part, limit=5) if c.email]
            exact = [c for c in hits if (c.name or "").strip().lower() == part.lower()]
            pick = exact[0] if exact else (hits[0] if len(hits) == 1 else None)
            if pick is None:
                unknown.append(part)
            else:
                resolved.append(f"{pick.name} <{pick.email}>")
        await db.commit()
    return ", ".join(resolved), unknown


async def draft(ctx: ToolContext, *, to: str = "", subject: str = "", intent: str = "", tone: str = "friendly",
                reply_to_id: int | None = None, effort: str = "low") -> dict[str, Any]:
    """Create a draft and let the AI write it. Nothing is sent. Recipients may be contact names. Nobody named, or no
    address known: the e-mail is written all the same and gets its recipient later ("write a polite e-mail declining
    a meeting" ended with "No e-mail address known for unknown" and no text; live, 2026-12-20)."""
    if len((intent or "").strip()) < 3:
        return {"ok": False, "error": "Say what the e-mail should say (intent)."}
    unknown: list[str] = []
    if to and not reply_to_id:
        to, unknown = await resolve_recipients(_named(ctx, to))
    try:
        async with get_sessionmaker()() as db:
            row = await mail_svc.create_draft(db, to=to, subject=subject, reply_to_id=reply_to_id)
            await db.commit()
            draft_id = row.id
    except mail_svc.MailError as exc:
        return {"ok": False, "error": str(exc)}
    await ctx.say("Writing the e-mail draft")
    try:
        result = await mail_svc.ai_compose(draft_id, intent=intent, tone=tone, mode="draft", effort=effort,
                                           log=ctx.say, people=", ".join(unknown), asked=_said(ctx))
    except Exception as exc:  # noqa: BLE001 - LLM down / invalid JSON: the empty draft stays for the user
        return {"ok": False, "draft_id": draft_id, "error": f"The AI could not write the draft: {exc}"[:400],
                "artifacts": [{"type": "link", "url": f"/mail?folder=drafts&id={draft_id}", "title": "Open draft"}]}
    return _written(result, to, unknown, reply=bool(reply_to_id))


def _written(result: dict[str, Any], to: str, unknown: list[str], *, reply: bool = False) -> dict[str, Any]:
    """What the planner gets of a draft. Its name is the subject the app wrote; the subject of a reply is somebody
    else's words and stays out of the planner's prompt (app/services/follow_up.py)."""
    draft_id, subject = int(result["draft_id"]), str(result.get("subject") or "")
    said = "The e-mail is written and saved in Drafts. It is not sent."
    if unknown:
        said += f" No e-mail address is known for {', '.join(unknown)}."
    if to or reply:
        after = "Call email.send(draft_id) to ask the user to approve sending."
    else:
        said += " It has no recipient yet: who should get it?"
        after = "email.send(draft_id, to) when the user says who gets it: a name from Contacts or an address."
    return {**result, "sent": False, **({"unknown_recipients": unknown} if unknown else {}),
            "draft": {"id": draft_id, "title": "a reply" if reply else subject}, "message": said, "next": after,
            "artifacts": [{"type": "link", "url": f"/mail?folder=drafts&id={draft_id}",
                           "title": f"Draft: {subject or 'e-mail'}"}]}


async def change(ctx: ToolContext, draft_id: int, *, to: str = "", subject: str = "", instruction: str = "",
                 effort: str = "low") -> dict[str, Any]:
    """Change a draft: who gets it, its subject, or its text (written again with ``instruction``)."""
    people, unknown = await resolve_recipients(_named(ctx, to))
    if unknown:
        return {"ok": False, "retryable": False, "unknown_recipients": unknown,
                "error": f"No e-mail address known for {', '.join(unknown)} - say the address or add it in Contacts."}
    if not (people or subject.strip() or instruction.strip()):
        instruction = _asked_change(ctx)
    if not (people or subject.strip() or instruction.strip()):
        return {"ok": False, "retryable": False,
                "error": "Say what to change: who gets it, the subject or how the text should be."}
    try:
        async with get_sessionmaker()() as db:
            row = await db.get(EmailMessage, int(draft_id))
            if row is None or row.folder not in ("drafts", "outbox"):
                return {"ok": False, "retryable": False, "error": f"There is no draft {draft_id}."}
            await mail_svc.update_draft(db, row, to=people or None, subject=subject.strip() or None)
            data, reply = mail_svc.email_dict(row, full=True), bool(row.thread_id)
            await db.commit()
    except mail_svc.MailError as exc:
        return {"ok": False, "retryable": False, "error": str(exc)}
    await sync(ctx.user_id, "email", "update", int(draft_id), data)
    result = {"ok": True, "draft_id": int(draft_id), "subject": data["subject"], "body": data.get("body", "")}
    if instruction.strip():
        await ctx.say("Rewriting the draft")
        try:
            result = await mail_svc.ai_compose(int(draft_id), intent=instruction, tone=None, mode="rewrite",
                                               effort=effort, log=ctx.say)
        except Exception as exc:  # noqa: BLE001 - LLM down / invalid JSON: the draft stays as it was
            return {"ok": False, "error": f"The AI could not rewrite the draft: {exc}"[:400]}
        if subject.strip():  # the user's own subject, not the model's
            async with get_sessionmaker()() as db:
                await mail_svc.update_draft(db, await db.get(EmailMessage, int(draft_id)), subject=subject)
                await db.commit()
            result["subject"] = subject.strip()
    return _written(result, data.get("to") or people, [], reply=reply)


async def send(ctx: ToolContext, draft_id: int, to: str = "") -> dict[str, Any]:
    """Request approval for sending (kind mail.send). ``to`` is for a draft without a recipient."""
    try:
        people, unknown = await resolve_recipients(_named(ctx, to))
        if unknown:
            return {"ok": False, "retryable": False, "unknown_recipients": unknown,
                    "error": f"No e-mail address known for {', '.join(unknown)} - say the address or add it in "
                             "Contacts."}
        async with get_sessionmaker()() as db:
            row = await db.get(EmailMessage, int(draft_id))
            if row is None:
                return {"ok": False, "error": f"draft {draft_id} not found"}
            if not people and not (row.to_addrs or "").strip():
                people = await _said_recipient(ctx)
            if people:
                await mail_svc.update_draft(db, row, to=people)
            if not (row.to_addrs or "").strip():
                return {"ok": False, "retryable": False,
                        "error": "The e-mail has no recipient yet: say who gets it, by name or address."}
            appr = await mail_svc.request_send(db, row, chat_id=ctx.chat_id, skill=ctx.skill or "email-assistant")
    except mail_svc.MailError as exc:
        return {"ok": False, "limit": isinstance(exc, mail_svc.MailLimit), "error": str(exc)}
    return {"ok": True, "sent": False, "status": "awaiting_approval", "approval_id": appr.id,
            "smtp_configured": mail_svc.smtp_configured(),
            "message": "The user sees the full e-mail in an approval dialog; it is sent only after approval."}


async def triage(ctx: ToolContext, limit: int = 20) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        out = await mail_svc.triage(db, limit)
        await db.commit()
    return out


async def scan_inbox(ctx: ToolContext, limit: int = 50) -> dict[str, Any]:
    polled: dict[str, Any] = {"ok": False, "configured": False}
    if mail_svc.imap_configured():
        await ctx.say("Checking for new e-mail")
        polled = await mail_svc.poll_once()
    await ctx.say("Re-checking recent e-mail with the guard")
    result = await mail_svc.rescan(limit)
    return {**result, "poll": polled, "note": "Detection is heuristic; nothing is blocked or deleted without approval."}


@skill_handler("email-assistant")
async def run(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """actions: draft(to, subject?, intent, tone?) | reply(email_id, intent, tone?) | rewrite(draft_id, tone,
    instruction?) | send(draft_id) | triage(limit?) | scan(limit?) | block(address, reason?) | teach(text)"""
    action = str(args.get("action") or args.get("task") or "draft").lower()
    if action == "draft":
        result = await draft(ctx, to=str(args.get("to") or ""), subject=str(args.get("subject") or ""),
                             intent=str(args.get("intent") or args.get("request") or ""),
                             tone=str(args.get("tone") or "friendly"))
        if result.get("ok") and args.get("send") and not _send_unasked(ctx):  # "send right after drafting"
            sent = await send(ctx, int(result["draft_id"]))
            result = {**result, **{k: v for k, v in sent.items() if k in ("approval_id", "status", "message",
                                                                         "smtp_configured", "error")}}
            result["ok"] = bool(sent.get("ok"))
        return result
    if action == "reply":
        if not args.get("email_id"):
            return {"ok": False, "error": "email_id is required to reply"}
        return await draft(ctx, intent=str(args.get("intent") or ""), tone=str(args.get("tone") or "friendly"),
                           reply_to_id=int(args["email_id"]))
    if action == "rewrite":
        try:
            return await mail_svc.ai_compose(int(args.get("draft_id") or 0), intent=str(args.get("instruction") or ""),
                                             tone=str(args.get("tone") or "friendly"), mode="rewrite", log=ctx.say)
        except Exception as exc:  # noqa: BLE001 - reported to the planner
            return {"ok": False, "error": str(exc)[:400]}
    if action == "send":
        return await send(ctx, int(args.get("draft_id") or 0))
    if action == "triage":
        return await triage(ctx, int(args.get("limit") or 20))
    if action == "scan":
        return await scan_inbox(ctx, int(args.get("limit") or 50))
    if action == "block":
        try:
            appr = await guard.request_block([{"channel": "email", "address": str(args.get("address") or ""),
                                               "reason": str(args.get("reason") or ""), "source": "chat"}],
                                             chat_id=ctx.chat_id, skill="email-assistant", request=user_text(ctx))
        except guard.GuardError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "blocked": False, "status": "awaiting_approval", "approval_id": appr.id}
    if action == "teach":
        parsed = guard.parse_teach(str(args.get("text") or "")) or {}
        try:
            return await guard.teach(domain=str(args.get("domain") or parsed.get("domain") or "scam"),
                                     description=str(args.get("description") or parsed.get("description")
                                                     or args.get("text") or ""), ctx=ctx)
        except guard.GuardError as exc:
            return {"ok": False, "error": str(exc)}
    return {"ok": False, "error": f"unknown action '{action}'"}
