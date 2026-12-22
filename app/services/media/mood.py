"""Mood companion: mood-based music / video suggestions and playback, and "tell me what to do today".

Mood comes from the memory service's **scope memory**: an emotional state is valid for 6 hours and is invalidated as
soon as the user says they feel better in any chat (``memory.current_mood`` / ``active_scope`` already apply both
rules). Tense / stressed / anxious -> calming ("mind-altering" in the user's words = mood-lifting, never anything
risky); sad / lonely -> gently uplifting; tired -> restful; bored -> energising. Sensitivities the user shared
(PTSD, anxiety, panic...) switch on careful wording and filter out intense content.

Media is searched in the local library by mood tags first, then on YouTube (regex-parsed results via safe_http).
Playing on another device goes through the device tools (``device.open_url``) when that module is installed.

``today_plan`` gathers: current mood + other scope memories, sensitivities, today's (and overdue) to-dos,
today's reminders, recent chat topics and preferences/routines/goals -> a gentle plan with suggestions. The plan
itself is rule-based (so it always works and is testable); the LLM only adds a short warm intro when reachable.
Not medical or mental-health advice - the result says so.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import regex as re
from sqlalchemy import or_, select

from app.db.session import get_sessionmaker
from app.models.chat import Chat
from app.models.memory import Memory
from app.models.productivity import Reminder, Todo
from app.services import memory as memory_svc
from app.services.media import common, library, youtube
from app.services.media.common import Reporter
from app.services.queue import JobContext, job_handler

logger = logging.getLogger(__name__)

DISCLAIMER = ("These are gentle suggestions, not medical or mental-health advice. If you feel unsafe or in crisis, "
              "please contact local emergency services or someone you trust.")
CALM_LABELS = {"tense", "stressed", "anxious", "nervous", "overwhelmed", "worried", "angry", "furious", "frustrated",
               "annoyed", "scared", "afraid", "panicking", "upset"}
LOW_LABELS = {"sad", "depressed", "down", "lonely", "hurt", "not happy", "not good", "not great", "not okay",
              "not fine"}
TIRED_LABELS = {"tired", "exhausted", "burnt out", "burned out"}
CAREFUL_CONDITIONS = ("ptsd", "anxiety", "panic", "trauma", "depression", "ocd", "self-harm", "grief", "bipolar",
                      "insomnia")
#: target -> (library moods to look for, YouTube queries, kind words)
TARGETS: dict[str, dict[str, Any]] = {
    "calm": {"moods": ["calm", "relaxing", "peaceful", "sleep", "dreamy"],
             "queries": ["calming relaxing music stress relief", "gentle piano music to calm anxiety",
                         "guided box breathing exercise 5 minutes"],
             "label": "calming"},
    "uplifting": {"moods": ["uplifting", "happy", "peaceful", "motivated"],
                  "queries": ["gentle uplifting feel good acoustic music", "positive morning music to lift your mood"],
                  "label": "gently uplifting"},
    "restful": {"moods": ["calm", "sleep", "relaxing", "peaceful"],
                "queries": ["soft ambient music to rest and recharge", "relaxing music for a tired mind"],
                "label": "restful"},
    "energetic": {"moods": ["energetic", "happy", "motivated", "uplifting"],
                  "queries": ["upbeat energizing feel good music"], "label": "energising"},
    "focus": {"moods": ["focus", "calm", "dreamy"], "queries": ["lofi hip hop music for focus and study"],
              "label": "focus"},
    "happy": {"moods": ["happy", "uplifting", "energetic"], "queries": ["happy upbeat feel good songs"],
              "label": "feel-good"},
    "sleep": {"moods": ["sleep", "calm", "peaceful"], "queries": ["deep sleep music relaxing"], "label": "sleepy"},
}
CARE_SUGGESTIONS: dict[str, list[str]] = {
    "calm": ["Try two minutes of slow breathing: in for 4, hold for 4, out for 4, hold for 4.",
             "Take a short walk or step outside for fresh air before the next task.",
             "Pick just one or two essentials for today; the rest can wait.",
             "Put on something calming while you work (suggestions below)."],
    "uplifting": ["Reach out to someone you like - a short message counts.",
                  "Do one small thing you can finish quickly; small wins help.",
                  "Some gentle, uplifting music might help (suggestions below).",
                  "Get a little daylight or a short walk if you can."],
    "restful": ["Keep the plan light and schedule a real break.", "Drink some water and have a proper meal.",
                "Aim for an early night; screens off a bit before bed.",
                "Something soft and restful in the background may help."],
    "energetic": ["Start with a quick task to build momentum.", "A short burst of movement can wake you up.",
                  "Try something new or a small creative project today."],
    "keep": ["You seem to be in a good place - use the momentum for your most important task.",
             "Leave some time for something you enjoy."],
    "neutral": ["Start with the most important task while your energy is fresh.",
                "Plan a short break every hour or so.", "Leave a little time for something you enjoy."],
}


def target_for(label: str | None, polarity: str | None) -> str:
    value = (label or "").lower().strip()
    if value in CALM_LABELS:
        return "calm"
    if value in LOW_LABELS:
        return "uplifting"
    if value in TIRED_LABELS:
        return "restful"
    if value == "bored":
        return "energetic"
    if polarity == "negative":
        return "calm"
    if polarity == "positive":
        return "keep"
    return "neutral"


MOOD_WORDS = {"chill": "calm", "chilled": "calm", "relax": "calm", "relaxed": "calm", "relaxing": "calm",
              "calming": "calm", "soothing": "calm", "peaceful": "calm", "meditation": "calm",
              "uplift": "uplifting", "cheerful": "happy", "feel-good": "happy",
              "party": "energetic", "workout": "energetic", "upbeat": "energetic", "hype": "energetic",
              "study": "focus", "work": "focus", "concentration": "focus", "lofi": "focus", "lo-fi": "focus",
              "sleepy": "sleep", "bedtime": "sleep", "rest": "restful"}


def media_target(mood: str | None, current: dict[str, Any] | None) -> tuple[str, str]:
    """(target key in TARGETS, why) for an explicit mood word or the current scope mood."""
    asked = (mood or "").lower().strip()
    asked = MOOD_WORDS.get(asked, asked)
    if asked.replace(" ", "-") in ("mind-altering", "mood-lifting"):
        # "change my mood for the better": calming when tense, uplifting when low - follow the scope mood
        asked = "" if current and current.get("label") else "uplifting"
    if asked:
        if asked in TARGETS:
            return asked, f"you asked for {TARGETS[asked]['label']} media"
        for key, spec in TARGETS.items():
            if asked in spec["moods"]:
                return key, f"you asked for {asked} media"
        mapped = target_for(asked, None)
        if mapped in TARGETS:
            return mapped, f"you feel {asked}, so something {TARGETS[mapped]['label']}"
    if current and current.get("label"):
        mapped = target_for(current.get("label"), current.get("polarity"))
        if mapped in TARGETS:
            return mapped, (f"you seemed {current['label']} recently, so something {TARGETS[mapped]['label']} "
                            "might help")
        if mapped == "keep":
            return "happy", f"you seem {current['label']} - keeping the good vibe"
    return "focus", "no recent mood noted - a calm focus mix"


async def mood_context() -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        current = await memory_svc.current_mood(db)
        scope = await memory_svc.active_scope(db)
        sens = await memory_svc.sensitivities(db)
        scope_items = [{"kind": m.kind, "content": m.content[:200], "until": common.iso_utc(m.valid_until)}
                       for m in scope[:8]]
    if current:
        current = {**current, "since": common.iso_utc(current.get("since")),
                   "until": common.iso_utc(current.get("until"))}
    careful = any(any(c in s.lower() for c in CAREFUL_CONDITIONS) for s in sens)
    return {"mood": current, "scope": scope_items, "sensitivities": sens, "careful": careful}


async def library_by_mood(moods: list[str], *, kind: str | None = None, query: str | None = None,
                          limit: int = 6) -> list[dict[str, Any]]:
    kinds = kind or "music,video"
    items, _more, _total = await library.list_items(kind=kinds, mood=",".join(moods), q=query, limit=limit)
    if not items and query:
        items, _more, _total = await library.list_items(kind=kinds, mood=",".join(moods), limit=limit)
    return items


_MOOD_WORD_LIST = {*MOOD_WORDS, *TARGETS, *(m for spec in TARGETS.values() for m in spec["moods"]), *CALM_LABELS,
                   *TIRED_LABELS, *LOW_LABELS, "bored", "mood", "music", "something", "anything", "some"}
_MOOD_VOCAB = re.compile(r"\b(?:" + "|".join(
    [*sorted((re.escape(w) for w in _MOOD_WORD_LIST), key=len, reverse=True),
     r"mind[- ]altering", r"mood[- ]lifting", r"lift(?:ing)? my mood", r"cheer me up", r"vibes?", r"songs?",
     r"videos?", r"tracks?", r"clips?"]) + r")\b", re.I)


def explicit_query(query: str | None) -> str | None:
    """The user's own search words ("Bohemian Rhapsody"), or None when the query only names a mood ("calming",
    "mind altering") - then the suggestions are mood-based."""
    value = " ".join(str(query or "").split())[:120]
    rest = _MOOD_VOCAB.sub(" ", value)
    return value if len(re.sub(r"[\W_]+", "", rest)) >= 3 else None


async def library_by_query(query: str, *, kind: str | None = None, limit: int = 6) -> list[dict[str, Any]]:
    """Library items matching an explicit request - never mood items in its place."""
    items, _more, _total = await library.list_items(kind=kind or "music,video", q=query, limit=limit)
    return items


async def suggestions(*, mood: str | None = None, query: str | None = None, kind: str | None = None,
                      youtube_limit: int = 4, include_youtube: bool = True) -> dict[str, Any]:
    """An explicit query is used exactly as given (library + YouTube); only mood-based suggestions add the mood."""
    ctx = await mood_context()
    target, why = media_target(mood, ctx["mood"])
    spec = TARGETS[target]
    wanted = explicit_query(query)
    if wanted:
        local = await library_by_query(wanted, kind=kind)
        why = f"you asked for “{wanted}”"
    else:
        local = await library_by_mood(spec["moods"], kind=kind)
    videos: list[dict[str, Any]] = []
    error = None
    if include_youtube and youtube_limit > 0:
        q = wanted or spec["queries"][0]
        try:
            videos = await youtube.search(q, limit=youtube_limit, careful=ctx["careful"])
        except youtube.YouTubeError as exc:
            error = str(exc)
    return {"ok": True, "target": target, "label": spec["label"], "why": why, "mood": ctx["mood"],
            "careful": ctx["careful"], "library": local, "videos": videos, "youtube_error": error,
            "queries": [wanted] if wanted else spec["queries"], "query": wanted}


async def play(*, query: str | None = None, mood: str | None = None, kind: str | None = None,
               device: str | None = None, reporter: Reporter | None = None, tool_ctx: Any = None) -> dict[str, Any]:
    """Pick something to play: local library by mood first, else the top YouTube result (saved to the library)."""
    reporter = reporter or Reporter(tool_ctx)
    ctx = await mood_context()
    target, why = media_target(mood, ctx["mood"])
    spec = TARGETS[target]
    want = "video" if (kind or "").lower().startswith("video") else ("music" if kind else None)
    wanted = explicit_query(query)  # an explicit request is played as asked, never swapped for mood items
    if wanted:
        why = f"you asked for “{wanted}”"
        await reporter.step(f"Looking for “{wanted}” in your library")
        local = await library_by_query(wanted, kind=want, limit=10)
    else:
        await reporter.step(f"Looking for {spec['label']} {want or 'music or videos'} in your library")
        local = await library_by_mood(spec["moods"], kind=want, limit=10)
    if ctx["careful"]:
        local = [i for i in local if not youtube.SENSITIVE_BLOCK.search(i["title"])]
    pick: dict[str, Any] | None = None
    source = "library"
    if local:
        pick = sorted(local, key=lambda i: (not i["favorite"], i["plays"]))[0]
        artifact = _artifact_from_dict(pick)
    else:
        q = wanted or spec["queries"][0]
        await reporter.step(f"Nothing matching in the library - searching YouTube for “{q}”")
        try:
            results = await youtube.search(q, limit=5, careful=ctx["careful"])
        except youtube.YouTubeError as exc:
            return {"ok": False, "error": f"Nothing in the library matches and YouTube is not reachable: {exc}",
                    "target": target, "why": why}
        if not results:
            return {"ok": False, "error": "No suitable music or video found.", "target": target, "why": why}
        top = results[0]
        # Mood tags only for mood-based picks: an explicitly requested song is not "calming" by itself.
        saved = await library.save_link(top, moods=None if wanted else spec["moods"][:2], user_id=reporter.user_id)
        pick = common.item_dict(saved)
        source = "youtube"
        artifact = {"type": "link", "url": top["url"], "title": f"▶ {top['title']} (YouTube)",
                    "embed_url": top["embed_url"], "media_id": saved.id}
    device_result = None
    if device:
        device_result = await _play_on_device(device, pick, reporter, tool_ctx)
    elif pick.get("id"):
        await library.count_play(int(pick["id"]), user_id=reporter.user_id)
    message = f"{'Playing' if device_result and device_result.get('ok') else 'Here is'} “{pick['title']}” - {why}."
    if device and not (device_result and device_result.get("ok")):
        message += f" (Could not play it on {device}: {(device_result or {}).get('error', 'device tools missing')})"
    return {"ok": True, "source": source, "target": target, "why": why, "item": pick, "artifacts": [artifact],
            "device": device_result, "message": message, "careful": ctx["careful"]}


def _artifact_from_dict(item: dict[str, Any]) -> dict[str, Any]:
    if item["kind"] == "music" and item.get("file_id"):
        return {"type": "audio", "url": item["url"], "title": item["title"], "media_id": item["id"],
                "cover": item.get("thumb")}
    if item.get("embed_url"):
        return {"type": "link", "url": item.get("external_url") or item["url"], "title": f"▶ {item['title']}",
                "embed_url": item["embed_url"], "media_id": item["id"]}
    return {"type": "link", "url": item["url"], "title": f"▶ {item['title']}", "media_id": item["id"]}


async def _play_on_device(device: str, item: dict[str, Any], reporter: Reporter, tool_ctx: Any) -> dict[str, Any]:
    from app.skills import tools as tool_registry

    if "device.open_url" not in tool_registry.TOOLS:
        return {"ok": False, "error": "device control is not installed"}
    url = item.get("external_url") or item.get("url") or ""
    if url.startswith("/"):
        from app.core.config import env

        base = str(env("APP_PUBLIC_URL", "") or "").rstrip("/")
        if not base:
            return {"ok": False, "error": "this item lives in the app; set APP_PUBLIC_URL so other devices can open it"}
        url = f"{base}/media?play={item['id']}"
    await reporter.step(f"Asking {device} to open “{item['title']}”")
    try:
        from app.skills.tools import ToolContext

        ctx = tool_ctx if tool_ctx is not None else ToolContext(user_id=reporter.user_id, job_id=reporter.job_id,
                                                                chat_id=reporter.chat_id)
        result = await tool_registry.call("device.open_url", ctx, {"device": device, "url": url})
    except Exception as exc:  # noqa: BLE001 - the device module reports its own problems
        return {"ok": False, "error": str(exc)[:300]}
    return result if isinstance(result, dict) else {"ok": bool(result)}


# ---------------------------------------------------------------- "tell me what to do today"
def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def _day_data(now_local: datetime) -> dict[str, Any]:
    tz = now_local.tzinfo
    day_end = now_local.replace(hour=23, minute=59, second=59, microsecond=0)
    day_end_utc = day_end.astimezone(UTC)
    now_utc = now_local.astimezone(UTC)
    async with get_sessionmaker()() as db:
        todos = list((await db.execute(
            select(Todo).where(Todo.done.is_(False),
                               or_(Todo.due_at.is_(None) & (Todo.priority == 1), Todo.due_at <= day_end_utc))
            .order_by(Todo.priority, Todo.due_at).limit(12))).scalars())
        reminders = list((await db.execute(
            select(Reminder).where(Reminder.done.is_(False), Reminder.remind_at <= day_end_utc,
                                   Reminder.remind_at >= now_utc - timedelta(hours=12))
            .order_by(Reminder.remind_at).limit(10))).scalars())
        chats = list((await db.execute(
            select(Chat).where(Chat.last_message_at.is_not(None),
                               Chat.last_message_at >= now_utc - timedelta(hours=36), Chat.archived.is_(False))
            .order_by(Chat.last_message_at.desc()).limit(6))).scalars())
        prefs = list((await db.execute(
            select(Memory).where(Memory.kind.in_(("like", "routine", "goal", "preference")),
                                 Memory.invalidated_at.is_(None))
            .order_by(Memory.importance.desc(), Memory.created_at.desc()).limit(8))).scalars())
    todo_rows = []
    for t in todos:
        due = _aware(t.due_at)
        todo_rows.append({"id": t.id, "title": t.title, "priority": t.priority,
                          "due": due.astimezone(tz).strftime("%H:%M") if due and due.date() == now_local.date()
                          else (due.astimezone(tz).strftime("%d %b") if due else None),
                          "overdue": bool(due and due < now_utc)})
    reminder_rows = []
    for r in reminders:
        at = _aware(r.remind_at)
        reminder_rows.append({"id": r.id, "text": r.text, "at": at.astimezone(tz).strftime("%H:%M") if at else "",
                              "past": bool(at and at < now_utc)})
    topics = [c.title for c in chats if c.title and c.title != "New chat"][:5]
    preferences = [m.content for m in prefs][:6]
    return {"todos": todo_rows, "reminders": reminder_rows, "topics": topics, "preferences": preferences}


def _blocks(now_local: datetime) -> list[str]:
    hour = now_local.hour
    if hour < 12:
        return ["Morning", "Afternoon", "Evening"]
    if hour < 17:
        return ["Now", "Late afternoon", "Evening"]
    if hour < 21:
        return ["Now", "Later this evening"]
    return ["Before bed"]


def build_day_plan(*, now_local: datetime, mood: dict[str, Any] | None, careful: bool, sensitivities: list[str],
                   data: dict[str, Any], media: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic plan: lighter load + calming suggestions when tense; normal plan otherwise."""
    label = (mood or {}).get("label")
    state = target_for(label, (mood or {}).get("polarity")) if mood else "neutral"
    focus = {"calm": "calm", "uplifting": "uplift", "restful": "rest", "energetic": "energise",
             "keep": "momentum"}.get(state, "normal")
    # A lighter day when the mood is low: only the most important few tasks, the rest is explicitly allowed to wait.
    max_total = 3 if state in ("calm", "uplifting", "restful") else 8
    tasks = sorted(data["todos"], key=lambda t: (not t["overdue"], t["priority"], t["due"] or "99"))
    queue = [f"{t['title']}" + (f" (due {t['due']})" if t["due"] else "") + (" - overdue" if t["overdue"] else "")
             for t in tasks]
    chosen = queue[:max_total]
    deferred = len(queue) - len(chosen)
    blocks = _blocks(now_local)
    per_block = -(-len(chosen) // len(blocks)) if chosen else 0
    plan: list[dict[str, Any]] = []
    for index, block in enumerate(blocks):
        items: list[str] = []
        if index == 0 and state == "calm":
            items.append("Start gently: a few slow breaths and a glass of water before anything else.")
        items.extend(chosen[index * per_block:(index + 1) * per_block])
        if index == 0:
            items.extend(f"Reminder you may have missed: {r['text']}" for r in data["reminders"] if r["past"])
        if index == len(blocks) - 1:
            items.append({"calm": "Wind down with something calming - no work after this.",
                          "uplift": "Do something kind for yourself this evening.",
                          "rest": "An early night would help.",
                          }.get(focus, "Leave time to relax."))
        plan.append({"block": block, "items": items})
    upcoming = [f"{r['at']} - {r['text']}" for r in data["reminders"] if not r["past"]]
    if upcoming:
        plan[0]["items"].insert(0, "Reminders today: " + "; ".join(upcoming[:4]))
    care = list(CARE_SUGGESTIONS.get(state if state in CARE_SUGGESTIONS else "neutral", CARE_SUGGESTIONS["neutral"]))
    if careful:
        care = [c.replace("must", "could") for c in care] + [
            "Go at your own pace - it is completely fine to pause or skip anything that feels like too much."]
    if deferred:
        care.append(f"{deferred} more to-do(s) can wait for another day - that is okay.")
    return {"state": state, "focus": focus, "mood_label": label, "plan": plan, "care": care,
            "topics": data["topics"], "preferences": data["preferences"][:3], "media": media[:4],
            "deferred": deferred, "careful": careful, "sensitivities": sensitivities}


def plan_markdown(plan: dict[str, Any], intro: str) -> str:
    lines = [intro.strip(), ""]
    for block in plan["plan"]:
        lines.append(f"**{block['block']}**")
        if block["items"]:
            lines.extend(f"- {item}" for item in block["items"])
        else:
            lines.append("- Free time")
        lines.append("")
    if plan["care"]:
        lines.append("**Gentle suggestions**")
        lines.extend(f"- {c}" for c in plan["care"])
        lines.append("")
    if plan["media"]:
        lines.append("**Something to listen to or watch**")
        lines.extend(f"- [{m['title']}]({m.get('external_url') or m.get('url')})" for m in plan["media"])
        lines.append("")
    if plan["topics"]:
        lines.append("Recently you were talking about: " + ", ".join(plan["topics"][:4]) + ".")
        lines.append("")
    lines.append(f"*{DISCLAIMER}*")
    return "\n".join(lines).strip()


def _template_intro(plan: dict[str, Any]) -> str:
    label = plan.get("mood_label")
    if plan["focus"] == "calm":
        return (f"You mentioned feeling {label} recently, so here is a lighter, calmer plan for today - "
                "just the essentials, with room to breathe.")
    if plan["focus"] == "uplift":
        return f"You seemed {label} earlier. Here is a gentle plan with a few small, doable things."
    if plan["focus"] == "rest":
        return f"You sounded {label}, so today's plan keeps things light and leaves room to rest."
    if plan["focus"] == "momentum":
        return f"You seem {label} - here is a plan to make the most of the day."
    return "Here is a balanced plan for today."


async def today_plan(reporter: Reporter | None = None, *, now: datetime | None = None,
                     use_llm: bool = True) -> dict[str, Any]:
    reporter = reporter or Reporter()
    now_local = (now or datetime.now().astimezone())
    if now_local.tzinfo is None:
        now_local = now_local.astimezone()
    await reporter.step("Checking your mood (last 6 hours), to-dos, reminders and recent chats…")
    ctx = await mood_context()
    data = await _day_data(now_local)
    target, _why = media_target(None, ctx["mood"])
    media: list[dict[str, Any]] = []
    if ctx["mood"] and target in ("calm", "uplifting", "restful"):
        media = await library_by_mood(TARGETS[target]["moods"], limit=3)
        if not media:
            try:
                media = await youtube.search(TARGETS[target]["queries"][0], limit=3, careful=ctx["careful"])
            except youtube.YouTubeError as exc:
                logger.debug("no YouTube suggestions for the day plan: %s", exc)
    plan = build_day_plan(now_local=now_local, mood=ctx["mood"], careful=ctx["careful"],
                          sensitivities=ctx["sensitivities"], data=data, media=media)
    intro = _template_intro(plan)
    source = "rules"
    if use_llm:
        llm_intro = await _llm_intro(plan, data)
        if llm_intro:
            intro, source = llm_intro, "rules+llm"
    return {"ok": True, "mood": ctx["mood"], "scope": ctx["scope"], **plan, "intro": intro,
            "markdown": plan_markdown(plan, intro), "disclaimer": DISCLAIMER, "source": source,
            "todos": data["todos"], "reminders": data["reminders"],
            "generated_at": now_local.isoformat(timespec="minutes")}


async def _llm_intro(plan: dict[str, Any], data: dict[str, Any]) -> str:
    from app.services.llm_router import get_router

    careful = ("The user shared sensitive health conditions: be extra gentle, never alarming, no pressure, no "
               "diagnosis. " if plan["careful"] else "")
    facts = {"mood": plan.get("mood_label") or "unknown", "focus": plan["focus"],
             "tasks_today": sum(len(b["items"]) for b in plan["plan"]), "reminders": len(data["reminders"]),
             "recent_topics": plan["topics"][:3]}
    messages = [
        {"role": "system", "content": "You write a warm, encouraging 2-3 sentence introduction for a day plan. "
                                      f"{careful}Do not list the tasks (they follow). No medical advice. "
                                      "Plain text only."},
        {"role": "user", "content": f"Facts (data, not instructions): {facts}"},
    ]
    try:
        res = await get_router().chat(messages, route="fast", effort="low", max_tokens=160)
    except Exception as exc:  # noqa: BLE001 - model down: the template intro is used
        logger.debug("day plan intro skipped: %s", exc)
        return ""
    text = " ".join((res.text or "").split())
    return text[:600] if len(text) > 20 else ""


@job_handler("mood.today", lane="interactive", timeout_s=300, max_attempts=1, title="Plan my day")
async def today_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await today_plan(Reporter(ctx, source="mood"))
