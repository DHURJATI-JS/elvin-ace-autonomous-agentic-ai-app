"""``models.*`` tools: delegate to the other AI models and agents the user registered (app/services/model_registry.py).

* ``models.list`` - what is registered, what each one is good at, where it runs and whether asking it needs approval.
* ``models.ask(name, prompt, folder?)`` - send one prompt; returns the answer (capped) and a log of the steps.

Approval (the exact prompt is shown, nothing leaves before the user says yes):

* a **local API** model (localhost / LAN, added by the user) runs at once;
* a **cloud API** model, a **CLI** on a device and a desktop **app** ask first. The planner asks before the step
  (``CALL_RULES["models.ask"]``, registered below) and re-runs it approved; every other caller (the
  ``model-delegation`` skill handler, the API) gets a stand-alone approval (kind ``models.ask``) whose executor queues
  ONE ``models.delegate`` job. That job runs the call and posts the answer, with its steps, into the chat the request
  came from. The approval is bound to that job and to the exact target (endpoint + model, or device + command +
  folder): an entry edited after the dialog asks again. A CLI run records the device approval as approved through
  this one (no second dialog) and still goes through the device's allow-list and local policy.

Data flow (``app.skills.tools.FLOWS``): ``models.ask`` is a sink whose result may hold private data (a CLI reads the
user's code), ``models.list`` reads the user's registry. Both rows - and the per-call rule - are registered here at
import because app/skills/tools.py is a shared file (the report asks to move them there).
"""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy import update

from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.services import model_registry as reg
from app.services.approvals import approval_executor, create_approval
from app.services.queue import JobContext, enqueue, job_handler
from app.services.startup import on_startup
from app.skills.tools import (
    CALL_RULES,
    EGRESS,
    FLOWS,
    PRIVATE,
    READ,
    TOOLS,
    Flow,
    ToolContext,
    ToolError,
    planner_preapproval,
    same_call,
    tool,
)
from app.skills.tools import call as tool_call

logger = logging.getLogger(__name__)

APPROVAL_KIND = "models.ask"
JOB_KIND = "models.delegate"
#: Upper bound of the tool schema; the live cap is ``LIMIT_AI_MODEL_PROMPT_CHARS`` (checked in the tool).
PROMPT_SCHEMA_MAX = 32000
_RETRYABLE = {429, 502, 503, 504}

FLOWS.setdefault("models.list", Flow(PRIVATE, READ))
FLOWS.setdefault("models.ask", Flow(PRIVATE, EGRESS))

#: name / alias (normalised) -> does asking it need approval. Filled from the registry (startup, every list / ask /
#: change); the planner's per-call rule reads it synchronously. A name missing here is not gated by the planner,
#: but the tool itself still asks before anything leaves (fail closed).
_GATE: dict[str, tuple[bool, str]] = {}


def refresh_gate(entries: list[Any]) -> None:
    fresh: dict[str, tuple[bool, str]] = {}
    for entry in entries:
        if not entry.enabled:
            continue
        info = (reg.needs_approval(entry), reg.where_label(entry))
        for name in [entry.name, *(entry.aliases or [])]:
            fresh[reg.norm_name(name)] = info
    _GATE.clear()
    _GATE.update(fresh)


async def refresh_gate_from_db() -> None:
    try:
        async with get_sessionmaker()() as db:
            refresh_gate(await reg.all_entries(db))
            await db.commit()
    except Exception:  # the cache only spares a dialog round trip: never break a caller
        logger.debug("could not refresh the model gate cache", exc_info=True)


def _ask_rule(args: dict[str, Any]) -> str | None:
    found = _GATE.get(reg.norm_name(args.get("name")))
    if found is None or not found[0]:
        return None
    return f"it sends your prompt to {found[1]} - nothing leaves before you approve"


CALL_RULES.setdefault("models.ask", (_ask_rule, "prompts to cloud APIs, CLIs on devices and desktop apps"))


@on_startup
async def _warm_gate(settings: Any) -> None:
    await refresh_gate_from_db()


def model_names() -> list[str]:
    """Names and aliases of the registered models, for the patterns of the skill model-delegation: "ask codex to ..."
    is a request for a model, "ask my mum to ..." never is."""
    return list(_GATE)


# =========================================================================== helpers
async def _say(ctx: ToolContext, message: str) -> None:
    try:
        await ctx.say(message)
    except Exception:  # progress must never break a tool
        logger.debug("progress callback failed", exc_info=True)


