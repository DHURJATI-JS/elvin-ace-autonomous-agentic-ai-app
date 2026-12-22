"""Recipes: tested, step-by-step procedures for apps and sites, kept as portable DATA in ``training/recipes/*.json``.

Why: a small model that plans "launch VS Code, then type" types the whole instruction into whatever window has the
focus. A recipe knows the app: which window must have the focus, which shortcut opens which box, where the box is,
what must be visible before Enter - and it checks each step before the next one (``device.run_recipe``).

Format (``"schema": "elvin.recipe/1"``, validated by :data:`RECIPE_SCHEMA` + :func:`safety_problems`)::

    {"id": "vscode-claude-code-send", "version": "1.0.0", "title": "...", "summary": "...",
     "kind": "device" | "browser",                   # an Elvin agent on a computer | the built-in browser
     "platforms": ["windows", "macos", "linux"],      # device recipes
     "apps": {"vscode": {"names": [...], "launch": "vscode", "window": "vscode"}},
     "triggers": {"phrases": [...], "patterns": [regex], "require": [[term, ...], ...], "exclude": [...]},
     "inputs": {"properties": {"message": {"type": "string", "extract": [regex with (?P<v>...)], "strip": [...]}},
                "required": ["message"]},
     "approval": {"required": true, "risk": "high", "reason": "...", "show": "message"},
     "placeholders": [...],                           # shared text lists, used as "@placeholders"
     "steps": [{"id", "title", "action", ..., "timeout_s", "optional", "fallback": [steps]}],
     "runner": "chess.lichess", "site": {...}}        # browser recipes: a built-in runner reads the site data

Step actions (device recipes): ``focus_or_launch`` (focus the app's window, else launch it and wait for it),
``wait_window``, ``focus``, ``hotkey`` (keys, per OS), ``key``, ``type`` (``{{input}}`` templates), ``click_text``
(``any`` texts or a ``saved`` match, inside ``region``s of the window), ``verify_text`` (OCR: ``any`` / ``text`` must
be visible, ``absent`` texts must not, ``near`` a saved match, ``save_as`` remembers where), ``wait``. Every step that
Landmarks: ``"landmarks": {"input": {"goal": "the box where ...", "roles": ["edit"], "names": [...], "near": [...],
"area": "bottom-right", "looks_like": "..."}}`` says WHAT the app must show, not where (app/services/landmarks.py). A
step with ``"landmark": "input"`` looks for it again in every run - known names first (UI Automation, then its ``any``
texts by OCR), then the control that clearly does that job now. ``"hint": true`` marks a shortcut: tried first, skipped
when it does not work. What an app looks like after a redesign is kept per device in the database once the run went
through - the files in ``training/`` are never written. Every step that
types, presses or clicks names ``expect_window``: the agent refuses when another window has the focus. A failed step
tries its ``fallback`` steps, else the run stops (``optional`` steps never stop it).

Safety: recipes are data, never code. The loader refuses unknown actions, power / Claude Code CLI / process
actions, keys that open command runners or lock the screen, destructive shell text, and anything personal (drive
or home paths, IP addresses, e-mail addresses) - they ship with the app on GitHub. A recipe that sends something or
instructs an AI agent (``approval.required``), or has a step the app's AI rules gate (Enter, OK / Send clicks ...),
asks the user once, showing the exact text, before it starts; its steps then run as approved.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import hashlib
import json
import logging
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema
import regex

from app.core.config import BASE_DIR
from app.services import landmarks

logger = logging.getLogger(__name__)

__all__ = ["BROWSER_RUNNERS", "RECIPES_DIR", "RECIPE_SCHEMA", "Match", "Recipe", "RecipeError", "all_recipes",
           "approval_reason", "browser_runner", "extract_inputs", "fallback_step", "fix_step_args", "get",
           "load_dir", "match", "prepare_inputs", "presses_enter", "prompt_block", "recipe_risk", "redirect_for",
           "render",
           "safety_problems", "strong_match"]

RECIPES_DIR = BASE_DIR / "training" / "recipes"
SCHEMA_ID = "elvin.recipe/1"
DEVICE_ACTIONS = ("focus_or_launch", "wait_window", "focus", "hotkey", "key", "type", "click_text", "verify_text",
                  "wait")
OSES = ("windows", "macos", "linux")
#: Offer a recipe to the planner from this score on; :func:`strong_match` (also a request "intent") from STRONG.
OFFER_SCORE = 0.6
STRONG_SCORE = 0.9
MAX_STEPS = 24
VERIFY_POLL_S = 0.7
REGEX_TIMEOUT_S = 0.05
_ID = r"^[a-z0-9][a-z0-9-]{2,63}$"
_TEMPLATE = re.compile(r"\{\{\s*([a-z_][a-z0-9_]{0,40})\s*(?:\|\s*(head)\s*:\s*(\d{1,4})\s*)?\}\}")
_TIMEOUT = {"type": "number", "minimum": 0, "maximum": 120}
_TEXTS = {"type": "array", "minItems": 1, "maxItems": 12, "items": {"type": "string", "minLength": 1,
                                                                    "maxLength": 200}}
_REGION = {"anyOf": [{"type": "string", "maxLength": 20},
                     {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "number", "minimum": 0,
                                                                               "maximum": 1}}]}
_KEYS = {"type": "array", "minItems": 1, "maxItems": 4, "items": {"type": "string", "minLength": 1, "maxLength": 20}}
_STEP_PROPS: dict[str, Any] = {
    "id": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,40}$"}, "title": {"type": "string", "maxLength": 200},
    "action": {"enum": list(DEVICE_ACTIONS)}, "app": {"type": "string", "maxLength": 40},
    "keys": {"anyOf": [_KEYS, {"type": "object", "additionalProperties": False,
                               "properties": {os_name: _KEYS for os_name in OSES}}]},
    "key": {"type": "string", "minLength": 1, "maxLength": 20}, "text": {"type": "string", "minLength": 1,
                                                                         "maxLength": 2000},
    "any": _TEXTS, "absent": _TEXTS, "region": _REGION, "regions": {"type": "array", "minItems": 1, "maxItems": 4,
                                                                    "items": _REGION},
    "expect_window": {"type": "string", "maxLength": 80}, "saved": {"type": "string", "maxLength": 40},
    "save_as": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,40}$"}, "near": {"type": "string", "maxLength": 40},
    "min_score": {"type": "number", "minimum": 0.3, "maximum": 1}, "seconds": {"type": "number", "minimum": 0,
                                                                               "maximum": 10},
    "timeout_s": _TIMEOUT, "optional": {"type": "boolean"}, "exact": {"type": "boolean"},
    # the landmark this step looks for / clicks; hint: a shortcut that is skipped when it does not work
    "landmark": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,40}$"}, "hint": {"type": "boolean"},
}
_STEP: dict[str, Any] = {"type": "object", "additionalProperties": False, "required": ["id", "action"],
                         "properties": {**_STEP_PROPS, "fallback": {"type": "array", "maxItems": 4, "items": {
                             "type": "object", "additionalProperties": False, "required": ["id", "action"],
                             "properties": _STEP_PROPS}}}}
_INPUT: dict[str, Any] = {"type": "object", "required": ["type"], "properties": {
    "type": {"enum": ["string", "integer", "number", "boolean"]}, "description": {"type": "string", "maxLength": 300},
    "minLength": {"type": "integer"}, "maxLength": {"type": "integer"}, "minimum": {"type": "number"},
    "maximum": {"type": "number"}, "enum": {"type": "array"}, "default": {},
    "extract": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 400}},
    "strip": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 300}}},
    "additionalProperties": False}
RECIPE_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False,
    "required": ["schema", "id", "version", "title", "summary", "kind", "triggers", "inputs"],
    "properties": {
        "schema": {"const": SCHEMA_ID}, "id": {"type": "string", "pattern": _ID},
        "version": {"type": "string", "pattern": r"^\d+\.\d+\.\d+$"}, "title": {"type": "string", "maxLength": 120},
        "summary": {"type": "string", "maxLength": 600}, "kind": {"enum": ["device", "browser"]},
        "platforms": {"type": "array", "items": {"enum": [*OSES, "any"]}},
        "apps": {"type": "object", "maxProperties": 8, "additionalProperties": {
            "type": "object", "additionalProperties": False, "properties": {
                "names": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 60}},
                "launch": {"type": "string", "maxLength": 80}, "window": {"type": "string", "maxLength": 80}}}},
        "triggers": {"type": "object", "additionalProperties": False, "properties": {
            "phrases": {"type": "array", "maxItems": 40, "items": {"type": "string", "minLength": 3, "maxLength": 120}},
            "patterns": {"type": "array", "maxItems": 12, "items": {"type": "string", "maxLength": 300}},
            "require": {"type": "array", "maxItems": 4, "items": {"type": "array", "minItems": 1, "maxItems": 12,
                                                                  "items": {"type": "string", "maxLength": 60}}},
            "exclude": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 60}},
            # regexes that rule the recipe out ("... in C:/code/site" is a headless Claude Code run, not the panel)
            "exclude_patterns": {"type": "array", "maxItems": 12, "items": {"type": "string", "maxLength": 200}}}},
        "inputs": {"type": "object", "additionalProperties": False, "required": ["properties"], "properties": {
            "properties": {"type": "object", "maxProperties": 8, "additionalProperties": _INPUT},
            "required": {"type": "array", "items": {"type": "string"}}}},
        "approval": {"type": "object", "additionalProperties": False, "properties": {
            "required": {"type": "boolean"}, "risk": {"enum": ["low", "medium", "high"]},
            "reason": {"type": "string", "maxLength": 400}, "show": {"type": "string", "maxLength": 40}}},
        "placeholders": _TEXTS,
        "landmarks": {"type": "object", "maxProperties": 12, "additionalProperties": {
            "type": "object", "additionalProperties": False, "required": ["goal", "names"], "properties": {
                "goal": {"type": "string", "minLength": 5, "maxLength": 200}, "names": _TEXTS, "near": _TEXTS,
                "roles": {"type": "array", "maxItems": 5, "items": {"type": "string", "maxLength": 20}},
                "area": {"type": "string", "maxLength": 20}, "looks_like": {"type": "string", "maxLength": 200}}}},
        "steps": {"type": "array", "maxItems": MAX_STEPS, "items": _STEP},
        "runner": {"type": "string", "pattern": r"^[a-z]+\.[a-z_]+$"},
        "site": {"type": "object"},
        "examples": {"type": "array", "maxItems": 12, "items": {"type": "object"}},
        "notes": {"type": "string", "maxLength": 1200},
        # a natural sentence for the approval and the report: "Send “{{message}}” to Claude Code in VS Code"
        "describe": {"type": "string", "maxLength": 300},
        # tools this recipe replaces when it fits the request (device.claude_code: "tell Claude Code ..." = the panel)
        "supersedes": {"type": "array", "maxItems": 4, "items": {"type": "string", "pattern": r"^[a-z]+\.[a-z_]+$"}},
    },
}
#: Personal data must never be in a recipe (they are published with the app): drive / home paths, IPs, e-mails.
PERSONAL_RE = re.compile(r"(?i)\b[a-z]:[\\/]|[\\/](?:users|home)[\\/][^\\/\s\"]+|\b(?:\d{1,3}\.){3}\d{1,3}\b|"
                         r"[\w.+-]+@[\w-]+\.[\w.-]+")


class RecipeError(ValueError):
    """A recipe file is invalid or a call's inputs are wrong (the message is safe to show)."""


