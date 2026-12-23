"""The Elvin Ace agent: one chat turn = one queued job ("chat.turn").

Flow: understand -> recall (memories, scope mood, lessons, relevant skills, chat summary) -> decide
(direct answer vs. plan with skills/tools) -> act (tools, approvals for risky steps) -> answer (streamed to every
device) -> learn (profile signals, task patterns, errors, rolling summary).
Progress is written to the terminal at every step so the user always sees what is happening; when the reply ends
(answered directly, by the planner, stopped or failed) a compact copy of those steps is kept in ``meta.steps``.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from collections.abc import Sequence
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm.exc import StaleDataError

from app.core.limits import plan_steps_for
from app.db.session import get_sessionmaker
from app.models.chat import Chat, Message
from app.models.jobs import Job
from app.services import api_scope, chat_pictures, closing_offer, given_text, openers, vectors, web_sources
from app.services import memory as memory_svc
from app.services.bg import spawn
from app.services.browser import page_context
from app.services.chat_service import (
    OPEN_STATES,
    SMALL_TALK_PROMPT,
    SYSTEM_PROMPT,
    is_small_talk,
    message_dict,
    recent_messages,
    steps_of_jobs,
    suggest_follow_up,
)
from app.services.llm_router import LLMResult, LLMUnavailable, StreamBroken, get_router
from app.services.queue import JobContext, job_handler, register_finalizer
from app.services.realtime import sync

logger = logging.getLogger(__name__)

SUMMARY_TRIGGER_RATIO = 0.55  # summarise when the unsummarised history uses > 55% of the prompt budget
#: Pictures per prompt over the whole history (newest first; each message gives at most 4).
PROMPT_PICTURES_MAX = 8
#: The streaming reply is saved this often (a device that opens the chat mid-answer loads it, then follows deltas).
PERSIST_EVERY_S = 1.0


async def _persist(message_id: int, text: str, *, status: str | None = None,
                   meta: dict[str, Any] | None = None) -> None:
    async with get_sessionmaker()() as db:
        msg = await db.get(Message, message_id)
        if msg is None:
            return
        msg.content = text
        if status:
            msg.status = status
        if meta:
            msg.meta = {**(msg.meta or {}), **meta}
        await db.commit()


async def steps_so_far(job_id: str | None) -> list[dict[str, str]]:
    """The newest lines of a job's steps timeline (``[{level, text}]``); empty when unknown or unreadable."""
    if not job_id:
        return []
    try:
        async with get_sessionmaker()() as db:
            return (await steps_of_jobs(db, [job_id])).get(job_id, [])
    except Exception:  # the copy of the steps is a convenience: never break the reply
        logger.debug("could not read the steps of job %s", job_id, exc_info=True)
        return []


async def keep_steps(message_id: int, job_id: str | None, user_id: int | None = None) -> bool:
    """Save a finished reply's steps in its ``meta.steps`` and show them on every device (the planner wrote the
    reply itself; stopped / failed replies are settled by the chat finalizer). Open replies are left alone."""
    lines = await steps_so_far(job_id)
    if not lines:
        return False
    try:
        async with get_sessionmaker()() as db:
            msg = await db.get(Message, message_id)
            if msg is None or msg.status in OPEN_STATES:
                return False
            msg.meta = {**(msg.meta or {}), "steps": lines}
            await db.commit()
            data = message_dict(msg)
    except Exception:  # the copy of the steps is a convenience: never break the reply
        logger.debug("could not keep the steps of message %s", message_id, exc_info=True)
        return False
    await sync(user_id, "message", "update", message_id, data)
    return True


async def _keep_steps_of_ended_job(job: Job, status: str, user_message: str) -> None:
    """Finalizer (runs after the chat finalizer settled the reply): a stopped / failed / interrupted reply keeps
    its steps too - including the "Stopped" / "Failed" line. Replies that ended normally already have theirs."""
    raw = (job.payload or {}).get("assistant_message_id")
    ids = [int(raw)] if str(raw or "").isdigit() else []
    async with get_sessionmaker()() as db:
        ended = (await db.execute(select(Message.id).where(
            or_(Message.id.in_(ids), Message.job_id == job.id), Message.role == "assistant",
            Message.status.in_(("stopped", "error"))))).scalars().all()
    for message_id in ended:
        await keep_steps(message_id, job.id, job.user_id)