def _call_args(name: str, prompt: str, folder: str | None, fallback: str = "none") -> dict[str, Any]:
    args = {"name": name, "prompt": prompt, "folder": folder, "fallback": fallback if fallback != "none" else None}
    return {k: v for k, v in args.items() if v is not None}


#: ``name`` of models.ask that means "the registered model that fits this prompt best".
BEST = "best"


async def best_entry(entries: list[Any], prompt: str) -> Any:
    """The available model whose description fits the prompt best. Models that answer without asking (on your own
    network) come first; only when there is none is it a cloud model, a CLI or an app, which then asks you as always."""
    from app.services import vectors
    from app.services.task_patterns import keywords_of

    usable = [e for e in entries if _available(e)[0]]
    if not usable:
        raise reg.RegistryError("No other AI model is registered and available. Add one under Settings → AI models the "
                                "assistant can command.", status=404)
    free = [e for e in usable if not reg.needs_approval(e)] or usable
    texts = [f"{e.name}: {e.description or ''}" for e in free]
    asked, *known = await vectors.embed_documents_bounded([prompt[:1500], *texts])
    words = set(keywords_of(prompt, 60))
    fits = [(vectors.cosine(asked, vec) if asked and vec else 0.0) + 0.2 * len(words & set(keywords_of(text, 60)))
            for vec, text in zip(known, texts, strict=True)]
    return free[max(range(len(free)), key=lambda i: (fits[i], -i))]


async def _own_answer(ctx: ToolContext, name: str, prompt: str, why: str) -> dict[str, Any]:
    """Elvin's own model answers the prompt instead of a registered one, and the result says so."""
    from app.services.llm_router import EFFORTS, LLMUnavailable, StreamBroken, get_router

    note = f"{'No other AI model' if reg.norm_name(name) == BEST else name} could be used ({why.rstrip('.')}). " \
           "Elvin's own model answered instead - tell the user."
    await _say(ctx, f"{name} cannot be used - asking Elvin's own model instead…")
    try:
        res = await get_router().chat([{"role": "user", "content": prompt}], route="general",
                                      effort=ctx.effort if ctx.effort in EFFORTS else "medium")
    except (LLMUnavailable, StreamBroken) as exc:
        return {"ok": False, "retryable": False, "error": f"{why} Elvin's own model is not reachable either: {exc}"}
    answer, truncated = reg.cap_text(res.text.strip())
    if not answer:
        return {"ok": False, "retryable": False, "error": f"{why} Elvin's own model sent no text back either."}
    return {"ok": True, "done": True, "note": note, "fallback": True, "model": "Elvin's own model", "answer": answer,
            "truncated": truncated}


async def own_preapproval(ctx: ToolContext | None, args: dict[str, Any], entry: Any) -> int | None:
    """The stand-alone ``models.ask`` approval for exactly this call, while ITS ``models.delegate`` job runs it.
    Bound to that one job (idempotency key ``models-ask-<id>``), so an approval is used once, and to where the
    prompt goes: an entry whose endpoint, device or folder changed since the dialog asks again."""
    extra = (ctx.extra if ctx is not None else None) or {}
    approval_id = extra.get("approval_id")
    if extra.get("approved") is not True or not isinstance(approval_id, int) or isinstance(approval_id, bool) \
            or not getattr(ctx, "job_id", None):
        return None
    from app.models.jobs import Job

    async with get_sessionmaker()() as db:
        appr = await db.get(Approval, approval_id)
        job = await db.get(Job, ctx.job_id)
        await db.commit()
    if appr is None or appr.kind != APPROVAL_KIND or appr.status not in ("approved", "executed"):
        return None
    payload = appr.payload or {}
    if payload.get("tool") != "models.ask" or not isinstance(payload.get("args"), dict) \
            or not same_call("models.ask", payload["args"], args):
        return None
    if payload.get("entry_id") != entry.id or payload.get("target") != reg.target_of(entry):
        return None
    if job is None or job.idempotency_key != f"models-ask-{approval_id}":
        return None
    return int(appr.id)


def _inside(folder: str, root: str) -> bool:
    """Is ``folder`` the entry's allowed folder or below it (Windows or POSIX paths; ".." refused earlier)?"""
    def norm(path: str) -> str:
        text = path.strip().replace("\\", "/").rstrip("/")
        return text.lower() if re.match(r"^[A-Za-z]:", text) else text

    a, b = norm(folder), norm(root)
    return bool(b) and (a == b or a.startswith(b + "/"))