@dataclass(frozen=True)
class Recipe:
    id: str
    version: str
    title: str
    summary: str
    kind: str
    data: dict[str, Any]
    checksum: str
    path: str = ""

    @property
    def inputs(self) -> dict[str, Any]:
        return self.data["inputs"].get("properties") or {}

    @property
    def required(self) -> list[str]:
        return list(self.data["inputs"].get("required") or [])

    @property
    def steps(self) -> list[dict[str, Any]]:
        return list(self.data.get("steps") or [])

    @property
    def approval(self) -> dict[str, Any]:
        return dict(self.data.get("approval") or {})

    @property
    def apps(self) -> dict[str, Any]:
        return dict(self.data.get("apps") or {})

    def describe(self, values: dict[str, Any] | None = None) -> str:
        """A natural sentence of what this run does: the recipe's ``describe`` template with the values
        ("Send “hi” to Claude Code in VS Code"), else its title with the inputs."""
        values = dict(values or {})
        template = str(self.data.get("describe") or "")
        if template:
            text = " ".join(render(template, values).split())
            if text:
                return text if text.endswith((".", "!", "?")) else text + "."
        shown = ", ".join(f"{k} “{str(v)[:80]}”" for k, v in values.items() if v not in (None, ""))
        return f"{self.title}{' with ' + shown if shown else ''}."

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "version": self.version, "title": self.title, "summary": self.summary,
                "kind": self.kind, "inputs": {k: v.get("description", "") for k, v in self.inputs.items()},
                "required": self.required, "asks_approval": bool(self.approval.get("required"))}


@dataclass
class Match:
    recipe: Recipe
    score: float
    inputs: dict[str, Any] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)


# =============================================================================== loading + validation
def _norm(text: Any) -> str:
    """Lower case, no accents, single spaces, punctuation as spaces (``vs-code`` stays one token: ``vs code``)."""
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return " ".join(re.sub(r"[^\w]+", " ", text.casefold()).split())


def _keys_of(step: dict[str, Any]) -> list[list[str]]:
    keys = step.get("keys")
    if isinstance(keys, dict):
        return [list(v) for v in keys.values()]
    if isinstance(keys, list):
        return [list(keys)]
    if step.get("key"):
        return [[str(step["key"])]]
    return []


