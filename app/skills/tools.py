"""Tool registry: the atomic capabilities skills and the planner can use.

Register a tool anywhere (feature services do this at import time; app/skills is autoloaded)::

    from app.skills.tools import tool, ToolContext

    @tool("image.generate", "Generate images with FLUX", risk="low", params={
        "type": "object", "properties": {"prompt": {"type": "string"}, "count": {"type": "integer"}},
        "required": ["prompt"], "additionalProperties": False})
    async def image_generate(ctx: ToolContext, prompt: str, count: int = 1) -> dict: ...

Rules
* ``params`` is a strict JSON Schema; arguments are validated before the call.
* ``risk``: low | medium | high | critical. ``confirm=True`` (or risk high/critical) means the planner must get the
  user's approval first (app/services/approvals.py) - e.g. sending, deleting, posting, power actions, blocking.
* Per-call rules (:data:`CALL_RULES`): some tools are only risky with some arguments (``extension.command`` page.type
  with submit, ``browser.press`` Enter, uploads...). The planner asks before such a call and the tool itself asks
  every other caller (:func:`ask_approval`, non-blocking); a decided approval for exactly this call
  (:func:`preapproval`) is never asked twice.
* :data:`FLOWS` classifies every tool for the planner's data-flow rules (private sources, public sources, sinks).
* ``feature`` names an optional runtime ("image", "music", "voice", "stt", "browser"); unavailable features make
  the tool report itself unavailable instead of failing.
* Tools return JSON-serialisable dicts; ``{"artifacts": [...]}`` entries are shown in the chat (images, audio,
  files, charts, links). They must NEVER claim success they did not achieve.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import jsonschema

logger = logging.getLogger(__name__)


@dataclass
class ToolContext:
    """What a tool gets: who/where it runs and helpers to report progress."""

    job_id: str | None = None
    chat_id: int | None = None
    user_id: int | None = None
    skill: str | None = None
    effort: str = "medium"
    log: Callable[[str], Awaitable[None]] | None = None
    step: Callable[[str], Awaitable[None]] | None = None
    progress: Callable[[float, str | None], Awaitable[None]] | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    async def say(self, message: str) -> None:
        if self.step:
            await self.step(message)


def user_text(ctx: ToolContext | None) -> str:
    """The user's message a tool works for ("" when it runs on its own)."""
    extra = ctx.extra if ctx is not None and isinstance(ctx.extra, dict) else {}
    return str(extra.get("user_text") or "")


ToolFn = Callable[..., Awaitable[dict[str, Any]]]


@dataclass
class Tool:
    name: str
    description: str
    fn: ToolFn
    params: dict[str, Any]
    risk: str = "low"
    confirm: bool = False
    feature: str | None = None
    category: str = "general"

    @property
    def needs_approval(self) -> bool:
        return self.confirm or self.risk in ("high", "critical")

    @property
    def gate_note(self) -> str:
        """What the per-call rule asks for (planner prompt: "[asks approval for <note>]"), "" without a rule."""
        rule = CALL_RULES.get(self.name)
        return rule[1] if rule else ""

    def approval_reason(self, args: dict[str, Any] | None) -> str | None:
        """Why THIS call needs the user's approval: always for confirm/high-risk tools, else the tool's per-call
        rule (:data:`CALL_RULES`). None = it does not."""
        if self.needs_approval:
            return "this action always needs your approval"
        return call_rule_reason(self.name, args)

    def public(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "params": self.params, "risk": self.risk,
                "confirm": self.needs_approval, "asks_approval_for": self.gate_note or None,
                "feature": self.feature, "category": self.category}


TOOLS: dict[str, Tool] = {}


def tool(name: str, description: str, *, params: dict[str, Any] | None = None, risk: str = "low",
         confirm: bool = False, feature: str | None = None, category: str = "general") -> Callable[[ToolFn], ToolFn]:
    schema = params or {"type": "object", "properties": {}, "additionalProperties": False}
    jsonschema.Draft202012Validator.check_schema(schema)

    def deco(fn: ToolFn) -> ToolFn:
        if name in TOOLS and TOOLS[name].fn is not fn:
            logger.debug("tool %s re-registered", name)
        TOOLS[name] = Tool(name, description, fn, schema, risk, confirm, feature, category)
        return fn
    return deco


class ToolError(RuntimeError):
    pass


