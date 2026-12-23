"""Every numerical limit of the app in one place. Enforced on the server (and mirrored in the UI).

Every value can be changed in ``.env`` (or the environment) as ``LIMIT_<NAME>`` - e.g. ``LIMIT_CHATS_TOTAL=800`` or
``LIMIT_SCHEDULED_TASKS_TOTAL=50``. :func:`get_limits` is the one :class:`Limits` instance that loads them; ``LIMITS``
is its live dict (``LIMITS["chats_total"]``), refreshed in place by ``get_limits().reload()``. A new limit is added
to ``DEFAULTS`` below and is then configurable the same way (``.env.example`` lists them all).

Use :func:`enforce_count` before inserting a capped row, in the same transaction as the insert::

    await enforce_count(db, Chat, "chats_total")
    await enforce_count(db, Chat, "chats_per_project", Chat.project_id == project.id)

On PostgreSQL the check holds a transaction-scoped advisory lock per capped table until the insert commits, so two
concurrent requests can never both pass a check that only one of them may (check-then-insert race). SQLite
serialises writers itself (and has no advisory locks), so there the plain count is used.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The built-in value of every limit; ``LIMIT_<NAME>`` in the environment / .env overrides it.
DEFAULTS: dict[str, int] = {
    # chats & projects
    "projects_total": 50,
    "chats_total": 500,
    "chats_per_project": 100,
    "messages_per_chat": 2000,
    "message_chars": 8000,
    "attachments_per_message": 20,
    "folder_upload_files": 2000,
    "pinned_chats": 20,
    # chat pictures (decoded bytes; the JSON request itself stays under MAX_REQUEST_SIZE_MB) and attached folders
    "chat_pictures_per_message": 6,
    "chat_picture_mb": 8,
    "chat_pictures_total_mb": 16,
    "chat_picture_max_px": 2560,
    "attached_folders_per_message": 5,
    "attached_folder_files": 1000,
    "attached_folder_mb": 500,
    # files
    "file_mb": 100,
    "versions_per_file": 50,
    "workspace_files": 20000,
    "recycle_days": 30,
    # productivity
    "notes_total": 5000,
    "todos_total": 5000,
    "reminders_total": 1000,
    "contacts_total": 5000,
    "visualizations_total": 300,
    "questions_per_visualization": 200,
    "plans_total": 500,
    "tracked_products": 100,
    "watchlist_symbols": 50,
    "knowledge_items": 5000,
    # communication (per hour / per day)
    "emails_per_hour": 20,
    "social_posts_per_day": 10,
    "blocks_per_day": 50,
    # ai / queue
    "messages_per_minute": 12,
    "messages_per_hour": 240,
    "jobs_per_minute": 30,
    "plan_steps_low": 3,
    "plan_steps_medium": 6,
    "plan_steps_high": 10,
    "plan_steps_max": 16,
    "duplicate_window_s": 8,
    # skills & memory
    "custom_skills": 100,
    "skill_file_kb": 64,
    "skill_readme_kb": 16,
    "skill_instructions_chars": 4000,
    "memories_total": 20000,
    "characters_total": 20,
    "voice_sample_min_s": 5,
    "voice_sample_max_s": 20,
    # devices & sessions
    "devices_total": 10,
    "sessions_total": 10,
    "device_commands_per_minute": 20,
    # browser
    "browser_tabs": 6,
    "downloads_mb": 200,
    # media generation
    "images_per_request": 4,
    "music_seconds_max": 240,
    "monte_carlo_paths": 5000,
    "monte_carlo_days": 1260,
    # scheduled actions ("run ipconfig on my PC in 5 minutes")
    "scheduled_tasks_total": 50,
    # deleting by chat (app/services/removals.py): things one request may delete, and how many that cannot be restored
    # (memories, notes, to-dos, reminders, contacts) go without the account password
    "delete_items_per_request": 200,
    "delete_without_password": 10,
    "model_log_mb": 10,  # a model server's log (data/logs/<name>.log) starts anew beyond this; one older log is kept
    # before the gateway's GPU goes to an image, music or GPU code model, the answers its Gemma is writing for Elvin at
    # that moment are finished first, for at most this many seconds (app/services/model_manager.py)
    "gpu_handover_wait_s": 240,
    # Elvin checks its own packages for known vulnerabilities (app/services/self_audit.py, Settings → Security)
    "self_audit_hours": 24,  # every this many hours; 0 = only when you press "Check now"
    "self_audit_first_min": 10,  # the first check this many minutes after the start
    "self_audit_timeout_s": 180,  # one whole check at most
    # resource governor (app/services/resource_governor.py): new AI jobs wait while the PC or GPU is overloaded, so
    # answers stay fast and accurate. A threshold of 0 turns that check off.
    "governor_enabled": 1,  # 0 = never hold AI jobs (the level is still shown in the top bar)
    "governor_sample_s": 2,  # seconds between two readings
    "governor_spill_busy_mb": 200,  # GPU memory spilled into system RAM: busy from this many MB ...
    "governor_spill_mb": 500,  # ... overloaded from this many MB (generation then runs many times slower)
    "governor_ram_busy_pct": 15,  # available RAM below this % of the total: busy ...
    "governor_ram_free_pct": 10,  # ... below this %: overloaded
    "governor_swap_busy_pct": 90,  # page file / swap more than this % used: busy
    "governor_cpu_pct": 90,  # CPU at or above this % ...
    "governor_cpu_busy_s": 10,  # ... for this many seconds without a break: busy ...
    "governor_cpu_overload_s": 60,  # ... for this many seconds: overloaded (0 = never overloaded by the CPU)
    "governor_slow_pct": 50,  # the main model below this % of its usual tokens/s: busy ...
    "governor_very_slow_pct": 0,  # ... below this %: overloaded (0 = off: waiting for a free model slot reads slow too)
    "governor_baseline_tps": 0,  # the main model's usual tokens/s; 0 = learnt from the last 24 h of replies
    "governor_min_tokens": 64,  # only replies at least this long measure the model's speed
    "governor_prompt_per_token": 25,  # this many prompt tokens take as long as one generated token (0 = ignore them)
    "governor_speed_samples": 2,  # the speed check needs this many recent replies ...
    "governor_speed_window_s": 300,  # ... from the last this many seconds
    "governor_raise_s": 4,  # a higher level applies after it held this many seconds
    "governor_calm_s": 20,  # the level steps down after the cause stayed away this many seconds
    "governor_busy_ai_jobs": 2,  # AI jobs running at once while busy (interactive first)
    "governor_max_wait_s": 90,  # a held interactive AI job starts anyway after this many seconds (with a warning)
    "governor_background_max_wait_s": 1800,  # a held background AI job starts anyway after this many seconds
    # scheduled actions (app/services/scheduled_tasks.py): steps one scheduled action may run
    "scheduled_task_steps": 5,
    # photo editor (image viewer -> Edit -> Save; app/routers/photo_editor.py): the edited picture's upload size in
    # MB (never above the workspace file cap), its longest side in pixels and its pixel count in megapixels
    "photo_edit_mb": 20,
    "photo_edit_max_side_px": 12000,
    "photo_edit_max_megapixels": 50,
    # AI models the assistant can command (app/services/model_registry.py)
    "ai_models_total": 20,
    "ai_model_prompt_chars": 8000,
    "ai_model_reply_chars": 12000,
    "ai_model_timeout_s": 900,
    "ai_model_response_kb": 2048,
    # web answers with sources (app/services/web_sources.py): sources kept and shown under one answer
    "web_sources_per_answer": 8,
    # built-in browser (app/services/browser/): the page sent with a chat message from the AI panel - the text kept
    # with the message, the part the model gets with that question and with later questions of the chat, and how many
    # messages back a page is still used - and the elements hidden on web sites
    "page_context_chars": 12000,
    "page_context_prompt_chars": 5000,
    "page_context_followup_chars": 2500,
    "page_context_messages": 20,
    "element_rules_total": 1000,
    "element_rules_per_site": 100,
    "browser_paste_chars": 100000,  # characters of one paste into a page of the built-in browser
    "web_compare_pages": 4,  # websites one comparison reads (app/skills/compare_tools.py); each takes 5-20 seconds
    "weather_days": 7,  # days of forecast asked from the weather service (app/services/weather.py), at most 16
    "weather_cache_minutes": 15,  # the same question about the weather is answered from memory this long
    "site_hints_total": 300,  # what worked on a web site (app/services/browser/site_hints.py): the oldest go first
    # clarifying questions (app/services/clarify.py): Elvin asks a short poll question when it cannot decide and a
    # wrong guess would matter
    "clarify_questions_per_request": 1,  # 0 = never ask, always use the best guess
    "clarify_confidence_pct": 50,  # ask when the model rates its own plan below this % (0 = ignore its rating)
    # the user's own data tables ("store my monthly budget", an uploaded sheet; app/services/data_tables.py): tables in
    # all (the tables of API keys included), rows in one table and columns in one table
    "data_tables_total": 100,
    "data_table_rows": 5000,
    "data_table_columns": 40,
    # external API (/api/ext/v1, docs/API.md). Per key - the admin can change these three for each key: requests per
    # minute and per (UTC) day, and requests in progress at once (replies still being written included). Per IP address,
    # over all keys: requests per minute, and wrong keys per 15 minutes (then the address waits for the window to end)
    "api_key_per_minute": 60,
    "api_key_per_day": 5000,
    "api_key_max_concurrent": 2,
    "api_ip_per_minute": 240,
    "api_ip_failed_keys": 10,
    "api_request_mb": 100,  # one request, its files included (never above MAX_REQUEST_SIZE_MB)
    "api_files_per_request": 10,
    "api_wait_s": 120,  # longest "wait" for a reply; the answer is 202 after that and the app asks again later
    "api_chats_per_key": 20,
    "api_memories_per_key": 2000,  # the oldest go first
    "api_storage_mb_per_key": 1024,  # files one key may have in the workspace
    "api_log_rows": 20000,  # calls kept in the API log (the oldest go first)
    # previews of the links in a reply (app/services/link_previews.py): cards and video players under one reply, the
    # largest picture fetched for a card, the largest .mp4 / .webm played from its site, and how many previews are kept
    "link_previews_per_message": 3,  # 0 = no previews at all
    "link_preview_image_mb": 5,
    "link_preview_video_mb": 500,
    "link_previews_cached": 500,  # the oldest go first
    # "Block this sender?" cards Elvin may open by itself per day (app/services/people.py)
    "block_cards_per_day": 5,
}

ENV_PREFIX = "LIMIT_"


class Limits:
    """The single place limits are read from (a process-wide singleton: ``Limits() is Limits()``). Values come from
    ``LIMIT_<NAME>`` environment variables (``.env`` is loaded into the environment at startup by app.core.config),
    falling back to :data:`DEFAULTS`. A value that is not a whole number >= 0 is ignored with a warning."""

    _instance: Limits | None = None
    _guard = threading.Lock()

    def __new__(cls) -> Limits:
        with cls._guard:
            if cls._instance is None:
                inst = super().__new__(cls)
                inst.values = {}
                inst.overridden = {}
                inst.reload()
                cls._instance = inst
            return cls._instance

    values: dict[str, int]
    overridden: dict[str, int]

    def reload(self) -> dict[str, int]:
        """Re-read the environment. Updates :data:`LIMITS` in place, so every module that imported it sees the new
        values."""
        try:
            from app.core.config import load_env_file

            load_env_file()  # values already in the environment win, as at startup
        except Exception:  # limits must load even without the config module (tools, tests)
            logger.debug(".env not reloaded", exc_info=True)
        fresh: dict[str, int] = {}
        overridden: dict[str, int] = {}
        for name, default in DEFAULTS.items():
            raw = os.environ.get(ENV_PREFIX + name.upper())
            value = default
            if raw is not None and raw.strip():
                try:
                    value = int(raw.strip().replace("_", ""))
                    if value < 0:
                        raise ValueError(value)
                    overridden[name] = value
                except ValueError:
                    logger.warning("%s%s=%r is not a whole number >= 0 - using %d", ENV_PREFIX, name.upper(), raw,
                                   default)
                    value = default
            fresh[name] = value
        self.values.clear()
        self.values.update(fresh)
        self.overridden = overridden
        return self.values

    def get(self, name: str) -> int:
        return self.values[name]

    def env_lines(self) -> list[str]:
        """``LIMIT_<NAME>=<default>`` for every limit (the .env.example section)."""
        return [f"# {ENV_PREFIX}{name.upper()}={value}" for name, value in DEFAULTS.items()]


def get_limits() -> Limits:
    return Limits()


#: name -> value, live (see :class:`Limits`). Code reads ``LIMITS["name"]`` or :func:`limit`.
LIMITS: dict[str, int] = get_limits().values


class LimitExceeded(HTTPException):
    def __init__(self, name: str, limit: int, what: str | None = None) -> None:
        super().__init__(status_code=409, detail=f"Limit reached: {what or name.replace('_', ' ')} (max {limit}).")
        self.name = name
        self.limit = limit


def limit(name: str) -> int:
    return LIMITS[name]


def advisory_key(scope: str) -> int:
    """A stable signed 64-bit key for ``pg_advisory_xact_lock`` (one per capped table)."""
    return int.from_bytes(hashlib.sha256(f"elvin-ace:limit:{scope}".encode()).digest()[:8], "big", signed=True)


def _dialect(db: AsyncSession) -> str:
    bind = getattr(db, "bind", None)
    try:
        return bind.dialect.name if bind is not None else ""
    except AttributeError:
        return ""


async def serialize_inserts(db: AsyncSession, model: Any) -> None:
    """PostgreSQL: wait for (then hold, until this transaction ends) the advisory lock of ``model``'s table, so
    concurrent check-then-insert transactions on that table run one after another. One lock per table (not per
    limit) keeps two limits on the same table from ever deadlocking each other. No-op elsewhere."""
    if _dialect(db) != "postgresql":
        return
    scope = getattr(model, "__tablename__", None) or getattr(model, "name", None) or str(model)
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": advisory_key(str(scope))})


async def enforce_count(db: AsyncSession, model: Any, name: str, *where: Any, what: str | None = None) -> int:
    """Raise :class:`LimitExceeded` when ``count(model WHERE ...) >= LIMITS[name]``; returns the current count.
    Call it in the transaction that inserts the row (PostgreSQL: race-free, see the module docstring)."""
    await serialize_inserts(db, model)
    stmt = select(func.count()).select_from(model)
    for clause in where:
        stmt = stmt.where(clause)
    count = int((await db.execute(stmt)).scalar_one())
    if count >= LIMITS[name]:
        raise LimitExceeded(name, LIMITS[name], what)
    return count


def plan_steps_for(effort: str) -> int:
    return LIMITS.get(f"plan_steps_{effort}", LIMITS["plan_steps_medium"])