def _iter_steps(data: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for step in data.get("steps") or []:
        out.append(step)
        out.extend(step.get("fallback") or [])
    return out


def safety_problems(data: dict[str, Any], raw: str = "") -> list[str]:
    """What makes a (schema-valid) recipe unsafe or not portable. Empty = fine."""
    from app.services import devices as svc

    problems: list[str] = []
    if PERSONAL_RE.search(raw or json.dumps(data, ensure_ascii=False)):
        problems.append("contains a personal path, IP address or e-mail address (recipes are published)")
    inputs = set((data.get("inputs") or {}).get("properties") or {})
    for name in (data.get("inputs") or {}).get("required") or []:
        if name not in inputs:
            problems.append(f"required input {name!r} is not declared")
    apps = set(data.get("apps") or {})
    lists = set(data) & {"placeholders"}
    ids: list[str] = []
    for step in _iter_steps(data):
        sid = str(step.get("id"))
        ids.append(sid)
        if data.get("kind") == "browser":
            problems.append(f"step {sid}: browser recipes are run by their runner, not by steps")
            continue
        for keys in _keys_of(step):
            why = svc.recipe_key_problem(keys)
            if why:
                problems.append(f"step {sid}: {why}")
        for text in [step.get("text") or "", *(step.get("any") or []), *(step.get("absent") or [])]:
            if svc.SHELL_DANGER_RE.search(text):
                problems.append(f"step {sid}: text looks like a destructive shell command")
            for name, _filter, _n in _TEMPLATE.findall(text):
                if name not in inputs:
                    problems.append(f"step {sid}: template uses the undeclared input {name!r}")
            if text.startswith("@") and text[1:] not in lists:
                problems.append(f"step {sid}: unknown text list {text!r}")
        for key in ("app", "expect_window"):
            if step.get(key) and step[key] not in apps and key == "app":
                problems.append(f"step {sid}: app {step[key]!r} is not declared in apps")
        if step.get("action") in ("focus_or_launch", "wait_window", "focus") and not step.get("app"):
            problems.append(f"step {sid}: {step.get('action')} needs an app")
        if step.get("action") == "type" and not step.get("expect_window"):
            problems.append(f"step {sid}: typing needs expect_window (never type into whatever has the focus)")
        if step.get("action") in ("hotkey", "key", "click_text") and not step.get("expect_window"):
            problems.append(f"step {sid}: {step.get('action')} needs expect_window")
        if step.get("action") == "click_text" and not (step.get("any") or step.get("saved")):
            problems.append(f"step {sid}: click_text needs any or saved")
        if step.get("action") == "verify_text" and not (step.get("any") or step.get("text")):
            problems.append(f"step {sid}: verify_text needs any or text")
        if step.get("landmark") and step["landmark"] not in (data.get("landmarks") or {}):
            problems.append(f"step {sid}: unknown landmark {step['landmark']!r}")
        for region in [step.get("region"), *(step.get("regions") or [])]:
            if isinstance(region, str) and region not in svc.REGION_NAMES:
                problems.append(f"step {sid}: unknown region {region!r}")
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        problems.append("duplicate step ids: " + ", ".join(dupes))
    for pattern in [*((data.get("triggers") or {}).get("patterns") or []),
                    *((data.get("triggers") or {}).get("exclude_patterns") or []),
                    *(p for spec in ((data.get("inputs") or {}).get("properties") or {}).values()
                      for p in [*(spec.get("extract") or []), *(spec.get("strip") or [])])]:
        try:
            regex.compile(pattern)
        except regex.error as exc:
            problems.append(f"invalid pattern {pattern[:60]!r}: {exc}")
    if data.get("kind") == "browser" and not data.get("runner"):
        problems.append("browser recipes need a runner")
    if data.get("kind") == "device" and not data.get("steps"):
        problems.append("device recipes need steps")
    return problems


def parse(raw: str, *, path: str = "") -> Recipe:
    """One recipe file -> :class:`Recipe` (raises :class:`RecipeError` with every problem found)."""
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RecipeError(f"not JSON: {exc}") from exc
    try:
        jsonschema.validate(data, RECIPE_SCHEMA)
    except jsonschema.ValidationError as exc:
        where = "/".join(str(p) for p in exc.absolute_path)
        raise RecipeError(f"{where or 'recipe'}: {exc.message}") from exc
    problems = safety_problems(data, raw)
    if problems:
        raise RecipeError("; ".join(problems))
    return Recipe(data["id"], data["version"], data["title"], data["summary"], data["kind"], data,
                  hashlib.sha256(raw.encode("utf-8")).hexdigest(), path)


_CACHE: dict[str, Any] = {"key": None, "recipes": {}, "errors": {}}


def load_dir(folder: Path | None = None) -> tuple[dict[str, Recipe], dict[str, str]]:
    """Every valid recipe of ``folder`` (default :data:`RECIPES_DIR`) and the errors of the invalid ones (file name
    -> reason). Cached until a file changes."""
    folder = Path(folder or RECIPES_DIR)
    try:
        files = sorted(folder.glob("*.json"))
        key = (str(folder), tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in files))
    except OSError:
        return {}, {}
    if _CACHE["key"] == key:
        return _CACHE["recipes"], _CACHE["errors"]
    recipes: dict[str, Recipe] = {}
    errors: dict[str, str] = {}
    for path in files:
        try:
            recipe = parse(path.read_text(encoding="utf-8"), path=path.name)
        except (OSError, UnicodeDecodeError, RecipeError) as exc:
            errors[path.name] = str(exc)[:500]
            logger.warning("recipe %s ignored: %s", path.name, exc)
            continue
        if recipe.id in recipes:
            errors[path.name] = f"duplicate id {recipe.id}"
            continue
        recipes[recipe.id] = recipe
    _CACHE.update(key=key, recipes=recipes, errors=errors)
    return recipes, errors


def all_recipes() -> list[Recipe]:
    return list(load_dir()[0].values())


def get(recipe_id: Any) -> Recipe | None:
    return load_dir()[0].get(str(recipe_id or "").strip().lower())


# =============================================================================== matching + inputs
def _search(pattern: str, text: str) -> Any:
    try:
        return regex.search(pattern, text, flags=regex.I, timeout=REGEX_TIMEOUT_S)
    except (regex.error, TimeoutError):
        return None


def _score(recipe: Recipe, text: str) -> tuple[float, list[str]]:
    triggers = recipe.data.get("triggers") or {}
    norm = _norm(text)
    if not norm:
        return 0.0, []
    padded = f" {norm} "
    if any(f" {_norm(term)} " in padded for term in triggers.get("exclude") or []):
        return 0.0, ["excluded"]
    if any(_search(p, text) for p in triggers.get("exclude_patterns") or []):
        return 0.0, ["excluded"]
    groups = triggers.get("require") or []
    if groups and not all(any(f" {_norm(t)} " in padded for t in group) for group in groups):
        return 0.0, []
    if any(_norm(p) and _norm(p) in norm for p in triggers.get("phrases") or []):
        return 1.0, ["phrase"]
    if any(_search(p, text) for p in triggers.get("patterns") or []):
        return 0.9, ["pattern"]
    examples = [str(e.get("request") or "") for e in recipe.data.get("examples") or [] if isinstance(e, dict)]
    best = max((difflib.SequenceMatcher(None, norm, _norm(e)).ratio() for e in examples), default=0.0)
    if best >= 0.8:
        return 0.8, ["example"]
    return (0.6, ["keywords"]) if groups else (0.0, [])


def _clean_value(value: str, spec: dict[str, Any]) -> str:
    out = " ".join(value.split())
    for pattern in spec.get("strip") or []:
        with contextlib.suppress(regex.error, TimeoutError):
            out = regex.sub(pattern, "", out, timeout=REGEX_TIMEOUT_S).strip()
    out = out.strip(" \t,;:")
    if len(out) >= 2 and out[0] in "\"'“‘" and out[-1] in "\"'”’":
        out = out[1:-1].strip()
    return out.rstrip(" .!") if not out.endswith("?") else out