def available(name: str) -> tuple[bool, str]:
    t = TOOLS.get(name)
    if t is None:
        return False, f"unknown tool {name}"
    if t.feature:
        from app.services.model_manager import get_manager

        status = get_manager().feature_status().get(t.feature)
        if status is not None and not status["available"]:
            return False, status["reason"]
    return True, ""


def without_nulls(args: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """A model writes ``"text": null`` for an argument it leaves out. That failed the whole step (live, 2026-12-20:
    "None is not of type 'string'"): an empty argument is left out instead, unless the tool takes null."""
    props = schema.get("properties") or {}

    def takes_null(spec: dict[str, Any]) -> bool:
        kind = spec.get("type")
        return "null" in (kind if isinstance(kind, list) else [kind]) or None in (spec.get("enum") or ())

    return {k: v for k, v in args.items() if v is not None or k not in props or takes_null(props[k])}


async def call(name: str, ctx: ToolContext, args: dict[str, Any] | None = None) -> dict[str, Any]:
    t = TOOLS.get(name)
    if t is None:
        raise ToolError(f"unknown tool: {name}")
    ok, why = available(name)
    if not ok:
        return {"ok": False, "unavailable": True, "error": why}
    args = without_nulls(dict(args or {}), t.params)
    try:
        jsonschema.validate(args, t.params)
    except jsonschema.ValidationError as exc:
        raise ToolError(f"bad arguments for {name}: {exc.message}") from exc
    from app.services import api_scope

    return await api_scope.run_tool(t, ctx, args)  # in the chat of an API key its policy decides, here and only here


def catalog(names: list[str] | None = None) -> list[dict[str, Any]]:
    return [t.public() for n, t in sorted(TOOLS.items()) if names is None or n in names]


# =================================================================================== data-flow classes
class Flow(NamedTuple):
    source: str | None  # "private" | "public" | None (the result only echoes the call's own arguments)
    effect: str  # "read" | "write" | "memory" | "egress"


PRIVATE, PUBLIC = "private", "public"
READ, WRITE, MEMORY, EGRESS = "read", "write", "memory", "egress"

#: How data moves through every tool - the planner's boundary against prompt injection and data exfiltration
#: (app/services/planner.py ``PlanRun.gate_reason``). ONE row per tool: ``(source, effect)``.
#:
#: source "private": the result can hold the user's private data - mail, social chats, files, notes, to-dos,
#:                   contacts, memories and the knowledge base, the user's real browser (extension), the built-in
#:                   browser (its tabs can be signed in), device screens / OCR / command output, transcripts.
#:        "public":  public web data (search results, public pages, news, market quotes). Reading it does NOT taint
#:                   later steps, so "search, then fetch the top result" runs without a prompt.
#:        None:      the result only echoes the call's own arguments (private only if they came from private data).
#: effect "read":    no side effect (safe to run whoever planned it).
#:        "write":   changes data inside the app only (files, notes, to-dos, generated media, settings).
#:        "memory":  writes long-term memory / the knowledge base, which is read back into future prompts.
#:        "egress":  a SINK - the arguments leave the machine or act for the user: URLs, web searches, typing,
#:                   clicking, uploads, messages, device input, launching apps, coding agents.
#: Rules built on it: a sink whose rendered arguments carry data templated from a private (tainted) step asks
#: first; memory writes templated from step outputs ask first; steps added by the reflection round only run
#: unasked when they are "read", or a public read while no private output was seen in the run. A tool missing
#: here counts as a sink with an unknown source (fail closed); tests/test_security_gates.py checks every built-in
#: tool has a row. Market and news tools call fixed data providers (the model cannot choose where data goes).
_FLOW_ROWS: dict[str, tuple[str | None, str]] = {
    # skills / research
    "answer.compose": (None, READ),
    "api.find_alternative": (PUBLIC, EGRESS),  # the task text goes to a web search
    "skills.search": (PUBLIC, READ),
    "docs.search": (PUBLIC, READ),  # the app's own documentation (/help), never the user's data
    "skills.create": (None, WRITE),
    "skills.load": (None, WRITE),
    "skills.unload": (None, WRITE),
    "memory.search": (PRIVATE, READ),
    "memory.remember": (None, MEMORY),
    "knowledge.search": (PRIVATE, READ),
    "knowledge.match": (PRIVATE, READ),
    "knowledge.learn": (None, MEMORY),
    # web + built-in browser (its tabs can be signed in: everything it shows is private)
    "web.search": (PUBLIC, EGRESS),
    "web.fetch": (PUBLIC, EGRESS),
    "browser.open": (PRIVATE, EGRESS),
    "browser.tabs": (PRIVATE, READ),
    "browser.back": (PRIVATE, EGRESS),
    "browser.scan": (PRIVATE, READ),
    "browser.screenshot": (PRIVATE, READ),
    "browser.ocr": (PRIVATE, READ),
    "browser.locate": (PRIVATE, READ),
    "browser.click": (PRIVATE, EGRESS),
    "browser.type": (PRIVATE, EGRESS),
    "browser.press": (PRIVATE, EGRESS),
    "browser.scroll": (PRIVATE, READ),
    "browser.wait": (PRIVATE, READ),
    "browser.read": (PRIVATE, READ),
    "browser.upload": (PRIVATE, EGRESS),
    "browser.download": (None, EGRESS),
    "extension.command": (PRIVATE, EGRESS),  # per action: reads are "read" (EXTENSION_READS)
    "products.track": (PUBLIC, EGRESS),
    "products.check": (PUBLIC, READ),
    # files + office
    "files.search": (PRIVATE, READ),
    "files.list": (PRIVATE, READ),
    "files.request_access": (PRIVATE, READ),
    "files.read": (PRIVATE, READ),
    "files.versions": (PRIVATE, READ),
    "files.create": (None, WRITE),
    "files.write": (None, WRITE),
    "files.move": (None, WRITE),
    "files.rename": (None, WRITE),
    "files.delete": (None, WRITE),
    "files.restore": (None, WRITE),
    "files.undelete": (None, WRITE),
    "office.create_document": (None, WRITE),
    "office.create_sheet": (None, WRITE),
    "office.create_slides": (None, WRITE),
    "office.edit": (PRIVATE, WRITE),
    "office.export": (PRIVATE, WRITE),
    # insights
    "news.latest": (PUBLIC, READ),
    "news.update": (PUBLIC, READ),
    "market.quote": (PUBLIC, READ),
    "market.history": (PUBLIC, READ),
    "market.montecarlo": (PUBLIC, READ),
    "market.project_savings": (PUBLIC, READ),
    "market.advice": (PUBLIC, READ),
    "scam.check": (PRIVATE, READ),
    "data.analyze_sheet": (PRIVATE, WRITE),
    "data.chart_from_image": (PRIVATE, WRITE),
    "viz.create": (None, WRITE),
    "viz.ask": (PRIVATE, READ),
    "planner.trip": (PUBLIC, EGRESS),  # destination/interests go to web searches
    "planner.plan": (None, WRITE),
    "estimate.from_drawing": (PRIVATE, EGRESS),  # parts read from a private drawing are priced on the web
    "receipts.to_sheet": (PRIVATE, WRITE),
    # comms
    "notes.add": (None, WRITE),
    "notes.search": (PRIVATE, READ),
    "todo.add": (None, WRITE),
    "todo.list": (PRIVATE, READ),
    "todo.complete": (None, WRITE),
    "reminder.add": (None, WRITE),
    "reminder.upcoming": (PRIVATE, READ),
    "contacts.find": (PRIVATE, READ),
    "contacts.add": (None, WRITE),
    "email.draft": (PRIVATE, WRITE),
    "email.send": (None, EGRESS),
    "email.triage": (PRIVATE, READ),
    "guard.scan_inbox": (PRIVATE, WRITE),
    "guard.block_sender": (None, EGRESS),
    "guard.teach": (None, MEMORY),
    "social.scan": (PRIVATE, WRITE),
    "social.send": (None, EGRESS),
    # media + voice
    "image.generate": (None, WRITE),
    "music.generate": (None, WRITE),
    "media.play": (PRIVATE, EGRESS),
    "media.search_videos": (PUBLIC, EGRESS),  # the query goes into a YouTube search URL
    "media.library": (PRIVATE, READ),
    "media.show": (None, READ),  # repeats links of the message; the previews follow their own rules (link_previews.py)
    "voice.speak": (None, WRITE),
    "voice.transcribe": (PRIVATE, READ),
    "mood.today": (PRIVATE, READ),
    "characters.list": (PRIVATE, READ),
    "characters.use": (None, WRITE),
    # devices (screens, processes, logs and sessions are private; input acts on the device)
    "device.list": (PRIVATE, READ),
    "device.open_url": (PRIVATE, EGRESS),
    "device.launch_app": (PRIVATE, EGRESS),
    "device.screenshot": (PRIVATE, READ),
    "device.network_info": (PRIVATE, READ),  # ipconfig /all: addresses of the user's network are private
    "device.click_text": (PRIVATE, EGRESS),
    "device.type": (PRIVATE, EGRESS),
    "device.power": (None, EGRESS),
    "device.claude_code": (PRIVATE, EGRESS),
    "device.command": (PRIVATE, EGRESS),  # per action: reads are "read" (DEVICE_READS)
    "device.block": (None, EGRESS),
    "device.focus_window": (PRIVATE, EGRESS),  # changes which window has the focus; returns window titles
    "device.run_recipe": (PRIVATE, EGRESS),  # a tested procedure that types / clicks / plays on a device or site
    "device.operate": (PRIVATE, EGRESS),  # adaptive app control: types the approved text, clicks inside one app
    "device.click_on": (PRIVATE, EGRESS),  # finds one thing by name or by looking (grid vision) and clicks it
    "device.open_document": (PRIVATE, EGRESS),  # opens an existing document by name; returns file names
    # an allow-listed console command: ipconfig / whoami / systeminfo ... only read ("read" in flow()); ping / tracert /
    # nslookup reach a host the AI names and sfc / DISM / chkdsk change the system
    "device.run_console": (PRIVATE, EGRESS),
    # Android phones through a paired computer (app/skills/phone_tools.py): screens and apps are private, input acts
    "phone.list": (PRIVATE, READ),
    "phone.info": (PRIVATE, READ),
    "phone.screenshot": (PRIVATE, READ),
    "phone.open_url": (PRIVATE, EGRESS),
    "phone.launch_app": (PRIVATE, EGRESS),
    "phone.tap": (PRIVATE, EGRESS),
    "phone.swipe": (PRIVATE, EGRESS),
    "phone.type": (PRIVATE, EGRESS),
    "phone.key": (PRIVATE, EGRESS),
    # code
    "code.task": (PRIVATE, EGRESS),  # a coding agent that edits and runs things
    "code.run": (PRIVATE, EGRESS),
    "code.scan_vulns": (PRIVATE, READ),
    "code.bug_hunt": (PRIVATE, READ),
    "code.load_test": (PRIVATE, EGRESS),
    "github.create_repo": (None, EGRESS),
    "github.push": (None, EGRESS),
    "github.clone": (PUBLIC, EGRESS),
    # the user's own data tables (app/services/data_tables.py)
    "tables.create": (None, WRITE),
    "tables.add_rows": (None, WRITE),
    "tables.import_file": (PRIVATE, WRITE),  # the first rows of the user's file come back
    "tables.query": (PRIVATE, READ),
    "tables.list": (PRIVATE, READ),
    "tables.update_rows": (PRIVATE, WRITE),  # the changed rows come back
    "tables.delete_rows": (PRIVATE, WRITE),
    "tables.drop": (None, WRITE),
    # system
    "system.status": (PRIVATE, READ),
}
FLOWS: dict[str, Flow] = {name: Flow(*row) for name, row in _FLOW_ROWS.items()}
UNKNOWN_FLOW = Flow(None, EGRESS)
#: Tools that tell from the app's records what was done earlier: an answer that used only them claims nothing of now.
REPORTS: set[str] = set()
#: extension.command / device.command actions that only read (everything else acts in the browser / on the device).
EXTENSION_READS = frozenset({"ping", "tabs.list", "page.scan", "page.read", "page.screenshot", "page.summarize",
                             "page.scroll"})
DEVICE_READS = frozenset({"screenshot", "ocr_screen", "list_processes", "system_info", "network_info", "system_logs",
                          "list_windows", "find_element"})


def flow(name: str, args: dict[str, Any] | None = None) -> Flow:
    """The data-flow class of one call (multi-action tools are refined by their ``action``)."""
    action = (args or {}).get("action") if isinstance(args, dict) else None
    if name == "extension.command" and action in EXTENSION_READS:
        return Flow(PRIVATE, READ)
    if name == "device.command" and action in DEVICE_READS:
        return Flow(PRIVATE, READ)
    if name == "device.run_console" and _console_reads(args):
        return Flow(PRIVATE, READ)
    return FLOWS.get(name, UNKNOWN_FLOW)


#: run_console programs that only read local facts (no host the AI names, no change to the system).
CONSOLE_READS = frozenset({"ipconfig", "systeminfo", "getmac", "whoami", "netstat"})


def _console_reads(args: dict[str, Any] | None) -> bool:
    from app.services import devices

    try:
        parsed = devices.parse_console(str((args or {}).get("command") or ""))
    except ValueError:
        return False
    return parsed["program"] in CONSOLE_READS and not (args or {}).get("elevated")


def tool_class(name: str) -> str:
    """Short label for docs/reports: "private read", "public egress", "write"..."""
    f = flow(name)
    return f"{f.source} {f.effect}" if f.source else f.effect


# =================================================================================== per-call approval rules
_SUBMIT_KEYS = {"enter", "return", "numpadenter", "space", "spacebar"}
_LINE_BREAK = ("\n", "\r", " ", " ")


def submit_key(key: Any) -> bool:
    """Enter / Return / NumpadEnter / Space - alone or with modifiers (Control+Enter sends in many chat apps)."""
    text = str(key or "")
    if text in (" ", "\n", "\r", "\r\n"):
        return True
    last = text.split("+")[-1].strip().lower() if len(text) > 1 else text.lower()
    return last in _SUBMIT_KEYS


def _line_break(text: Any) -> bool:
    return isinstance(text, str) and any(c in text for c in _LINE_BREAK)


def _browser_type_rule(args: dict[str, Any]) -> str | None:
    if args.get("submit"):
        return "it types into the page and presses Enter (submits / sends it)"
    if _line_break(args.get("text")):
        return "the text contains a line break, which presses Enter in the page (it may send or submit it)"
    return None


def _browser_press_rule(args: dict[str, Any]) -> str | None:
    key = args.get("key")
    return f"it presses {str(key).strip() or 'Space'} in the page (it may send or submit something)" \
        if submit_key(key) else None


def _browser_upload_rule(args: dict[str, Any]) -> str | None:
    return "it uploads files from your workspace to a web page"


def _extension_rule(args: dict[str, Any]) -> str | None:
    action = str(args.get("action") or "")
    inner = args.get("args") if isinstance(args.get("args"), dict) else {}
    if action == "page.type":
        if inner.get("submit"):
            return "it types into a page of your real browser and submits it"
        if _line_break(inner.get("text")):
            return "the text contains a line break, which may send it in your real browser"
    elif action == "page.press":
        if submit_key(inner.get("key")):
            return f"it presses {str(inner.get('key')).strip() or 'Space'} in your real browser (it may send or " \
                   "submit something)"
    elif action == "page.click":
        if inner.get("selector") not in (None, "") or inner.get("x") is not None or inner.get("y") is not None:
            return "it clicks an element of your real browser picked by CSS selector or screen position - the " \
                   "app cannot tell what that element does"
        if inner.get("element_id") is None and not inner.get("text"):
            return "it clicks whatever element has the focus in your real browser"
    return None


def _device_command_rule(args: dict[str, Any]) -> str | None:
    if str(args.get("action") or "") == "run_console":
        from app.services import devices

        inner = args.get("args") if isinstance(args.get("args"), dict) else {}
        return devices.console_approval(inner)
    return {"power": "power actions (shut down, restart, sleep, lock) need your approval and password",
            "claude_code": "running Claude Code on a device needs your approval",
            "kill_process": "stopping a process needs your approval"}.get(str(args.get("action") or ""))


def _console_rule(args: dict[str, Any]) -> str | None:
    """device.run_console: sfc / DISM / chkdsk and every elevated run ask first (then the device's UAC prompt); a
    command that is not allow-listed fails in the tool without doing anything."""
    from app.services import devices

    try:
        inner = devices.console_args(str(args.get("command") or ""), bool(args.get("elevated")))
    except ValueError:
        return None
    return devices.console_approval(inner)


def _recipe_rule(args: dict[str, Any]) -> str | None:
    """device.run_recipe: a procedure that sends something or instructs an AI agent (``approval.required``), or has
    a step the AI rules gate (Enter, OK / Send clicks ...), asks first - showing exactly the text it sends. A dry run
    only reads (locate) and never asks; an unknown recipe fails in the tool without doing anything."""
    from app.services import recipes

    if args.get("dry_run") is True:
        return None
    recipe = recipes.get(args.get("recipe"))
    if recipe is None:
        return None
    inputs = args.get("inputs") if isinstance(args.get("inputs"), dict) else {}
    return recipes.approval_reason(recipe, {k: v for k, v in inputs.items() if v is not None})


def _operate_rule(args: dict[str, Any]) -> str | None:
    """device.operate acts in an app on a device (clicks, the approved text, Enter only when approved): always asked
    first, showing the exact text."""
    if args.get("text"):
        return (f"it types “{str(args['text'])[:200]}” into {str(args.get('app') or 'an app')[:60]}"
                + (" and presses Enter" if args.get("submit") else ""))
    return f"it clicks and navigates inside {str(args.get('app') or 'an app')[:60]} on your device"


def _click_on_rule(args: dict[str, Any]) -> str | None:
    """device.click_on moves the real cursor and clicks what the user described: always asked first, in their words."""
    return (f"it moves the mouse in {str(args.get('app') or 'the app')[:60]} on your device and clicks "
            f"“{str(args.get('description') or '')[:120]}”")


#: Per-call approval rules: ``tool -> (rule(args) -> reason | None, what it asks for)``. The planner applies them
#: before a call; the tools themselves enforce them for every other caller (device.command: the device service).
#: Clicks by visible text / element id are checked inside the tools (irreversible-click detection on the element).
CALL_RULES: dict[str, tuple[Callable[[dict[str, Any]], str | None], str]] = {
    "extension.command": (_extension_rule, "submit/Enter/Space and clicks by selector or x,y"),
    "browser.type": (_browser_type_rule, "submit or line breaks"),
    "browser.press": (_browser_press_rule, "Enter/Space"),
    "browser.upload": (_browser_upload_rule, "every upload"),
    "device.command": (_device_command_rule, "power, claude_code, kill_process and sfc/DISM/chkdsk run_console"),
    "device.run_console": (_console_rule, "sfc, DISM, chkdsk and any run as administrator"),
    "device.run_recipe": (_recipe_rule, "procedures that send something or instruct an AI agent"),
    "device.operate": (_operate_rule, "every adaptive run in an app"),
    "device.click_on": (_click_on_rule, "every click found by its description"),
}


def call_rule_reason(name: str, args: dict[str, Any] | None) -> str | None:
    rule = CALL_RULES.get(name)
    if rule is None:
        return None
    try:
        return rule[0](dict(args or {}))
    except Exception:  # a broken rule must not let the call through
        logger.exception("approval rule of %s failed", name)
        return "the app could not check this call, so it asks you first"


_RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def call_risk(name: str, args: dict[str, Any] | None) -> tuple[str, bool]:
    """``(risk, requires_password)`` of one call: the tool's risk raised by what its arguments do (a
    ``device.command`` power action is as critical as ``device.power`` and needs the password)."""
    t = TOOLS.get(name)
    risk = t.risk if t is not None and t.risk in _RISK_ORDER else "medium"
    password = False
    action = str((args or {}).get("action") or "")
    if name in ("device.power",) or (name == "device.command" and action == "power"):
        risk, password = "critical", True
    elif name == "device.command" and action in ("claude_code", "kill_process"):
        risk = "high"
    elif name in ("device.run_console", "device.command") and call_rule_reason(name, args):
        risk = "high"  # sfc / DISM / chkdsk or an elevated run: administrator rights on the device
    elif name == "device.run_recipe" and call_rule_reason(name, args):
        from app.services import recipes

        found = recipes.recipe_risk(recipes.get((args or {}).get("recipe")))
        risk = max(risk, found, "medium", key=_RISK_ORDER.__getitem__)
    elif name == "device.operate" and (args or {}).get("text"):
        risk = "high"  # it types (and maybe sends) text into an app - e.g. instructs Claude Code
    elif call_rule_reason(name, args) and _RISK_ORDER[risk] < _RISK_ORDER["medium"]:
        risk = "medium"
    return risk, password


# =================================================================================== approvals for one call
#: Approval kinds created by :func:`ask_approval`; their executor (:func:`run_approved_call`) runs exactly the
#: approved call once, right after the user approves.
CALL_APPROVAL_KINDS = frozenset({"browser.submit", "browser.upload", "extension.command", "skill.load",
                                 "device.recipe"})
#: A decided approval whose own follow-up JOB runs these tools: the dialog already showed exactly what the job
#: does (social.send's job types the approved message into the chat and presses Enter) - no second dialog.
COVERED_BY_JOB_APPROVAL: dict[str, frozenset[str]] = {
    "social.send": frozenset({"browser.type", "browser.press", "browser.click"}),
}
#: Approvals a skill handler asks for INSIDE its job that cover later calls of the same job, keyed by (kind, skill,
#: payload key): github-repo-upload's "Commit N files to owner/repo" dialog (payload "commits") lists what it then
#: uploads to github.com.
COVERED_IN_JOB: dict[tuple[str, str, str], frozenset[str]] = {
    ("browser.click", "github-repo-upload", "commits"): frozenset({"browser.upload"}),
}
_DEFAULTS: dict[Any, dict[str, Any]] = {}


def _defaults(name: str) -> dict[str, Any]:
    t = TOOLS.get(name)
    if t is None:
        return {}
    cached = _DEFAULTS.get(t.fn)
    if cached is None:
        try:
            sig = inspect.signature(t.fn)
            cached = {p.name: p.default for p in sig.parameters.values()
                      if p.default is not inspect.Parameter.empty}
        except (TypeError, ValueError):
            cached = {}
        _DEFAULTS[t.fn] = cached
    return cached


def same_call(name: str, shown: dict[str, Any], actual: dict[str, Any]) -> bool:
    """Are these the same arguments for tool ``name``? Missing, None and default values are equivalent."""
    defaults = _defaults(name)

    def norm(args: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in args.items() if v is not None and not (k in defaults and defaults[k] == v)}

    return norm(dict(shown or {})) == norm(dict(actual or {}))


async def _approval(approval_id: int) -> Any:
    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval

    async with get_sessionmaker()() as db:
        return await db.get(Approval, approval_id)


def _approval_id(ctx: ToolContext | None) -> int | None:
    extra = (ctx.extra if ctx is not None else None) or {}
    approval_id = extra.get("approval_id")
    if extra.get("approved") is not True or not isinstance(approval_id, int) or isinstance(approval_id, bool):
        return None
    return approval_id


async def planner_preapproval(ctx: ToolContext | None, tool_name: str | None,
                              tool_args: dict[str, Any] | None) -> int | None:
    """The id of a decided ``planner.step`` approval for exactly this tool call, else None.

    The planner re-runs an approved step with ``ctx.extra = {"approved": True, "approval_id": ...}``; the call
    counts as approved only when that approval's step is this tool and the arguments the user saw (the stored
    ``approved_args``, else the preview) equal these ones - so the user is never asked twice for one action."""
    approval_id = _approval_id(ctx)
    if approval_id is None or not tool_name:
        return None
    appr = await _approval(approval_id)
    if appr is None or appr.kind != "planner.step" or appr.status not in ("approved", "executed"):
        return None
    state = (appr.payload or {}).get("state") or {}
    shown = state.get("approved_args")
    if not isinstance(shown, dict):
        try:
            shown = json.loads((appr.preview or {}).get("text") or "null")
        except ValueError:
            return None
    if not isinstance(shown, dict) or not same_call(tool_name, shown, tool_args or {}):
        return None
    steps = state.get("steps") or []
    index = state.get("index")
    if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(steps) \
            and isinstance(steps[index], dict):
        if steps[index].get("tool") != tool_name:
            return None
    elif not any(isinstance(s, dict) and s.get("tool") == tool_name for s in steps):
        return None
    return appr.id


async def call_preapproval(ctx: ToolContext | None, tool_name: str, tool_args: dict[str, Any] | None) -> int | None:
    """The approval :func:`ask_approval` created for exactly this call, while its executor runs it (once)."""
    approval_id = _approval_id(ctx)
    if approval_id is None:
        return None
    appr = await _approval(approval_id)
    if appr is None or appr.kind not in CALL_APPROVAL_KINDS or appr.status != "approved":
        return None
    payload = appr.payload or {}
    if payload.get("tool") != tool_name or not isinstance(payload.get("args"), dict):
        return None
    return appr.id if same_call(tool_name, payload["args"], tool_args or {}) else None


async def job_preapproval(ctx: ToolContext | None, tool_name: str) -> int | None:
    """A decided approval that covers this call because the current job carries it out
    (:data:`COVERED_BY_JOB_APPROVAL`, :data:`COVERED_IN_JOB`)."""
    job_id = getattr(ctx, "job_id", None)
    if not job_id:
        return None
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval
    from app.models.jobs import Job

    async with get_sessionmaker()() as db:
        job = await db.get(Job, job_id)
        ref = (job.payload or {}).get("approval_id") if job is not None else None
        if isinstance(ref, int) and not isinstance(ref, bool):
            appr = await db.get(Approval, ref)
            if appr is not None and appr.status in ("approved", "executed") \
                    and tool_name in COVERED_BY_JOB_APPROVAL.get(appr.kind, ()):
                return appr.id
        for (kind, skill, key), tools in COVERED_IN_JOB.items():
            if tool_name not in tools:
                continue
            rows = (await db.execute(select(Approval).where(
                Approval.job_id == job_id, Approval.kind == kind, Approval.skill == skill,
                Approval.status.in_(("approved", "executed"))).order_by(Approval.id.desc()).limit(10))).scalars()
            for row in rows:
                if key in (row.payload or {}):
                    return int(row.id)
    return None


async def preapproval(ctx: ToolContext | None, tool_name: str, tool_args: dict[str, Any] | None) -> int | None:
    """The id of a decided approval that already covers exactly this call (never ask twice), else None."""
    return (await planner_preapproval(ctx, tool_name, tool_args)
            or await call_preapproval(ctx, tool_name, tool_args)
            or await job_preapproval(ctx, tool_name))


def _shown_args(args: dict[str, Any]) -> str:
    return json.dumps(args, indent=2, ensure_ascii=False, default=str)[:12000]


async def ask_approval(ctx: ToolContext, tool_name: str, tool_args: dict[str, Any], *, kind: str, title: str,
                       summary: str, preview: dict[str, Any] | None = None, risk: str = "medium",
                       requires_password: bool | None = None) -> dict[str, Any]:
    """Ask the user about exactly this call and return at once (no worker waits on a person): the approval's
    executor runs the call once, with these arguments, when the user approves; declined = nothing happens."""
    from app.services.approvals import create_approval

    register_call_executors()
    tool_args = {k: v for k, v in tool_args.items() if v is not None}  # exactly what the executor will pass
    payload: dict[str, Any] = {"tool": tool_name, "args": tool_args, "user_id": ctx.user_id}
    follow = ctx.extra.get("continue") if isinstance(ctx.extra, dict) else None
    if isinstance(follow, dict) and follow.get("kind"):
        payload["continue"] = follow  # the planner resumes the rest of the plan after the decision
    shown = dict(preview or {})
    shown.setdefault("text", _shown_args(tool_args))
    appr = await create_approval(kind, title[:200], f"{summary}\n\nNothing happens unless you approve.",
                                 payload=payload, preview=shown, risk=risk, requires_password=requires_password,
                                 job_id=None, chat_id=ctx.chat_id, skill=ctx.skill, user_id=ctx.user_id,
                                 ttl_s=6 * 3600)
    with contextlib.suppress(Exception):  # progress must never break a tool
        await ctx.say(f"Waiting for your approval: {title[:120]}")
    return {"ok": False, "done": False, "pending_approval": True, "status": "awaiting_approval",
            "approval_id": appr.id,
            "message": f"Asked for your approval ({title[:120]}). Nothing has been done yet - it runs as soon as "
                       "you approve it."}


def _result_summary(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {"ok": True, "result": str(result)[:500]}
    out = {k: v for k, v in result.items() if k in ("ok", "error", "status", "message", "device", "tab", "url",
                                                      "title", "pressed", "typed_chars", "submitted", "count")}
    out.setdefault("ok", result.get("ok", True) is not False)
    if "result" in result:
        text = json.dumps(result["result"], ensure_ascii=False, default=str)
        out["result"] = result["result"] if len(text) <= 2000 else text[:2000] + "…"
    return out


async def run_approved_call(db: Any, appr: Any) -> dict[str, Any]:
    """Executor of :data:`CALL_APPROVAL_KINDS`: run exactly the approved call, once (stand-alone approvals)."""
    payload = appr.payload or {}
    name, args = payload.get("tool"), payload.get("args")
    if name is None and args is None:  # an approval a waiting caller asked for (it continues by itself)
        return {"ok": True, "approved": True}
    if not isinstance(name, str) or name not in TOOLS or not isinstance(args, dict):
        return {"ok": False, "error": "the approved action is not available any more - nothing was done"}
    ctx = ToolContext(chat_id=appr.chat_id, user_id=payload.get("user_id"), skill=appr.skill,
                      extra={"approved": True, "approval_id": appr.id})
    try:
        result = await call(name, ctx, args)
    except ToolError as exc:
        return {"ok": False, "error": str(exc)[:500]}
    return _result_summary(result)


_REGISTERED: list[bool] = []


def register_call_executors() -> None:
    """Register :func:`run_approved_call` for :data:`CALL_APPROVAL_KINDS` (idempotent; called at import by the
    tool modules that ask, so the executor exists after a restart)."""
    if _REGISTERED:
        return
    from app.services.approvals import approval_executor

    for kind in CALL_APPROVAL_KINDS:
        approval_executor(kind)(run_approved_call)
    _REGISTERED.append(True)