def _available(entry: Any) -> tuple[bool, str]:
    if not entry.enabled:
        return False, "turned off in Settings"
    if entry.kind == "cli" and not reg.is_claude(entry.command or []):
        from app.services import devices as dsvc

        if "run_cli" not in dsvc.ACTIONS:
            return False, ("running this CLI needs the device agent's run_cli action, which is not available yet "
                           "(Claude Code entries work today)")
    if entry.kind == "app" and "device.operate" not in TOOLS:
        return False, "driving desktop apps (device.operate) is not available yet"
    return True, ""


# =========================================================================== models.list
@tool("models.list", "List the other AI models and agents the user registered (Codex, Gemini, a local llama, Claude "
      "Code ...): name, aliases, what each is good at, where it runs and whether asking it needs approval.",
      category="models", risk="low", params={"type": "object", "properties": {}, "additionalProperties": False})
async def models_list(ctx: ToolContext) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        entries = await reg.all_entries(db)
        await db.commit()
    refresh_gate(entries)
    items = []
    for entry in entries:
        ok, why = _available(entry)
        items.append({"name": entry.name, "aliases": list(entry.aliases or []), "kind": entry.kind,
                      "good_at": entry.description, "where": reg.where_label(entry),
                      "needs_approval": reg.needs_approval(entry), "available": ok, "reason": why or None})
    if not items:
        return {"ok": True, "count": 0, "models": [],
                "message": "No other AI models are registered yet. Add them under Settings → AI models the assistant "
                           "can command (presets: Claude Code, Codex CLI, Gemini CLI, Ollama, an OpenAI-compatible "
                           "URL)."}
    summary = "; ".join(f"{i['name']} ({i['kind']}, {'available' if i['available'] else 'not available'}): "
                        f"{i['good_at'] or 'no description'}" for i in items)
    return {"ok": True, "count": len(items), "models": items, "summary": summary[:2000]}


# =========================================================================== models.ask
@tool("models.ask", "Delegate a task to another AI model or agent the user registered (see models.list): sends the "
      "prompt and returns its answer with a log. Cloud APIs, CLIs on devices and desktop apps ask the user first "
      "(showing the exact prompt); local API models answer at once. name 'best' = the registered model that fits the "
      "prompt best. fallback 'app' = Elvin's own model answers when that one cannot. folder = working folder of a CLI "
      "(inside its allowed folder).", category="models", risk="medium",
      params={"type": "object", "properties": {
          "name": {"type": "string", "minLength": 1, "maxLength": 60,
                   "description": "Registered name or alias, e.g. 'codex', 'gemini', 'local llama' - or 'best'"},
          "prompt": {"type": "string", "minLength": 1, "maxLength": PROMPT_SCHEMA_MAX,
                     "description": "Exactly what to send to that model (self-contained: it cannot see this chat)"},
          "folder": {"type": "string", "minLength": 1, "maxLength": 400,
                     "description": "CLI models only: the working folder (default: the entry's allowed folder)"},
          "fallback": {"enum": ["none", "app"], "default": "none",
                       "description": "app: when the model is not registered, not available or does not answer, "
                                      "Elvin's own model answers and the result says so"}},
          "required": ["name", "prompt"], "additionalProperties": False})
async def models_ask(ctx: ToolContext, name: str, prompt: str, folder: str | None = None,
                     fallback: str = "none") -> dict[str, Any]:
    result = await _ask_registered(ctx, name, prompt, folder, fallback)
    if result.get("ok") or result.get("pending_approval") or fallback != "app":
        return result
    return await _own_answer(ctx, name, prompt, str(result.get("error") or "it did not answer"))