def extract_inputs(recipe: Recipe, text: str) -> tuple[dict[str, Any], list[str]]:
    """Input values found in the request (the recipe's ``extract`` patterns, then ``default``s) and the required
    inputs still missing."""
    found: dict[str, Any] = {}
    clean = " ".join(str(text or "").split())
    for name, spec in recipe.inputs.items():
        for pattern in spec.get("extract") or []:
            m = _search(pattern, clean)
            if m and m.groupdict().get("v"):
                value: Any = _clean_value(m.group("v"), spec)
                if spec.get("type") in ("integer", "number"):
                    try:
                        value = int(value) if spec["type"] == "integer" else float(value)
                    except ValueError:
                        continue
                elif spec.get("enum") and isinstance(value, str):
                    value = value.lower()
                if value not in ("", None):
                    found[name] = value
                    break
        if name not in found and "default" in spec:
            found[name] = spec["default"]
    return found, [n for n in recipe.required if n not in found]


def match(text: str, *, limit: int = 3, minimum: float = OFFER_SCORE) -> list[Match]:
    """Recipes that fit the request, best first (phrases > patterns > close examples > keywords)."""
    out = []
    for recipe in all_recipes():
        score, reasons = _score(recipe, text)
        if score >= minimum:
            inputs, missing = extract_inputs(recipe, text)
            out.append(Match(recipe, score, inputs, missing, reasons))
    out.sort(key=lambda m: (-m.score, len(m.missing), m.recipe.id))
    return out[:limit]


def strong_match(text: str) -> Match | None:
    found = match(text, limit=1, minimum=STRONG_SCORE)
    return found[0] if found else None


def prompt_block(text: str, *, max_chars: int = 900) -> str:
    """"Known procedures" for the planner prompt: what fits this request, with the input values found in it."""
    lines = []
    for m in match(text, limit=2):
        r = m.recipe
        fields = ", ".join(f"{k}{'*' if k in r.required else ''}: {str(v.get('description') or v.get('type'))[:90]}"
                           for k, v in r.inputs.items())
        summary = r.summary if len(r.summary) <= 220 else r.summary[:220].rsplit(" ", 1)[0] + "…"
        line = f"- {r.id}: {r.title}. {summary} Inputs: {{{fields}}}."
        if m.inputs:
            line += f" Found in the request: {json.dumps(m.inputs, ensure_ascii=False)[:200]}."
        if r.approval.get("required"):
            line += " Asks the user first."
        lines.append(line)
    if not lines:
        return ""
    block = ("Known procedures (tested step by step with checks; when one fits, plan ONE device.run_recipe step with "
             "recipe=<id> and its inputs - inputs hold only the values for the app, never the whole request - "
             "instead of free-form launch/click/type steps):\n" + "\n".join(lines))
    return block[:max_chars]


def redirect_for(tool: str, text: str) -> Match | None:
    """A recipe that replaces ``tool`` for this request (its ``supersedes``), strongly matched with every input
    found: "tell Claude Code to build a to-do app" is the Claude Code panel in VS Code, not a headless
    ``device.claude_code`` run (that one needs a folder the user names)."""
    try:
        found = strong_match(text)
    except Exception:  # a routing hint must never break the tool
        logger.debug("recipe redirect check failed", exc_info=True)
        return None
    if found is None or found.missing or tool not in (found.recipe.data.get("supersedes") or []):
        return None
    return found


def _self_device(text: str) -> str | None:
    from app.services import devices as svc

    return "this device" if svc.find_self_phrase(text) else None


def fallback_step(text: str) -> dict[str, Any] | None:
    """A rule-based ``device.run_recipe`` step (the model is offline or wrote invalid plans): a strong match whose
    required inputs were all found in the request. None otherwise."""
    m = strong_match(text)
    if m is None or m.missing:
        return None
    args: dict[str, Any] = {"recipe": m.recipe.id, "inputs": m.inputs}
    device = _self_device(text) if m.recipe.kind == "device" else None
    if device:
        args["device"] = device
    return {"tool": "device.run_recipe", "args": args, "why": f"known procedure: {m.recipe.title}"}


def _request_like(value: Any, user_text: str, recipe: Recipe) -> bool:
    """The model put (a piece of) the user's instruction into an input: the whole request, or a part of it that
    still names the recipe's subject ("say hi to claude code" - the live mistake that typed 21 characters)."""
    a, b = _norm(value), _norm(user_text)
    if not (a and b):
        return False
    if a == b or (len(a) > 12 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.9):
        return True
    terms = [_norm(t) for group in (recipe.data.get("triggers") or {}).get("require") or [] for t in group]
    return a in b and any(t and f" {t} " in f" {a} " for t in terms)


def fix_step_args(tool: str, args: dict[str, Any], user_text: str) -> dict[str, Any]:
    """Before a planned ``device.run_recipe`` step is shown or approved: an input that holds the request itself is
    replaced by the value the recipe's patterns find in it, missing inputs are filled the same way. Other tools and
    unknown recipes are left alone."""
    if tool != "device.run_recipe" or not isinstance(args, dict):
        return args
    recipe = get(args.get("recipe"))
    if recipe is None:
        return args
    found, _missing = extract_inputs(recipe, user_text)
    inputs = dict(args.get("inputs") or {}) if isinstance(args.get("inputs"), dict) else {}
    changed = False
    for name, value in found.items():
        given = inputs.get(name)
        if given in (None, "") or (isinstance(given, str) and given != value
                                   and _request_like(given, user_text, recipe)):
            inputs[name] = value
            changed = True
    return {**args, "inputs": inputs} if changed else args


def prepare_inputs(recipe: Recipe, inputs: dict[str, Any] | None, *, user_text: str = "") -> dict[str, Any]:
    """Validated input values (defaults applied). Refuses an input that is the user's whole request: the app gets
    only its own text ("hi"), never "say hi to claude code on vs code"."""
    values = {k: v for k, v in dict(inputs or {}).items() if v is not None}
    unknown = sorted(set(values) - set(recipe.inputs))
    if unknown:
        raise RecipeError(f"{recipe.id} has no input {', '.join(unknown)} (inputs: {', '.join(recipe.inputs)})")
    for name, spec in recipe.inputs.items():
        if name not in values and "default" in spec:
            values[name] = spec["default"]
    missing = [n for n in recipe.required if values.get(n) in (None, "")]
    if missing:
        raise RecipeError(f"{recipe.title}: say what to use for {', '.join(missing)}")
    schema = {"type": "object", "properties": {k: {key: v for key, v in spec.items()
                                                   if key not in ("extract", "strip", "description", "default")}
                                               for k, spec in recipe.inputs.items()}}
    try:
        jsonschema.validate(values, schema)
    except jsonschema.ValidationError as exc:
        raise RecipeError(f"{recipe.title}: input {'/'.join(map(str, exc.absolute_path))} {exc.message}") from exc
    found = extract_inputs(recipe, user_text)[0] if user_text else {}
    for name, value in values.items():
        if isinstance(value, str):
            if user_text and value != found.get(name) and _request_like(value, user_text, recipe):
                hint = f" (in your request it is “{found[name]}”)" if found.get(name) else ""
                raise RecipeError(f"the {name} must be only the text for the app, not your request itself{hint} - "
                                  "nothing was done")
            from app.services import devices as svc

            if svc.SHELL_DANGER_RE.search(value):
                raise RecipeError(f"the {name} looks like a destructive shell command - refused")
    return values