for _kind in ("chat.turn", "planner.continue", "terminal.code"):
    register_finalizer(_kind, _keep_steps_of_ended_job)


_CORRECTED = re.compile(r"~~.*?~~|\n*>\s*⚠️\s*\*\*Correction:\*\*[^\n]*", re.S)
#: A line that is only a link to a page of the app: "[Draft: Friday](/mail?folder=drafts&id=11)"
_PAGE_LINK = re.compile(r"(?m)^[ \t]*\[[^\]\n]{1,200}\]\(/[^)\s]*\)[ \t]*$\n?")


def _without_app_lines(text: str, meta: dict[str, Any]) -> str:
    """A reply without what the app puts below it, the notes and the links to its pages. The model copied them into
    the next answer, also for what had not happened: "[Sent: ...](/mail?folder=sent&id=11)" (live, 2026-12-20)."""
    out = text
    for note in ((meta.get("skill") or {}).get("disclaimer"), *(meta.get("notes") or [])):
        out = out.replace(f"_{note}_", "") if note else out
    return _PAGE_LINK.sub("", out).strip() or text


async def _content_for_model(db: Any, m: Message, *,
                             max_pictures: int = chat_pictures.MODEL_PICTURES_PER_MESSAGE) -> Any:
    """A user message with pictures becomes text + image parts: stored chat pictures are loaded by file id and
    turned into data URLs in memory (messages from before pictures were files keep their data URLs). In a reply with
    web sources the numbers ``[1]`` become the links they stand for."""
    meta = m.meta or {}
    if m.role == "assistant" and meta.get("corrected"):
        # the struck-out claim and the note below it came back in the next answers, also when all went well (live)
        text = _without_app_lines(_CORRECTED.sub("", m.content).strip(), meta)
        return f"{text}\n(What I claimed there was not done.)"
    if m.role == "assistant":
        text = _without_app_lines(m.content, meta)
        return web_sources.for_model(text, meta["sources"]) if meta.get("sources") else text
    said = given_text.for_model(m.content) if m.role == "user" else m.content
    if m.role != "user" or max_pictures <= 0 or not chat_pictures.has_pictures(meta):
        return said
    urls = await chat_pictures.picture_urls_for(db, meta, limit=min(max_pictures,
                                                                    chat_pictures.MODEL_PICTURES_PER_MESSAGE))
    if not urls:
        return said
    parts: list[dict[str, Any]] = [{"type": "text", "text": said}]
    for url in urls:
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


_SCHEDULE_RE = re.compile(
    r"\b(?:today|tonight|tomorrow|this\s+(?:morning|afternoon|evening|week|weekend)|my\s+(?:day|schedule|plans?|"
    r"agenda|calendar|to-?dos?|tasks?|reminders?|week)|what(?:'s|\s+is)\s+(?:on|next|coming|due|planned)|coming\s+up|"
    r"due|deadlines?|overdue|plan\s+my|free\s+time|am\s+i\s+(?:busy|free)|remind(?:er)?s?)\b", re.I)


def asks_about_schedule(text: str) -> bool:
    """Is the message about the user's day, plans or schedule (so upcoming reminders / to-dos are relevant)?"""
    return bool(_SCHEDULE_RE.search(text or ""))