async def _ask_registered(ctx: ToolContext, name: str, prompt: str, folder: str | None,
                          fallback: str) -> dict[str, Any]:
    args = _call_args(name, prompt, folder, fallback)
    top = reg.limit("ai_model_prompt_chars")
    if len(prompt) > top:
        return {"ok": False, "retryable": False,
                "error": f"The prompt has {len(prompt)} characters; at most {top} may be sent "
                         "(LIMIT_AI_MODEL_PROMPT_CHARS). Summarise it first."}
    try:
        async with get_sessionmaker()() as db:
            entries = await reg.all_entries(db)
            entry = None if reg.norm_name(name) == BEST else await reg.find_entry(db, name)
            await db.commit()
        if entry is None:  # from here on it is that model, by its name: an approval shows and binds it
            entry = await best_entry(entries, prompt)
            args["name"] = entry.name
    except reg.RegistryError as exc:
        return {"ok": False, "retryable": False, "error": str(exc)}
    refresh_gate(entries)
    ok, why = _available(entry)
    if not ok:
        return {"ok": False, "unavailable": True, "retryable": False, "model": entry.name,
                "error": f"{entry.name} cannot be used: {why}."}
    if folder is not None and entry.kind != "cli":
        return {"ok": False, "retryable": False, "error": "folder is only for CLI models."}
    via: int | None = None
    if reg.needs_approval(entry):
        via = await planner_preapproval(ctx, "models.ask", args) or await own_preapproval(ctx, args, entry)
        if via is None:
            return await _ask_user(ctx, entry, args)
    if entry.kind == "api":
        result = await reg.ask_api(entry, prompt, step=ctx.say if ctx.step else None)
    elif entry.kind == "cli":
        result = await _ask_cli(ctx, entry, prompt, folder or entry.folder, via)
    else:
        result = await _ask_app(ctx, entry, prompt)
    result.update(model=entry.name, kind=entry.kind, where=reg.where_label(entry))
    if via is not None:
        result["approval_ref"] = via  # not "approval_id": the planner reads that key as "still pending"
    if result.get("ok"):
        try:
            async with get_sessionmaker()() as db:
                await reg.touch(db, entry.id)
        except Exception:  # bookkeeping only
            logger.debug("could not record the last use of %s", entry.name, exc_info=True)
    return result


async def _ask_user(ctx: ToolContext, entry: Any, args: dict[str, Any]) -> dict[str, Any]:
    where = reg.where_label(entry)
    lines = [f"The AI wants to send this prompt to **{entry.name}** ({where}).",
             "The prompt is shown below exactly as it would be sent."]
    if entry.kind == "api":
        lines.append(f"Endpoint: `{entry.base_url}`, model `{entry.model}`. It leaves this computer: the provider "
                     "receives and may store it under its own terms.")
    elif entry.kind == "cli":
        lines.append(f"`{entry.command[0]}` runs on {entry.device or 'this device'} in "
                     f"`{args.get('folder') or entry.folder}` and may read or change files there (the device's own "
                     "policy still applies).")
    else:
        lines.append(f"Elvin types it into {entry.app} on {entry.device or 'this device'} and sends it.")
    lines.append("Nothing is sent unless you approve.")
    payload = {"tool": "models.ask", "args": dict(args), "user_id": ctx.user_id, "entry_id": entry.id, "where": where,
               "target": reg.target_of(entry)}
    appr = await create_approval(APPROVAL_KIND, f"Ask {entry.name}"[:200], "\n\n".join(lines), payload=payload,
                                 preview={"text": args["prompt"]}, risk="high" if entry.kind == "cli" else "medium",
                                 job_id=None, chat_id=ctx.chat_id, skill=ctx.skill, user_id=ctx.user_id,
                                 ttl_s=6 * 3600)
    await _say(ctx, f"Waiting for your approval: Ask {entry.name}")
    return {"ok": False, "done": False, "pending_approval": True, "status": "awaiting_approval",
            "approval_id": appr.id, "model": entry.name, "where": where,
            "message": f"Asked for your approval to send the prompt to {entry.name} ({where}). Nothing has been "
                       "sent yet - the answer appears in this chat once you approve."}


# --------------------------------------------------------------------------- CLI on a device
async def _ask_cli(ctx: ToolContext, entry: Any, prompt: str, folder: str, via: int | None) -> dict[str, Any]:
    from app.services import devices as dsvc

    if not _inside(folder, entry.folder) or ".." in re.split(r"[\\/]", folder):
        return {"ok": False, "retryable": False,
                "error": f"{folder} is outside the folder {entry.name} may work in ({entry.folder})."}
    try:
        argv, stdin = reg.build_argv(entry.command, prompt, entry.prompt_via)
    except reg.RegistryError as exc:
        return {"ok": False, "retryable": False, "error": str(exc)}
    timeout = max(30, min(3600, int(entry.timeout_s)))
    if reg.is_claude(entry.command):
        action, action_args = "claude_code", {"folder": folder, "instruction": prompt, "timeout_s": timeout}
    elif "run_cli" in dsvc.ACTIONS:
        action, action_args = "run_cli", {"argv": argv, "folder": folder, "timeout_s": timeout}
        if stdin is not None:
            action_args["stdin"] = stdin
    else:
        return {"ok": False, "unavailable": True, "retryable": False,
                "error": f"Running {entry.command[0]} on a device needs the device agent's run_cli action, which is "
                         "not available yet. Claude Code entries work today."}
    if via is None:  # needs_approval() is always true for CLIs: never run one unapproved
        return {"ok": False, "retryable": False, "error": "running a CLI on a device needs your approval"}
    await _say(ctx, f"Running {entry.command[0]} on {entry.device or 'this device'} in {folder}…")
    return await run_on_device(ctx, entry.device or "this device", action, action_args, via)