# =============================================================================== rendering + approval
def render(template: str, values: dict[str, Any]) -> str:
    """``{{name}}`` and ``{{name|head:40}}`` (the first 40 characters, cut at a word) - inputs only, no code."""
    def sub(m: re.Match[str]) -> str:
        value = str(values.get(m.group(1), ""))
        if m.group(2) == "head":
            limit = int(m.group(3))
            if len(value) > limit:
                cut = value[:limit]
                value = cut.rsplit(" ", 1)[0] if " " in cut else cut
        return value
    return _TEMPLATE.sub(sub, template)


def os_family(device_os: Any) -> str:
    low = str(device_os or "").lower()
    if "windows" in low:
        return "windows"
    if "mac" in low or "darwin" in low:
        return "macos"
    return "linux"


def keys_for(step: dict[str, Any], os_name: str) -> list[str]:
    keys = step.get("keys")
    if isinstance(keys, dict):
        return list(keys.get(os_name) or keys.get("windows") or next(iter(keys.values())))
    if isinstance(keys, list):
        return list(keys)
    return [str(step.get("key") or "")]


def window_of(recipe: Recipe, ref: Any) -> str:
    """A step's app reference -> the window name the agent matches (``apps.<id>.window``), else the text itself."""
    app = recipe.apps.get(str(ref or ""))
    return str((app or {}).get("window") or ref or "")