async def build_messages(db: Any, chat: Chat, user_text: str, *, extra_system: str = "",
                         upto_id: int | None = None, fresh: bool = False) -> list[dict[str, Any]]:
    """System prompt (persona, memories, due items, summary) + the recent history that fits the budget.
    ``upto_id``: the user message being answered - later messages are never part of this reply's context. ``fresh``:
    ``extra_system`` holds what tools have just found, which counts more than anything remembered."""
    router = get_router()
    budget = int(router.budget("general") * 0.72)
    talk = not extra_system and is_small_talk(user_text)
    rules = SMALL_TALK_PROMPT if talk else SYSTEM_PROMPT
    system = rules
    if chat.character_id:
        from app.models.media import Character

        character = await db.get(Character, chat.character_id)
        if character:
            system = (f"You are role-playing the character '{character.name}'. Persona:\n{character.persona}\n\n"
                      f"Stay in character, but never break the safety rules below.\n\n{rules}")
    if talk:  # only how the user wants to be spoken to ("call me Captain"), never their moods, to-dos or other chats
        mem_block = await memory_svc.wishes_block(db, chat.id)
    else:
        mem_block = await memory_svc.context_block(db, user_text, budget_tokens=700, project_id=chat.project_id,
                                                   chat_id=chat.id, fresh=fresh)
    from app.services.location import here_and_now

    system += "\n\n" + await here_and_now(chat.id)
    if mem_block and talk:
        system += f"\n\nThe user's own wishes for how you answer - always follow them:\n{mem_block}"
    elif mem_block:
        system += ("\n\nBackground about the user (private context: use it to personalise and avoid past mistakes, but "
                   "do NOT bring up their mood, health or past errors unless the message is about feelings, health, "
                   "plans or suggestions). Lines marked 'Earlier in …' or 'Recent conversations' come from the "
                   "user's OTHER chats: use them only as reference when this message needs them - never answer, "
                   "continue or apologise for them here; reply only to the current conversation."
                   f"\n{mem_block}")
    try:
        from app.services.productivity import upcoming_context

        # Only when the message is about the user's day / plans, or something is due within 30 minutes. Told
        # "mention them ONLY if ...", the model still added "you have a to-do due tomorrow" to "what is the capital
        # of Australia?" (AI soak test), so the code decides what the model sees.
        due = "" if talk else await upcoming_context(db, 24, max_items=6) if asks_about_schedule(user_text) else \
            await upcoming_context(db, 0.5, max_items=3)
        if due and await api_scope.allowed("notes", chat.id):  # an API key's chat: only when its policy says so
            system += ("\n\nComing up for the user (reminders / to-dos within 24 h - mention them ONLY if the "
                       "user asks about their day, plans or schedule, or one is due within 30 minutes):"
                       f"\n{due}")
    except Exception:  # productivity module optional / DB hiccup: never block the answer  # noqa: BLE001,S110 - failsafe: never break the caller
        pass
    if chat.summary:
        system += f"\n\nSummary of the earlier part of this conversation:\n{chat.summary}"
    # the web pages asked about in this chat, in the room that is left next to the question and some history
    left = budget - router.estimate_tokens(system) - router.estimate_tokens(extra_system + user_text) - 600
    page_block = await page_context.context_block(db, chat.id, user_text, upto_id, room=int(left * 3.6))
    if page_block:
        system += "\n\n" + page_block
    if fresh:
        system += ("\n\nThe results below were looked up just now, for this message. Answer from them. Where they "
                   "differ from what you remember or said before, they are right and the old answer was wrong.")
    if extra_system:
        system += "\n\n" + extra_system
    system += await api_scope.prompt_note(chat.id)
    used = router.estimate_tokens(system)
    history = await recent_messages(db, chat, limit=40, upto_id=upto_id)
    picked: list[dict[str, Any]] = []
    pictures_left = PROMPT_PICTURES_MAX
    for m in reversed(history):
        if m.role not in ("user", "assistant") or (m.role == "assistant" and not m.content.strip()):
            continue
        cost = router.estimate_tokens(m.content)
        if used + cost > budget and picked:
            break
        content = await _content_for_model(db, m, max_pictures=pictures_left)
        if isinstance(content, list):
            pictures_left -= len(content) - 1
        picked.append({"role": m.role, "content": content})
        used += cost
    picked.reverse()
    return [{"role": "system", "content": system}, *picked]