async def run_on_device(ctx: ToolContext, ref: str, action: str, args: dict[str, Any], via: int) -> dict[str, Any]:
    """Send one approved command (approval ``via``, already decided) through the device command channel and wait for
    the result. The device service still checks the allow-list, the device's capabilities and its local policy."""
    from app.services import devices as dsvc
    from app.skills import device_tools

    origin = await device_tools.chat_origin(ctx) if dsvc.is_self_ref(ref) else None
    try:
        async with get_sessionmaker()() as db:
            device = await dsvc.resolve_device(db, ref, origin=origin)
            await db.commit()
        await _say(ctx, f"Connecting to device {device.name}…")
        appr = await dsvc.record_preapproved(device, action, args, via_approval_id=via, chat_id=ctx.chat_id,
                                             skill=ctx.skill)
        cmd = await dsvc.execute_approved(appr, user_id=ctx.user_id, wait=True,
                                          on_progress=ctx.say if ctx.step else None)
    except dsvc.DeviceError as exc:
        return {"ok": False, "error": exc.detail, "retryable": exc.status_code in _RETRYABLE}
    status = cmd.get("status")
    data = cmd.get("result") if isinstance(cmd.get("result"), dict) else {}
    async with get_sessionmaker()() as db:
        await db.execute(update(Approval).where(Approval.id == appr.id, Approval.status == "approved")
                         .values(status="executed" if status == "ok" else "failed",
                                 result={"ok": status == "ok", "status": status, "command_id": cmd.get("id")}))
        await db.commit()
    log = [str(line)[:300] for line in (data.get("tail") or [])][-20:]
    if status != "ok":
        return {"ok": False, "status": status, "device": device.name, "command_id": cmd.get("id"), "log": log,
                "error": str(cmd.get("error") or status)[:1000], "retryable": False}
    answer = data.get("result") if action == "claude_code" else data.get("stdout")
    text, truncated = reg.cap_text(str(answer or cmd.get("summary") or "").strip())
    out: dict[str, Any] = {"ok": True, "done": True, "device": device.name, "command_id": cmd.get("id"),
                           "answer": text, "truncated": truncated, "log": log}
    if action == "run_cli" and data.get("stderr"):
        out["stderr"] = str(data["stderr"])[-2000:]
    if cmd.get("id"):
        out["artifacts"] = [{"type": "link", "url": f"/api/devices/commands/{int(cmd['id'])}/output",
                             "title": f"Full output on {device.name}"}]
    return out


# --------------------------------------------------------------------------- desktop app
async def _ask_app(ctx: ToolContext, entry: Any, prompt: str) -> dict[str, Any]:
    t = TOOLS.get("device.operate")
    if t is None:
        return {"ok": False, "unavailable": True, "retryable": False,
                "error": "Driving desktop apps (device.operate) is not available yet."}
    props = t.params.get("properties") or {}
    wanted = {"goal": f"Send the prompt to {entry.app} and read its full reply", "app": entry.app, "text": prompt,
              "submit": True, "device": entry.device or "this device"}
    try:
        result = await tool_call("device.operate", ctx, {k: v for k, v in wanted.items() if k in props})
    except ToolError as exc:
        return {"ok": False, "retryable": False, "error": str(exc)[:500]}
    if not isinstance(result, dict):
        result = {"ok": True, "answer": str(result)}
    answer = next((result.get(k) for k in ("reply", "answer", "text", "summary") if isinstance(result.get(k), str)),
                  "")
    text, truncated = reg.cap_text(answer)
    return {**result, "answer": text, "truncated": truncated}