def texts_of(recipe: Recipe, items: list[str], values: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for item in items:
        if item.startswith("@"):
            out.extend(str(t) for t in recipe.data.get(item[1:]) or [])
        else:
            out.append(render(item, values))
    return [t for t in dict.fromkeys(out) if t.strip()][:10]


def presses_enter(recipe: Recipe) -> bool:
    """Does a run press Enter (send something)? Fallback steps count too."""
    return any("enter" in keys or "return" in keys for step in _iter_steps(recipe.data) for keys in _keys_of(step))


def planned_commands(recipe: Recipe, values: dict[str, Any], os_name: str = "windows") -> list[tuple[str, dict]]:
    """The device commands of the main steps (fallbacks included) as the app's AI rules judge them."""
    out: list[tuple[str, dict]] = []
    for step in _iter_steps(recipe.data):
        win = window_of(recipe, step.get("expect_window"))
        action = step.get("action")
        if action == "type":
            out.append(("type_text", {"text": render(step["text"], values), "expect_window": win}))
        elif action in ("hotkey", "key"):
            out.append(("hotkey", {"keys": keys_for(step, os_name), "expect_window": win}))
        elif action == "click_text":
            for text in texts_of(recipe, step.get("any") or [], values):
                out.append(("click_text", {"text": text[:120], "expect_window": win}))
        elif action == "focus_or_launch":
            out.append(("launch_app", {"app": str((recipe.apps.get(step["app"]) or {}).get("launch") or step["app"])}))
    return out


def gated_steps(recipe: Recipe, values: dict[str, Any], os_name: str = "windows") -> list[str]:
    """Why the app's AI rules would ask about single steps (Enter, OK / Send clicks, unusual apps ...)."""
    from app.services import devices as svc

    reasons = []
    for action, args in planned_commands(recipe, values, os_name):
        try:
            _spec, clean = svc.validate_command(action, args)
        except svc.DeviceError as exc:
            reasons.append(exc.detail)
            continue
        found = svc.needs_approval(action, clean, "ai")
        if found and found[0] not in reasons:
            reasons.append(found[0])
    return reasons


def approval_reason(recipe: Recipe, values: dict[str, Any], os_name: str = "windows") -> str | None:
    """Why this run needs the user's approval, showing exactly what will be sent - None when it does not."""
    approval = recipe.approval
    gated = gated_steps(recipe, values, os_name) if recipe.kind == "device" else []
    if not approval.get("required") and not gated:
        return None
    show = approval.get("show")
    parts = [f"it runs “{recipe.title}”"]
    if show and values.get(show) not in (None, ""):
        parts.append(f"exactly this {show} is sent: “{str(values[show])[:500]}”")
    if approval.get("reason"):
        parts.append(str(approval["reason"]).rstrip("."))
    if gated:
        parts.append("steps: " + "; ".join(g.rstrip(".") for g in gated[:3]))
    return " - ".join(parts)


def recipe_risk(recipe: Recipe | None) -> str:
    if recipe is None:
        return "medium"
    risk = recipe.approval.get("risk")
    return risk if risk in ("low", "medium", "high") else "medium"


# =============================================================================== browser runners (registered)
BrowserRunner = Callable[..., Awaitable[dict[str, Any]]]
BROWSER_RUNNERS: dict[str, BrowserRunner] = {}


def browser_runner(name: str) -> Callable[[BrowserRunner], BrowserRunner]:
    """Register the built-in runner of browser recipes (``"runner": "chess.lichess"``)."""
    def deco(fn: BrowserRunner) -> BrowserRunner:
        BROWSER_RUNNERS[name] = fn
        return fn
    return deco


# =============================================================================== the device runner
def _ok(cmd: dict[str, Any] | None) -> bool:
    return bool(cmd) and cmd.get("status") == "ok"


def _error(cmd: dict[str, Any] | None, default: str = "the device reported a failure") -> str:
    return str((cmd or {}).get("error") or (cmd or {}).get("status") or default)[:400]


def _data(cmd: dict[str, Any] | None) -> dict[str, Any]:
    data = (cmd or {}).get("result")
    return data if isinstance(data, dict) else {}


@dataclass
class StepResult:
    ok: bool
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    skipped: bool = False


class DeviceRun:
    """Runs one device recipe on one agent: each step is an allow-listed command checked by the app's rules and the
    agent's policy; ``expect_window`` makes the agent refuse when another window has the focus. With ``approval_ref``
    (the user approved this run, seeing the exact text) steps the AI rules gate run as approved; without it such a
    step stops the run. ``dry_run`` only reads (window list + OCR locate) and reports where it would act."""

    def __init__(self, recipe: Recipe, values: dict[str, Any], device: Any, *, ctx: Any = None,
                 approval_ref: int | None = None, dry_run: bool = False) -> None:
        self.recipe, self.values, self.device, self.ctx = recipe, values, device, ctx
        self.approval_ref, self.dry_run = approval_ref, dry_run
        self.os = os_family(getattr(device, "os", ""))
        self.saved: dict[str, dict[str, Any]] = {}
        self.window_rect: dict[str, int] | None = None
        self.report: list[dict[str, Any]] = []
        self.acted: list[str] = []  # what really happened on the device (typed / pressed / clicked ...)
        self.owner = f"recipe:{recipe.id}"
        self.shipped = {k: landmarks.Landmark.from_dict(v) for k, v in (recipe.data.get("landmarks") or {}).items()}
        self.marks = dict(self.shipped)  # with what was learned on this device
        self.hits: dict[str, landmarks.Hit] = {}
        self.seen: landmarks.Look | None = None  # the last look at the window

    async def say(self, message: str) -> None:
        with contextlib.suppress(Exception):
            if self.ctx is not None and getattr(self.ctx, "step", None):
                await self.ctx.say(message)

    async def command(self, action: str, args: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        from app.services import devices as svc

        kwargs = {"requested_by": "ai", "user_id": getattr(self.ctx, "user_id", None),
                  "job_id": getattr(self.ctx, "job_id", None)}
        try:
            if timeout:
                kwargs["timeout_s"] = int(max(5, min(300, timeout)))
            return await svc.run_command(self.device.id, action, args, **kwargs)
        except svc.ApprovalRequired as exc:
            if self.approval_ref is None:
                return {"status": "refused", "error": f"{exc.reason} This procedure was not approved for that, so it "
                                                      "stopped here."}
            try:
                appr = await svc.record_preapproved(self.device, action, args, via_approval_id=self.approval_ref,
                                                    chat_id=getattr(self.ctx, "chat_id", None),
                                                    skill=getattr(self.ctx, "skill", None))
                return await svc.execute_approved(appr, user_id=kwargs["user_id"], wait=True)
            except svc.DeviceError as inner:
                return {"status": "error", "error": inner.detail}
        except svc.DeviceError as exc:
            return {"status": "error", "error": exc.detail}

    # ------------------------------------------------------------------ helpers
    def _remember_window(self, cmd: dict[str, Any]) -> None:
        rect = (_data(cmd).get("window") or {}).get("rect")
        if isinstance(rect, dict) and rect.get("width"):
            self.window_rect = {k: int(rect[k]) for k in ("left", "top", "width", "height")}

    def _region_near(self, ref: str, *, up: int = 160, down: int = 50, left: int = 60) -> list[float] | None:
        """A window-relative box around a saved match: from just left of it to the window's right edge."""
        saved = self.saved.get(ref)
        rect = self.window_rect
        if not saved or not rect or not isinstance(saved.get("box"), list):
            return None
        x0, y0, _x1, y1 = saved["box"]
        right, bottom = rect["left"] + rect["width"], rect["top"] + rect["height"]
        box = [max(rect["left"], x0 - left), max(rect["top"], y0 - up), right, min(bottom, y1 + down)]
        frac = [(box[0] - rect["left"]) / rect["width"], (box[1] - rect["top"]) / rect["height"],
                (box[2] - rect["left"]) / rect["width"], (box[3] - rect["top"]) / rect["height"]]
        frac = [round(min(1.0, max(0.0, v)), 4) for v in frac]
        if frac[2] - frac[0] < 0.02 or frac[3] - frac[1] < 0.02:
            return None
        return frac

    def _window_args(self, step: dict[str, Any]) -> dict[str, Any]:
        win = window_of(self.recipe, step.get("expect_window"))
        if not win:
            return {}
        return {"window": win} if self.dry_run else {"expect_window": win}

    def _regions(self, step: dict[str, Any]) -> list[Any]:
        if step.get("near"):
            near = self._region_near(step["near"])
            return [near] if near else [None]
        regions = step.get("regions") or ([step["region"]] if step.get("region") else [None])
        return list(regions)

    # ------------------------------------------------------------------ landmarks
    async def recall_landmarks(self) -> None:
        for key, mark in self.shipped.items():
            learned = await landmarks.recall(self.owner, key, getattr(self.device, "id", None))
            self.marks[key] = mark.with_learned(learned)

    async def look(self, step: dict[str, Any]) -> landmarks.Look:
        caps = set(getattr(self.device, "capabilities", None) or [])
        if caps and "find_element" not in caps:
            return landmarks.Look()
        cmd = await self.command("find_element", {"window": window_of(self.recipe, step.get("expect_window")),
                                                  "outline": True, "limit": 1})
        found = landmarks.Look.of(_data(cmd) if _ok(cmd) else {}, self.window_rect)
        if found.rect and self.window_rect is None:
            self.window_rect = {k: int(found.rect[k]) for k in ("left", "top", "width", "height")}
        self.seen = found
        return found

    def _found(self, step: dict[str, Any], hit: landmarks.Hit) -> StepResult:
        self.hits[step["landmark"]] = hit
        saved = {"text": hit.name, "box": hit.box, "x": hit.x, "y": hit.y}
        if step.get("save_as"):
            self.saved[step["save_as"]] = saved
        what = "found" if hit.known else "its name is gone - this control does the job now:"
        return StepResult(True, f"{what} “{hit.name[:60]}” ({hit.role}, {hit.area}) at ({hit.x}, {hit.y})",
                          {"match": saved})

    async def known_landmark(self, step: dict[str, Any]) -> StepResult | None:
        """The landmark under one of its known names (shipped or learned), wherever it is now. None: the window cannot
        be read by UI Automation - then its texts are read (OCR), part by part."""
        for again in (False, True):
            if again:
                await asyncio.sleep(1.0)  # a panel that is just opening
            look = await self.look(step)
            hit = landmarks.find_known(self.marks[step["landmark"]], look)
            if hit is not None and (hit.source == "uia" or len(look.outline) >= 3):
                return self._found(step, hit)
            if len(look.outline) < 3:
                return None
        return StepResult(False, "did not see " + " / ".join(f"“{n}”" for n in self.marks[step["landmark"]].names[:4]))

    async def stand_in(self, step: dict[str, Any]) -> StepResult | None:
        """The landmark has none of its known names any more: the control that clearly does its job now."""
        mark = self.marks[step["landmark"]]
        look = self.seen if self.seen is not None and self.seen.outline else await self.look(step)
        hit, shortlist = landmarks.find_substitute(mark, look)
        if hit is None and shortlist:
            hit = await landmarks.choose(mark, shortlist, landmarks.ask_general)
        return self._found(step, hit) if hit is not None and hit.name else None

    async def remember_landmarks(self) -> str:
        """The run went through, so every control it used did its job: keep how they look now on this device."""
        notes = []
        for key, hit in self.hits.items():
            await landmarks.learn(self.owner, key, hit, getattr(self.device, "id", None))
            if not hit.known:
                notes.append(landmarks.changed_note(self.shipped[key], hit))
        return " ".join(notes)

    # ------------------------------------------------------------------ actions
    async def do_focus(self, step: dict[str, Any], *, launch: bool, wait: float) -> StepResult:
        app_id = str(step.get("app") or "")
        win = window_of(self.recipe, app_id)
        if self.dry_run:
            cmd = await self.command("list_windows", {"limit": 60})
            if not _ok(cmd):
                return StepResult(False, _error(cmd))
            from app.services import devices as svc

            found = [w for w in _data(cmd).get("windows") or [] if svc.window_ok(w, win)]
            if found and isinstance(found[0].get("rect"), dict):
                self.window_rect = found[0]["rect"]
            return StepResult(bool(found), f"would focus {found[0].get('app')}" if found else f"no {win} window is "
                              "open (it would be started)", {"window": found[0] if found else None})
        cmd = await self.command("focus_window", {"app": win, "wait_s": 0})
        if _ok(cmd):
            self._remember_window(cmd)
            self.acted.append(f"focused {(_data(cmd).get('window') or {}).get('app') or win}")
            return StepResult(True, _data(cmd).get("message") or f"focused {win}", _data(cmd))
        error = _error(cmd)
        if "no open window" in error and launch:
            target = str((self.recipe.apps.get(app_id) or {}).get("launch") or win)
            started = await self.command("launch_app", {"app": target})
            if not _ok(started):
                return StepResult(False, _error(started))
            self.acted.append(f"started {target}")
        elif "no open window" in error and wait <= 0:
            return StepResult(False, error)
        else:
            await asyncio.sleep(1.0)  # the foreground lock may let go a moment later
        cmd = await self.command("focus_window", {"app": win, "wait_s": int(max(2, min(30, wait or 2)))},
                                 timeout=(wait or 2) + 20)
        if not _ok(cmd):
            return StepResult(False, _error(cmd))
        self._remember_window(cmd)
        self.acted.append(f"focused {(_data(cmd).get('window') or {}).get('app') or win}")
        return StepResult(True, _data(cmd).get("message") or f"focused {win}", _data(cmd))

    async def do_hotkey(self, step: dict[str, Any]) -> StepResult:
        keys = keys_for(step, self.os)
        shown = "+".join(keys)
        if self.dry_run:
            return StepResult(True, f"would press {shown} in {window_of(self.recipe, step.get('expect_window'))}",
                              skipped=True)
        cmd = await self.command("hotkey", {"keys": keys, **self._window_args(step)})
        if not _ok(cmd):
            return StepResult(False, _error(cmd))
        self.acted.append(f"pressed {shown}")
        return StepResult(True, f"pressed {shown} in {_data(cmd).get('window') or 'the window'}", _data(cmd))

    async def do_type(self, step: dict[str, Any]) -> StepResult:
        text = render(step["text"], self.values)
        if self.dry_run:
            return StepResult(True, f"would type {len(text)} character(s) into "
                              f"{window_of(self.recipe, step.get('expect_window'))}", skipped=True)
        cmd = await self.command("type_text", {"text": text, **self._window_args(step)},
                                 timeout=step.get("timeout_s"))
        if not _ok(cmd):
            return StepResult(False, _error(cmd))
        self.acted.append(f"typed {len(text)} character(s) into {_data(cmd).get('window')}")
        return StepResult(True, _data(cmd).get("message") or f"typed {len(text)} character(s)", _data(cmd))

    async def do_click(self, step: dict[str, Any]) -> StepResult:
        hit = self.hits.get(str(step.get("landmark") or ""))
        if hit is not None and not self.dry_run:  # exactly the control that was found, by its name in its place
            action, args = landmarks.click_command(hit, self.window_rect,
                                                   window_of(self.recipe, step.get("expect_window")))
            cmd = await self.command(action, args)
            if _ok(cmd):
                self.acted.append(f"clicked “{hit.name}”")
                return StepResult(True, f"clicked “{hit.name}” at ({hit.x}, {hit.y})", _data(cmd))
            if (cmd or {}).get("status") == "refused" or not (step.get("saved") or step.get("any")):
                return StepResult(False, _error(cmd))
        if step.get("saved"):
            saved = self.saved.get(step["saved"])
            if not saved:
                return StepResult(False, f"nothing was found for “{step['saved']}” before - nothing was clicked")
            texts, regions = [saved["text"]], [self._region_near(step["saved"], up=30, down=30, left=30)]
        else:
            texts, regions = texts_of(self.recipe, step.get("any") or [], self.values), self._regions(step)
        last = "nothing to click"
        for region in regions:
            for text in texts:
                args = {"text": text[:120], **self._window_args(step)}
                if region:
                    args["region"] = region
                if self.dry_run:
                    args["dry_run"] = True
                cmd = await self.command("click_text", args)
                if _ok(cmd):
                    data = _data(cmd)
                    if not self.dry_run:
                        self.acted.append(f"clicked “{data.get('matched')}”")
                    verb = "would click" if self.dry_run else "clicked"
                    return StepResult(True, f"{verb} “{data.get('matched')}” at ({data.get('x')}, {data.get('y')})",
                                      data, skipped=self.dry_run)
                last = _error(cmd)
                if (cmd or {}).get("status") == "refused":
                    return StepResult(False, last)
        return StepResult(False, last)

    async def do_verify(self, step: dict[str, Any]) -> StepResult:
        texts = texts_of(self.recipe, step.get("any") or ([step["text"]] if step.get("text") else []), self.values)
        absent = [_norm(t) for t in texts_of(self.recipe, step.get("absent") or [], self.values)]
        uses_input = bool(_TEMPLATE.search(json.dumps([step.get("text"), step.get("any")])))
        if self.dry_run and (uses_input or step.get("near")):
            return StepResult(True, "would check the typed text on the screen", skipped=True)
        minimum = float(step.get("min_score") or 0.85)
        if step.get("landmark") and not self.dry_run:
            known = await self.known_landmark(step)
            if known is not None:
                return known
            texts = [t for t in dict.fromkeys([*self.marks[step["landmark"]].names, *texts])][:10]
        deadline = time.monotonic() + float(step.get("timeout_s") or 6)
        regions = self._regions(step)
        last = "not found"
        rounds = 0
        while True:
            for index, region in enumerate(regions):
                # the agent reads again by itself until the text is there (one command, not one per read - the
                # app allows 20 device commands a minute); earlier regions get one quick look first
                remaining = max(0.0, deadline - time.monotonic())
                wait = 0.0 if (rounds == 0 and index < len(regions) - 1) else min(20.0, remaining)
                args: dict[str, Any] = {"find": [t[:120] for t in texts], **self._window_args(step), "limit": 200,
                                        "min_score": minimum, "wait_s": round(wait, 1)}
                if absent:
                    args["absent"] = [t[:120] for t in texts_of(self.recipe, step.get("absent") or [], self.values)]
                if region:
                    args["region"] = region
                if step.get("exact"):
                    args["exact"] = True
                cmd = await self.command("ocr_screen", args, timeout=wait + 40)
                if not _ok(cmd):
                    if (cmd or {}).get("status") == "refused":
                        return StepResult(False, _error(cmd))
                    last = _error(cmd)
                    continue
                data = _data(cmd)
                if isinstance((data.get("window") or {}).get("rect"), dict) and self.window_rect is None:
                    self.window_rect = data["window"]["rect"]
                hits = [m for m in data.get("matches") or [] if float(m.get("score") or 0) >= minimum]
                still = [line.get("text") for line in data.get("lines") or []
                         if any(a and a in _norm(line.get("text")) for a in absent)]
                if hits and not still:
                    hit = hits[0]
                    if step.get("save_as"):
                        self.saved[step["save_as"]] = {"text": hit.get("text"), "box": hit.get("box"),
                                                       "x": hit.get("x"), "y": hit.get("y")}
                    return StepResult(True, f"saw “{str(hit.get('text'))[:60]}” at ({hit.get('x')}, {hit.get('y')})",
                                      {"match": hit, "region": region})
                last = (f"still showing “{str(still[0])[:60]}”" if hits and still else
                        "did not see " + " / ".join(f"“{t[:40]}”" for t in texts[:4]))
            rounds += 1
            if time.monotonic() >= deadline - 0.2:
                return StepResult(False, last)
            await asyncio.sleep(VERIFY_POLL_S)

    async def run_step(self, step: dict[str, Any]) -> StepResult:
        action = step["action"]
        if action == "focus_or_launch":
            return await self.do_focus(step, launch=True, wait=float(step.get("timeout_s") or 20))
        if action in ("wait_window", "focus"):
            return await self.do_focus(step, launch=False, wait=float(step.get("timeout_s") or 10)
                                       if action == "wait_window" else 0)
        if action in ("hotkey", "key"):
            return await self.do_hotkey(step)
        if action == "type":
            return await self.do_type(step)
        if action == "click_text":
            return await self.do_click(step)
        if action == "verify_text":
            return await self.do_verify(step)
        if action == "wait":
            if not self.dry_run:
                await asyncio.sleep(min(10.0, float(step.get("seconds") or 0.5)))
            return StepResult(True, f"waited {float(step.get('seconds') or 0.5):.1f} s", skipped=self.dry_run)
        return StepResult(False, f"unknown action {action}")

    async def run(self) -> dict[str, Any]:
        steps = self.recipe.steps
        stopped: tuple[int, dict[str, Any], str] | None = None
        if self.marks and not self.dry_run:
            await self.recall_landmarks()
        for index, step in enumerate(steps, 1):
            if getattr(self.ctx, "cancelled", None) and self.ctx.cancelled():  # pragma: no cover - job cancel
                stopped = (index, step, "cancelled")
                break
            title = step.get("title") or step["action"]
            await self.say(f"{self.recipe.title} - step {index}/{len(steps)}: {title}…")
            res = await self.run_step(step)
            via = None
            if not res.ok:
                for fb in step.get("fallback") or []:
                    alt = await self.run_step(fb)
                    self.report.append(self._entry(fb, alt, fallback_of=step["id"]))
                    if not alt.ok:
                        res = StepResult(False, f"{res.detail}; fallback {fb['id']}: {alt.detail}")
                        break
                    via = "fallback"
                else:
                    if step.get("fallback"):
                        res = StepResult(True, f"done through the fallback ({res.detail})", res.data, res.skipped)
            if not res.ok and step.get("landmark") and not self.dry_run and step["action"] == "verify_text":
                changed = await self.stand_in(step)  # renamed or moved: what clearly does its job now
                if changed is not None:
                    res, via = changed, "landmark"
            self.report.append(self._entry(step, res, via=via))
            if not res.ok and not (step.get("optional") or step.get("hint")):
                stopped = (index, step, res.detail)
                break
        if stopped is not None and stopped[2] != "cancelled" and not self.dry_run:
            handed = await self.adaptive(stopped)
            if handed is not None:
                return handed
        out = self._result(stopped)
        if stopped is None and not self.dry_run and self.hits:
            note = await self.remember_landmarks()
            if note:
                out["message"] = out["summary"] = f"{out['message']} {note}"
        return out

    def operate_scope(self) -> Any:
        """The adaptive loop's scope for this run: the recipe's main app, the approved text (``approval.show``)
        and Enter only when the recipe itself presses it."""
        from app.services import ui_operate

        if not self.recipe.apps:
            return None
        app_id = next(iter(self.recipe.apps))
        app = self.recipe.apps[app_id]
        show = self.recipe.approval.get("show")
        text = str(self.values.get(show)) if show and self.values.get(show) not in (None, "") else None
        submit = any(s.get("action") == "key" and str(s.get("key")).lower() in ("enter", "return")
                     for s in _iter_steps(self.recipe.data))
        goal = self.recipe.describe(self.values).rstrip(".")
        prof = ui_operate.profile_for(str(app.get("launch") or app_id), goal)
        return ui_operate.Scope(goal=goal, app=prof, text=text, submit=submit)

    async def adaptive(self, stopped: tuple[int, dict[str, Any], str]) -> dict[str, Any] | None:
        """A step failed: instead of stopping, the adaptive loop (app/services/ui_operate.py) finds the rest by
        itself - same approval, same scope (this app, the approved text, Enter only if the recipe presses it). Not
        when text was already typed by an agent that cannot replace it (it would be typed twice)."""
        from app.services import ui_operate

        index, step, why = stopped
        if step.get("action") in ("focus_or_launch", "wait_window", "focus"):
            return None  # the window itself would not come up: looking inside it cannot help
        if re.search(r"(?i)not approved|refused|has the focus, not|policy", why):
            return None  # a rule said no: never worked around
        caps = set(getattr(self.device, "capabilities", None) or [])
        if any(a.startswith("typed") for a in self.acted) and "set_text" not in caps:
            return None
        scope = self.operate_scope()
        if scope is None:
            return None
        await self.say(f"{self.recipe.title}: step {index} did not work ({why[:120]}) - looking for it adaptively…")
        try:
            result = await ui_operate.Operator(self.device, scope, ctx=self.ctx, approval_ref=self.approval_ref,
                                               owner=self.owner).run()
        except Exception:  # the recipe's own report still says what happened
            logger.exception("adaptive fallback failed")
            return None
        acted = "; ".join(self.acted) or "nothing"
        result["recipe"] = self.recipe.id
        result["title"] = self.recipe.title
        result["steps"] = [*self.report, *[{"id": f"adaptive_{e['step']}", "action": e["action"],
                                            "status": "ok" if e["ok"] else "failed", "detail": e["detail"]}
                                           for e in result.get("steps") or []]]
        result["via"] = "adaptive"
        result["message"] = (f"Step {index} of “{self.recipe.title}” ({step.get('title') or step['id']}) did not "
                             f"work: {why}. Before that: {acted}. Then I looked for it adaptively: "
                             + result["message"])
        result["summary"] = result["message"]
        if not result.get("ok"):
            result["error"] = result["message"]
        return result

    @staticmethod
    def _entry(step: dict[str, Any], res: StepResult, *, via: str | None = None,
               fallback_of: str | None = None) -> dict[str, Any]:
        entry: dict[str, Any] = {"id": step["id"], "action": step["action"], "title": step.get("title") or "",
                                 "status": "dry_run" if res.skipped else ("ok" if res.ok else (
                                     "skipped" if step.get("optional") or step.get("hint") else "failed")),
                                 "detail": res.detail[:400]}
        if via:
            entry["via"] = via
        if fallback_of:
            entry["fallback_of"] = fallback_of
        where = res.data.get("match") or res.data
        if isinstance(where, dict) and where.get("x") is not None:
            entry["at"] = {"x": where.get("x"), "y": where.get("y")}
        return entry

    def _result(self, stopped: tuple[int, dict[str, Any], str] | None) -> dict[str, Any]:
        name = getattr(self.device, "name", "the device")
        done = stopped is None
        acted = "; ".join(self.acted) or "nothing"
        if self.dry_run:
            found = [e for e in self.report if e.get("at")]
            message = (f"Dry run of “{self.recipe.title}” on {name}: nothing was typed, pressed or clicked. "
                       + ("Found: " + "; ".join(f"{e['id']} at ({e['at']['x']}, {e['at']['y']})" for e in found)
                          if found else "Nothing was located.")
                       + ("" if done else f" Stopped at step {stopped[0]} ({stopped[1]['id']}): {stopped[2]}."))
        elif done:
            message = f"Done on {name}: {self.recipe.title}. What happened: {acted}."
        else:
            index, step, why = stopped
            message = (f"Stopped on {name} at step {index} ({step.get('title') or step['id']}): {why}. "
                       f"What happened before: {acted}. Nothing after that step ran.")
        return {"ok": done, "done": done and not self.dry_run, "status": "ok" if done else "failed",
                "recipe": self.recipe.id, "title": self.recipe.title, "device": name,
                "device_id": getattr(self.device, "id", None), "dry_run": self.dry_run, "steps": self.report,
                "acted": self.acted, "message": message, "summary": message,
                **({} if done else {"error": message, "retryable": False})}