async def maybe_summarize(chat_id: int, ctx: JobContext | None = None) -> bool:
    """Fold old messages into the chat summary when history grows too big; embed the summary as a memory."""
    router = get_router()
    async with get_sessionmaker()() as db:
        chat = await db.get(Chat, chat_id)
        if chat is None:
            return False
        history = await recent_messages(db, chat, limit=400)
        total = sum(router.estimate_tokens(m.content) for m in history)
        if total < router.budget("general") * SUMMARY_TRIGGER_RATIO or len(history) < 8:
            return False
        keep = 6
        old = history[:-keep]
        if not old:
            return False
        transcript = "\n".join(f"{m.role.upper()}: {m.content[:1500]}" for m in old)[-24000:]
        prior = chat.summary or ""
    if ctx:
        await ctx.step("Context is getting long - summarising older messages into memory")
    prompt = [{"role": "system", "content": "Summarise conversations faithfully and compactly for later recall."},
              {"role": "user", "content": f"Existing summary (may be empty):\n{prior}\n\n"
               f"New messages:\n{transcript}\n\n"
               "Write an updated summary (max 250 words): key facts, decisions, open tasks, user preferences, "
               "names, dates. Plain text bullet points."}]
    try:
        res = await router.chat(prompt, route="fast", effort="low", max_tokens=600)
    except (LLMUnavailable, StreamBroken):
        return False
    async with get_sessionmaker()() as db:
        chat = await db.get(Chat, chat_id)
        if chat is None:
            return False
        chat.summary = res.text.strip()[:6000]
        chat.summary_upto_id = old[-1].id
        chat.token_estimate = sum(router.estimate_tokens(m.content) for m in history[-keep:])
        await db.commit()
    await memory_svc.remember("summary", f"Chat '{chat.title}': {res.text.strip()[:3000]}", importance=0.5,
                              source="system", source_chat_id=chat_id, dedupe=False)
    return True


async def _title_for(chat_id: int, first_message: str, answer: str = "", shown: Sequence[str] = ()) -> None:
    """A short title from the first message and its answer. A bare link was titled "Funny cat video share" for a film
    about a rabbit (demo video, 2026-12-21): what the answer shows names the thing, and nothing is guessed."""
    said = f"The user wrote:\n{first_message[:600]}"
    if answer.strip():
        said += f"\n\nThe assistant answered:\n{answer.strip()[:600]}"
    names = [" ".join(str(n).split())[:120] for n in shown if str(n or "").strip()][:3]
    if names:
        said += "\n\nThe answer shows: " + "; ".join(names)
    try:
        res = await get_router().chat(
            [{"role": "system", "content": "You write very short chat titles."},
             {"role": "user", "content": f"Give a 3-6 word title for a chat, from this:\n\n{said}\n\nUse only what is "
              "written here: never guess what a link or file contains. Reply with the title only, no quotes."}],
            route="fast", effort="low", max_tokens=24)
        title = res.text.strip().strip('"').strip("'").splitlines()[0][:80] if res.text.strip() else ""
    except Exception:  # noqa: BLE001 - failsafe: never break the caller
        title = ""
    if not title:
        title = first_message.strip().splitlines()[0][:60] or "New chat"
    async with get_sessionmaker()() as db:
        chat = await db.get(Chat, chat_id)
        if chat and chat.title in ("New chat", ""):
            chat.title = title
            await db.commit()
            await sync(None, "chat", "update", chat_id, {"title": title})


async def _embed_message(message_id: int, text: str) -> None:
    vec = await vectors.embed_document(text[:4000])
    if vec is None:
        return
    async with get_sessionmaker()() as db:
        msg = await db.get(Message, message_id)
        if msg is not None:
            msg.embedding = vec
            with contextlib.suppress(StaleDataError):  # the chat was deleted meanwhile: nothing left to embed
                await db.commit()


async def _media_context(ctx: JobContext, user_message_id: int, user_text: str) -> str:
    """Timelines of the videos / audio attached to the message (app/services/media_understanding.py), as context
    for the answer; "" when there are none. Never breaks the reply (a stop request still stops it)."""
    from app.services.queue import JobCancelled

    try:
        from app.services import media_understanding

        return await media_understanding.context_for_message(ctx, user_message_id, user_text)
    except JobCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - failsafe: never break the caller
        await ctx.log(f"Reading the attached media failed: {exc}", level="warn", source="media")
        return ""


#: "```tool_code\ndevices.get_connected_devices()```": the model calls a tool in an answer that has none. The user saw
#: the raw code (live, 2026-12-20).
_TOOL_CALL = re.compile(r"```[ \t]*tool_(?:code|call)s?\b.*?(?:```|\Z)|<tool_call>.*?(?:</tool_call>|\Z)", re.S | re.I)


async def _with_tools(ctx: JobContext, chat_id: int, user_text: str, effort: str,
                      assistant_id: int) -> dict[str, Any] | None:
    """Answer the message again, with tools this time; None when the planner sees nothing to do either."""
    try:
        from app.services import planner

        await ctx.step("This needs one of my tools…")
        done = await planner.maybe_run(ctx, chat_id=chat_id, user_text=user_text, effort=effort,
                                       assistant_id=assistant_id, max_steps=plan_steps_for(effort), insist=True)
    except Exception as exc:  # noqa: BLE001 - failsafe: the plain answer stays
        await ctx.log(f"Trying again with tools failed: {exc}", level="warn", source="planner")
        return None
    if not done or not done.get("final"):
        return None
    await keep_steps(int(done.get("message_id") or assistant_id), ctx.job_id, ctx.user_id)
    return done