# =========================================================================== after a stand-alone approval
@approval_executor(APPROVAL_KIND)
async def _approved(db: Any, appr: Approval) -> dict[str, Any]:
    """The user approved: queue ONE job that sends the prompt and posts the answer into the chat."""
    payload = appr.payload or {}
    args = payload.get("args")
    if payload.get("tool") != "models.ask" or not isinstance(args, dict):
        return {"ok": False, "error": "the approved request is not valid any more - nothing was sent"}
    job_id = await enqueue(JOB_KIND, {"approval_id": appr.id}, title=f"Ask {str(args.get('name'))[:60]}",
                           chat_id=appr.chat_id, user_id=payload.get("user_id"),
                           idempotency_key=f"models-ask-{appr.id}", enforce_limit=False)
    return {"ok": True, "queued": True, "job_id": job_id,
            "message": "Approved - sending the prompt now; the answer appears in the chat."}


@job_handler(JOB_KIND, lane="interactive", timeout_s=3700, max_attempts=1, title="Ask another AI model")
async def delegate_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    approval_id = payload.get("approval_id")
    if not isinstance(approval_id, int) or isinstance(approval_id, bool):
        return {"ok": False, "error": "no approval"}
    async with get_sessionmaker()() as db:
        appr = await db.get(Approval, approval_id)
        await db.commit()
    if appr is None or appr.kind != APPROVAL_KIND or appr.status not in ("approved", "executed"):
        await ctx.log("The approval is missing or was not approved - nothing was sent", level="warn")
        return {"ok": False, "error": "approval not found or not approved"}
    data = appr.payload or {}
    args = dict(data.get("args") or {})
    tctx = ToolContext(job_id=ctx.job_id, chat_id=appr.chat_id, user_id=data.get("user_id") or ctx.user_id,
                       skill=appr.skill, log=ctx.log, step=ctx.step, progress=ctx.progress,
                       extra={"approved": True, "approval_id": appr.id})
    try:
        result = await tool_call("models.ask", tctx, args)
    except ToolError as exc:
        result = {"ok": False, "error": str(exc)[:500]}
    await ctx.step(f"{'Answer received' if result.get('ok') else 'Failed'} - posting it in the chat")
    message_id = await post_to_chat(appr.chat_id, ctx.job_id, args, result) if appr.chat_id else None
    return {"ok": bool(result.get("ok")), "model": result.get("model"), "error": result.get("error"),
            "truncated": result.get("truncated"), "message_id": message_id}


def answer_text(args: dict[str, Any], result: dict[str, Any]) -> str:
    """The chat message for a delegated call (the job's steps are shown under it)."""
    name = result.get("model") or args.get("name") or "the model"
    where = f" ({result['where']})" if result.get("where") else ""
    if result.get("pending_approval"):
        return (f"⚠️ Nothing was sent to **{name}**: its settings changed after you approved, so it now goes to "
                f"{result.get('where') or 'another place'}. Approve the new request if that is right.")
    if not result.get("ok"):
        return f"❌ Asking **{name}**{where} failed: {result.get('error') or 'unknown error'}"
    note = "\n\n_(The answer was cut at the length limit - LIMIT_AI_MODEL_REPLY_CHARS.)_" if result.get("truncated") \
        else ""
    return f"**{name}**{where} answered:\n\n{result.get('answer') or ''}{note}"


async def post_to_chat(chat_id: int, job_id: str | None, args: dict[str, Any], result: dict[str, Any]) -> int | None:
    from app.models.chat import Chat
    from app.services import chat_service
    from app.services.realtime import sync

    try:
        async with get_sessionmaker()() as db:
            chat = await db.get(Chat, chat_id)
            if chat is None:
                return None
            msg = await chat_service.add_message(
                db, chat, "assistant", answer_text(args, result), status="done", job_id=job_id,
                meta={"source": "models.ask", "model": result.get("model") or args.get("name"),
                      "approval_ref": result.get("approval_ref"), "artifacts": result.get("artifacts") or []})
            await db.commit()
            data, chat_data = chat_service.message_dict(msg), chat_service.chat_dict(chat)
        await sync(None, "message", "create", data["id"], data)
        await sync(None, "chat", "update", chat_id, chat_data)
        return int(data["id"])
    except Exception:  # a full or deleted chat must not lose the job's result (it stays in the job)
        logger.warning("could not post the delegated answer in chat %s", chat_id, exc_info=True)
        return None


def _load_handler() -> None:
    try:
        import app.skills.handlers.model_delegation  # noqa: F401 - registers @skill_handler("model-delegation")
    except Exception:  # a broken handler must not break the tools
        logger.exception("could not load the model-delegation skill handler")


_load_handler()