async def _look_it_up(ctx: JobContext, chat_id: int, user_text: str, effort: str, assistant_id: int,
                      answer: str) -> dict[str, Any] | None:
    """The plain answer admitted it does not know: research it (app/services/planner.py ``look_it_up``). None when
    that is not needed or fails - the answer is never lost over it (a stop request still stops it)."""
    from app.services.queue import JobCancelled

    try:
        from app.services import planner

        return await planner.look_it_up(ctx, chat_id=chat_id, user_text=user_text, effort=effort,
                                        assistant_id=assistant_id, answer=answer)
    except JobCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - failsafe: never break the caller
        await ctx.log(f"Looking it up on the web failed: {exc}", level="warn", source="planner")
        return None


@job_handler("chat.turn", lane="interactive", timeout_s=1800, max_attempts=2, title="Chat reply")
async def chat_turn(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    chat_id = int(payload["chat_id"])
    user_message_id = int(payload["user_message_id"])
    assistant_id = int(payload["assistant_message_id"])
    effort = payload.get("effort", "medium")
    await ctx.step("Understanding your request…")
    async with get_sessionmaker()() as db:
        chat = await db.get(Chat, chat_id)
        user_msg = await db.get(Message, user_message_id)
        if chat is None or user_msg is None:  # deleted before the reply started: nothing to answer
            await ctx.log("The chat or message was deleted - the reply was dropped", level="warn")
            return {"ok": False, "dropped": "chat or message deleted"}
        user_text = user_msg.content
        first_turn = chat.message_count <= 2
        with_pictures = chat_pictures.has_pictures(user_msg.meta)
        page = page_context.page_of(user_msg.meta)  # asked about a page in the built-in browser's AI panel
        web_wanted = bool((user_msg.meta or {}).get("web"))
    # Learn from the message (moods, health, likes...) - never blocks the answer on failure.
    saved: list[str] = []  # what this turn really wrote to memory: it backs an "I've noted that ..." in the answer
    try:
        stored = await memory_svc.process_user_message(user_text, chat_id=chat_id, message_id=user_message_id)
        saved += [f"Noted {s['kind']} ({s['label']})" for s in stored or []]
        if stored:
            await ctx.log("Noted: " + ", ".join(f"{s['kind']} ({s['label']})" for s in stored[:4]), source="memory")
            await sync(None, "memory", "create")
    except Exception as exc:  # noqa: BLE001 - failsafe: never break the caller
        await ctx.log(f"Memory update skipped: {exc}", level="warn", source="memory")
    # Learn from mistakes: a correction of the previous reply becomes a lesson, "from now on ..." a standing rule.
    try:
        from app.services import lessons

        learned = await lessons.learn_from_message(user_text, chat_id=chat_id, message_id=user_message_id)
        for item in learned:
            what = "Lesson learned from your correction" if item["kind"] == "lesson" else "Standing instruction saved"
            await ctx.log(f"{what}: {item['label']}", source="memory")
            saved.append(f"{what}: {item['label']}")
        if learned:
            await sync(None, "memory", "create")
    except Exception as exc:  # noqa: BLE001 - failsafe: never break the caller
        await ctx.log(f"Learning from this message skipped: {exc}", level="warn", source="memory")
    spawn(_embed_message(user_message_id, user_text))

    # Agentic path: skills / tools / multi-step plans (app/services/planner.py, when available).
    plan_result: dict[str, Any] | None = None
    try:
        from app.services import planner

        if not web_wanted and page_context.answers_from_page(user_text, page):
            await ctx.step("Reading the page you asked about…")  # its text is in the prompt: no tools needed
        else:
            plan_result = await planner.maybe_run(ctx, chat_id=chat_id, user_text=user_text, effort=effort,
                                                  assistant_id=assistant_id, max_steps=plan_steps_for(effort))
    except ImportError:
        plan_result = None
    if plan_result and plan_result.get("final"):  # the planner wrote and synced the reply: add its steps
        await keep_steps(int(plan_result.get("message_id") or assistant_id), ctx.job_id, ctx.user_id)
        return plan_result

    media_context = await _media_context(ctx, user_message_id, user_text)  # attached videos / audio
    files_text = await api_scope.files_block(chat_id, user_message_id)  # "" unless an API key's chat may not use tools
    await ctx.step("Recalling relevant memories…")
    async with get_sessionmaker()() as db:
        chat = await db.get(Chat, chat_id)
        if chat is None:  # deleted while this reply was being prepared: nothing left to answer into
            await ctx.log("The chat was deleted - the reply was dropped", level="warn")
            return {"ok": False, "dropped": "chat deleted"}
        extra = "\n\n".join(p for p in ((plan_result or {}).get("context", ""), media_context, files_text) if p)
        role_play = bool(chat.character_id)
        looked_up = bool(((plan_result or {}).get("meta") or {}).get("tools"))  # a reading skill found something
        messages = await build_messages(db, chat, user_text, extra_system=extra, upto_id=user_message_id,
                                        fresh=looked_up)
    route = (plan_result or {}).get("route") or ("code" if _looks_like_code(user_text) else "general")
    if route == "code":
        route = "chat_code"  # a code question in chat: Gemma first (the Docker Qwen would share the GPU with it)
    if with_pictures and route == "general":
        route = "vision"  # the pictures are files now: the planner's meta["images"] check no longer sees them
    meta: dict[str, Any] = {"effort": effort, "route": route, **((plan_result or {}).get("meta") or {})}

    async def on_provider(res: LLMResult) -> None:
        meta.update({"provider": res.provider, "model": res.model, "ttft_ms": res.latency_ms, "fallback": res.fallback})
        if res.capped:
            meta["effort_capped"] = True
            await ctx.log("A CPU fallback model is answering: effort capped at medium", level="warn", source="llm")
        await ctx.event("job.provider", {"provider": res.provider, "model": res.model, "fallback": res.fallback,
                                         "message_id": assistant_id})

    async def log(message: str) -> None:
        await ctx.log(message, level="warn", source="llm")

    await ctx.step("Thinking…")
    parts: list[str] = []
    started = time.monotonic()
    last_save = 0.0  # the first piece is saved at once: a device joining mid-answer loads it, then follows deltas
    status = "done"
    try:
        pieces = get_router().stream(messages, route=route, effort=effort, on_provider=on_provider, log=log)
        if not (role_play or is_small_talk(user_text)):  # "Great, and you?" is an answer, "Okay, here are ..." is not
            pieces = openers.stream(pieces)
        async for piece in pieces:
            parts.append(piece)
            await ctx.delta(piece)
            if time.monotonic() - last_save > PERSIST_EVERY_S:
                last_save = time.monotonic()
                await _persist(assistant_id, "".join(parts), status="streaming")
            if ctx.cancelled():
                status = "stopped"
                break
    except StreamBroken as exc:
        parts = [exc.partial, f"\n\n_(The model stopped mid-answer: {exc.provider}. The partial reply is kept.)_"]
        status = "error"
        meta["error"] = "The model stopped in the middle of the answer - the partial reply is kept."
        await memory_svc.record_error(where="llm.stream", error=str(exc), context={"chat_id": chat_id})
    except LLMUnavailable as exc:
        await api_scope.no_model(exc)  # a message of an external app is discarded: the app gets 503
        await memory_svc.record_error(where="llm.unavailable", error=str(exc), context={"chat_id": chat_id})
        try:  # offline fallback: answer from memories + knowledge, clearly marked
            from app.services import planner

            parts = [await planner.offline_answer_text(chat_id, user_text)]
            meta["offline"] = True
        except Exception:  # noqa: BLE001 - failsafe: never break the caller
            parts = [f"⚠️ No AI model is reachable right now. {exc}"]
            meta["error"] = "No AI model is reachable right now."
        status = "error" if not meta.get("offline") else "done"
    await ctx.flush()
    text = "".join(parts).strip() or "…"
    if status == "done" and _TOOL_CALL.search(text) and not ctx.cancelled():
        again = await _with_tools(ctx, chat_id, user_text, effort, assistant_id)
        if again is not None:
            return again
        text = _TOOL_CALL.sub("", text).strip() or ("I could not look that up with the tools I have for it. Please ask "
                                                    "again in other words, and name what you want to know.")
    ok_tools = ["memory.remember"] if saved else []
    if status == "done" and not meta.get("offline") and not ctx.cancelled():
        # "I don't have current information about X": the app looks it up in its own browser and adds a sourced
        # answer below (planner.look_it_up), instead of leaving the user with a guess or a refusal
        looked_up = await _look_it_up(ctx, chat_id, user_text, effort, assistant_id,
                                      text.replace(page["url"], "") if page else text)  # that page WAS read
        if looked_up:
            from app.services import planner

            # the first answer was written without sources: its links were never read (the model may have made them
            # up) and become plain text, its citation numbers go
            read = [s["url"] for s in looked_up["sources"]] + ([page["url"]] if page else [])
            text = web_sources.strip_numbers(planner.unlink_unread(text, read)) + looked_up["text"]
            ok_tools += looked_up["tools"]
            saved += [s["label"].rstrip("…") for s in looked_up["plan"]["steps"] if s.get("status") == "ok"]
            meta.update({"researched": True, "plan": looked_up["plan"], "tools": looked_up["tools"],
                         "artifacts": looked_up["artifacts"][:20]})
            meta.update({k: looked_up[k] for k in ("sources", "searches") if looked_up[k]})
            await ctx.flush()
    try:  # "No fake done": this path runs no tools, so any "I've sent/created/deleted..." claim gets corrected -
        # except "I've noted that ..." when this turn really saved something to memory
        from app.services import planner

        corrected, claims = planner.correct_claims(text, ok_tools, done=saved)
        if claims:
            text = corrected
            meta["corrected"] = True
            meta["corrections"] = claims
            await ctx.log("Corrected a claim the model could not back with an action", level="warn", source="planner")
    except Exception:  # noqa: BLE001,S110 - failsafe: never break the caller
        pass
    if status == "done" and not meta.get("researched"):  # written without reading anything: no sources of its own
        from app.services import planner

        text = planner.only_known_links(text, messages, user_text)
    if status == "done":
        before = "\n".join(m["content"] for m in messages if m["role"] != "system" and isinstance(m["content"], str))
        text = closing_offer.trim(text, user_text, chat=before, tools=bool(meta.get("researched")))
    docs = meta.get("docs") if isinstance(meta.get("docs"), dict) else None
    if status == "done" and docs and "/help/" not in text and str(docs.get("url") or "").startswith("/help/"):
        # the user guide section the answer is based on, when the model named none (training, 2026-12-23)
        text = f"{text.rstrip()}\n\n[{docs.get('label') or 'User guide'}]({docs['url']})"
    meta["latency_ms"] = int((time.monotonic() - started) * 1000)
    steps = await steps_so_far(ctx.job_id)  # saved with the answer: the same steps after a reload, on every device
    if steps:
        meta["steps"] = steps
    if status == "done" and (suggestion := suggest_follow_up(text)):
        meta["suggestion"] = suggestion  # the composer's prefill (Tab accepts it)
    await _persist(assistant_id, text, status=status, meta=meta)
    await sync(None, "message", "update", assistant_id, {"chat_id": chat_id, "status": status})
    spawn(_embed_message(assistant_id, text))
    if first_turn:
        spawn(_title_for(chat_id, user_text, text, [a.get("title") for a in meta.get("artifacts") or []
                                                    if isinstance(a, dict)]))
    spawn(maybe_summarize(chat_id))
    return {"message_id": assistant_id, "status": status, "provider": meta.get("provider")}


_CODE_HINTS = ("```", "def ", "class ", "function ", "traceback", "stack trace", "exception", "compile", "regex",
               "python", "javascript", "typescript", "sql", "bash", "powershell", "dockerfile", "fastapi", "react",
               "bug", "refactor", "write a script", "write code", "unit test", "api endpoint")


def _looks_like_code(text: str) -> bool:
    lowered = text.lower()
    return sum(1 for h in _CODE_HINTS if h in lowered) >= 2 or "```" in text


async def message_payload(db: Any, message_id: int) -> dict[str, Any] | None:
    from app.services.chat_service import message_dict

    msg = (await db.execute(select(Message).where(Message.id == message_id))).scalar_one_or_none()
    return message_dict(msg) if msg else None
