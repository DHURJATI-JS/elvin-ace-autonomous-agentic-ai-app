"""The skill file format: strict JSON manifest schema (Draft 2020-12), the tool contract and the templating rules.

A skill is ONE Markdown file. It starts with a JSON front matter block and continues with a Markdown body::

    ---json
    { "schema_version": "1.0", "name": "my-skill", ... }
    ---
    # My skill
    ## What it is
    ...

* :data:`SKILL_SCHEMA` is the contract for the manifest (``additionalProperties: false`` everywhere).
* A skill may have no tools and no steps (knowledge, style, a way of explaining or writing). Its ``## Instructions``
  section (:data:`INSTRUCTIONS_SECTION`) then says how the AI answers (app/skills/selection.py).
* :data:`TOOL_CONTRACT` mirrors docs/TOOLS.md (tool names, argument names, approval/network flags). Built-in skills
  may reference contract tools whose module is not loaded yet; custom skills need the tool in the live registry.
* Templating: step ``args`` may contain ``{{input.x}}``, ``{{steps.<id>.<field>}}`` and ``{{context.<key>}}`` with
  optional filters (``|default:<json>``, ``|json``, ``|join:", "``, ``|first``, ``|last``, ``|length``,
  ``|truncate:<n>``, ``|lower``, ``|upper``, ``|trim``, ``|urlencode``). A value that is exactly one template keeps
  its type
  (lists stay lists); a template inside a longer string is interpolated as text.
* ``routing`` (optional) holds what the planner needs to handle the skill's requests without rules of its own: trigger
  patterns per intent, the tools to offer, quick steps that need no AI model, wording for the steps timeline, and what
  the skill cannot do. app/skills/routing.py reads it; some fields are for built-in skills only.

``skills/SKILL_AUTHORING.md`` documents every field; a test keeps its embedded schema equal to this one.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus

from app.core.limits import LIMITS

__all__ = [
    "CATEGORIES", "CONDITION_OPS", "CONTEXT_KEYS", "FEATURES", "FILE_STATES", "INSTRUCTIONS_SECTION", "INTENTS",
    "MAX_FILE_BYTES", "MISSING", "NETWORK", "PLATFORMS", "REQUIRED_SECTIONS", "RISKS", "SCHEMA_VERSION", "SIGNALS",
    "SKILL_SCHEMA",
    "TOOL_CONTRACT", "ContractTool", "TemplateError", "TemplateRef", "contract_tool", "eval_condition",
    "iter_template_exprs", "next_version",
    "parse_template",
    "render_args", "render_body", "render_skill_markdown", "render_value", "semver_key", "split_front_matter",
    "version_greater",
]

SCHEMA_VERSION = "1.0"
NAME_PATTERN = r"^[a-z][a-z0-9-]{2,63}$"
SEMVER_PATTERN = r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z][0-9A-Za-z.-]{0,30})?$"
TOOL_NAME_PATTERN = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$"
STEP_ID_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"
PROP_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"
MAX_FILE_BYTES = LIMITS["skill_file_kb"] * 1024

CATEGORIES = ("web", "files", "media", "documents", "data", "communication", "social", "devices", "system",
              "travel", "shopping", "finance", "wellbeing", "memory", "voice", "code", "research", "productivity",
              "knowledge", "meta", "science", "art", "writing", "education")
#: Intent labels produced by the planner's fast intent detection (app/services/planner.py).
INTENTS = ("web", "browser", "github", "email", "social", "scam", "files", "document", "sheet", "slides", "data",
           "image_gen", "music_gen", "media_both", "media_play", "video_search", "device", "system", "trip", "price",
           "market", "news", "mood", "memory", "reminder", "notes", "todo", "contacts", "voice", "character",
           "code", "api", "skill", "cost", "knowledge", "vision", "general")
#: Optional runtimes / capabilities a skill may depend on (model manager features + integrations).
FEATURES = ("image", "music", "voice", "stt", "embeddings", "code_gpu", "rerank", "browser", "vision", "ocr",
            "devices", "email", "github")
PLATFORMS = ("any", "windows", "linux", "macos", "android", "ios")
RISKS = ("low", "medium", "high", "critical")
NETWORK = ("none", "local", "internet")
ON_FAIL = ("abort", "retry", "skip")
CONDITION_OPS = ("eq", "ne", "in", "not_in", "truthy", "falsy", "contains")
REQUIRED_SECTIONS = ("What it is", "When to use", "How to use", "Safety & limits", "Examples")
#: Optional section: rules for the answer itself. Required (and all there is) when a skill has no steps.
INSTRUCTIONS_SECTION = "Instructions"
#: ``routing``: a message property that also makes an intent a request (app/services/planner.py computes them).
SIGNALS = ("fresh", "question", "statement", "quote", "attachment")
#: ``routing``: what a quick step may ask of the message's files.
FILE_STATES = ("attachments", "no_attachments", "pictures", "documents")
ROUTE_LABEL_PATTERN = r"^[a-z][a-z0-9_-]{1,63}$"
WORDS_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"
MAX_ROUTE_PATTERN = 1500  # characters of one pattern in ``routing``, after its word lists are put in: 6000
#: Keys available as ``{{context.<key>}}`` while a skill runs.
CONTEXT_KEYS = ("user_text", "attachments", "chat_id", "today", "effort")
FILTERS = ("default", "json", "join", "first", "last", "length", "truncate", "lower", "upper", "trim",
           "urlencode")


def _text(min_len: int, max_len: int, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "minLength": min_len, "maxLength": max_len, **extra}


def _list(items: dict[str, Any], *, min_items: int = 0, max_items: int = 20, unique: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "array", "items": items, "minItems": min_items, "maxItems": max_items}
    if unique:
        out["uniqueItems"] = True
    return out


# A small, safe subset of JSON Schema for a skill's inputs/outputs (no $ref, no remote ids, no code).
_PROP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["type"],
    "properties": {
        "type": {"enum": ["string", "integer", "number", "boolean", "array", "object"]},
        "title": _text(1, 80),
        "description": _text(1, 300),
        "enum": {"type": "array", "minItems": 1, "maxItems": 50},
        "const": {},
        "default": {},
        "examples": {"type": "array", "maxItems": 5},
        "minimum": {"type": "number"},
        "maximum": {"type": "number"},
        "minLength": {"type": "integer", "minimum": 0, "maximum": 100000},
        "maxLength": {"type": "integer", "minimum": 1, "maximum": 100000},
        "pattern": _text(1, 200),
        "format": {"enum": ["uri", "email", "date", "date-time", "time"]},
        "items": {"$ref": "#/$defs/prop"},
        "minItems": {"type": "integer", "minimum": 0, "maximum": 1000},
        "maxItems": {"type": "integer", "minimum": 1, "maximum": 1000},
        "uniqueItems": {"type": "boolean"},
        "properties": {"type": "object", "maxProperties": 20,
                       "propertyNames": {"pattern": PROP_NAME_PATTERN},
                       "additionalProperties": {"$ref": "#/$defs/prop"}},
        "required": _list({"type": "string", "pattern": PROP_NAME_PATTERN}),
        "additionalProperties": {"type": "boolean"},
    },
}

_IO_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["type", "properties", "required", "additionalProperties"],
    "properties": {
        "type": {"const": "object"},
        "description": _text(1, 300),
        "properties": {"type": "object", "maxProperties": 20,
                       "propertyNames": {"pattern": PROP_NAME_PATTERN},
                       "additionalProperties": {"$ref": "#/$defs/prop"}},
        "required": _list({"type": "string", "pattern": PROP_NAME_PATTERN}),
        "additionalProperties": {"const": False},
    },
}

def _patterns(max_items: int) -> dict[str, Any]:
    return _list(_text(1, MAX_ROUTE_PATTERN), max_items=max_items)


_LABEL: dict[str, Any] = {"type": "string", "pattern": ROUTE_LABEL_PATTERN}
_TOOL: dict[str, Any] = {"type": "string", "pattern": TOOL_NAME_PATTERN}
#: One kind of request: the patterns that recognise it and the tools it gets.
_ROUTE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["intent", "about"],
    "properties": {
        "intent": _LABEL,
        "about": _text(5, 160),
        "patterns": _patterns(40),
        "unless": _patterns(12),
        "examples": _list(_text(3, 200), max_items=12),
        "tools": _list(_TOOL, max_items=24),
        "request": {"enum": ["verb", "always", "never"]},
        "request_if": _patterns(8),
        "request_if_verb": _patterns(4),
        "request_when": _list({"enum": list(SIGNALS)}, max_items=5),
        # built-in skills only, from here on
        "rank": {"type": "integer", "minimum": 1, "maximum": 999},
        "matcher": {"type": "string", "pattern": WORDS_NAME_PATTERN},
        "planner": {"type": "string", "pattern": WORDS_NAME_PATTERN},
        "covers": _list(_LABEL, max_items=8),
        "instead_of": _list(_LABEL, max_items=8),
        "route": {"enum": ["code"]},
        "web": {"enum": ["join", "own", "never"]},
        "knowledge": {"enum": ["answers", "plans"]},
        "must_run": {"enum": ["adding", "always", "making", "matched"]},
        "explicit": {"type": "boolean"},
        "never_adds": {"type": "boolean"},
        "runs": {"type": "boolean"},
        "mask": {"type": "boolean"},
        "no_delete": {"type": "object", "additionalProperties": False, "required": ["what", "page", "link"],
                      "properties": {"what": _text(2, 40), "page": _text(2, 40),
                                     "link": {"type": "string", "pattern": r"^/[a-z0-9/_#-]{1,60}$"}}},
        "direct": {"type": "object", "additionalProperties": False, "required": ["with", "unless"],
                   "properties": {"with": _list(_LABEL, max_items=12), "unless": _patterns(8),
                                  "alone": {"type": "boolean"}}},
    },
}
#: A step the planner can plan without the AI model: which request, which tool, and where its arguments come from.
_QUICK_STEP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["intent"],
    "properties": {
        "intent": {"oneOf": [_LABEL, _list(_LABEL, min_items=1, max_items=8)]},
        "with": _list(_LABEL, max_items=8),
        "without": _list(_LABEL, max_items=8),
        "when": _list({"enum": list(FILE_STATES)}, max_items=4),
        "unless_planned": _list({"type": "string", "pattern": r"^(\*|" + TOOL_NAME_PATTERN[1:-1] + ")$"}, max_items=8),
        "unless": _patterns(6),
        "find": _patterns(6),
        "maybe": _patterns(6),
        "strip": _patterns(8),
        "tool": _TOOL,
        "args": {"type": "object", "maxProperties": 20, "propertyNames": {"pattern": PROP_NAME_PATTERN}},
        "why": _text(3, 120),
        "rank": {"type": "integer", "minimum": 1, "maximum": 999},
        "plan": {"type": "string", "pattern": WORDS_NAME_PATTERN},  # built-in skills only
    },
}
_ROUTING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["intents"],
    "properties": {
        "words": {"type": "object", "maxProperties": 24, "propertyNames": {"pattern": WORDS_NAME_PATTERN},
                  "additionalProperties": _list(_text(1, 900), min_items=1, max_items=200)},
        "intents": {"type": "array", "minItems": 0, "maxItems": 12, "items": {"$ref": "#/$defs/route"}},
        "steps": {"type": "array", "maxItems": 24, "items": {"$ref": "#/$defs/quick_step"}},
        "labels": {"type": "object", "maxProperties": 60, "propertyNames": {"pattern": TOOL_NAME_PATTERN},
                   "additionalProperties": {"oneOf": [
                       _text(3, 160),
                       {"type": "array", "minItems": 1, "maxItems": 40, "items": {
                           "type": "object", "additionalProperties": False, "required": ["text"],
                           "properties": {"text": _text(3, 160), "if": {
                               "type": "object", "minProperties": 1, "maxProperties": 4,
                               "propertyNames": {"pattern": r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)?$"}}}}},
                   ]}},
        # built-in skills only, from here on
        "phrases": {"type": "object", "maxProperties": 80, "propertyNames": {"pattern": WORDS_NAME_PATTERN},
                    "additionalProperties": _text(1, MAX_ROUTE_PATTERN)},
        "names": {"type": "object", "maxProperties": 12, "propertyNames": {"pattern": WORDS_NAME_PATTERN},
                  "additionalProperties": {"type": "object", "maxProperties": 200,
                                           "additionalProperties": _text(1, 300)}},
        "adds": _list(_TOOL),
        "full_results": _list(_TOOL),
        "answers": _list(_TOOL),
        "shows": {"type": "object", "maxProperties": 12, "propertyNames": {"pattern": TOOL_NAME_PATTERN},
                  "additionalProperties": {
                      "type": "object", "additionalProperties": False, "required": ["text"],
                      "properties": {"text": {"type": "string", "pattern": WORDS_NAME_PATTERN},
                                     "title": {"type": "string", "pattern": WORDS_NAME_PATTERN}}}},
        "limits": {"type": "array", "maxItems": 12, "items": {
            "type": "object", "additionalProperties": False, "required": ["patterns", "reply"],
            "properties": {"patterns": _patterns(12), "unless": _patterns(6), "reply": _text(10, 1500),
                           "check": {"type": "string", "pattern": WORDS_NAME_PATTERN},
                           "examples": _list(_text(3, 200), max_items=8)}}},
        "notes": {"type": "array", "maxItems": 6, "items": {
            "type": "object", "additionalProperties": False, "required": ["intents", "text"],
            "properties": {"intents": _list(_LABEL, min_items=1, max_items=12), "text": _text(10, 1500)}}},
        "when_asked": {"type": "object", "maxProperties": 12, "propertyNames": {"pattern": TOOL_NAME_PATTERN},
                       "additionalProperties": _patterns(8)},
        "research": {"type": "object", "additionalProperties": False,
                     "required": ["questions", "current", "known", "own_data", "own_only", "define", "names"],
                     "properties": {k: _patterns(8) for k in ("questions", "asked", "site", "front_page", "also_web",
                                                              "current", "known", "own_data", "own_only", "define",
                                                              "names")}},
    },
}

SKILL_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "urn:elvin-ace:skill-manifest:1.0",
    "title": "Elvin Ace skill manifest",
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "name", "version", "title", "summary", "description", "category", "builtin",
                 "permanent", "author", "triggers", "inputs", "outputs", "tools", "procedure", "safety", "limits",
                 "compatibility", "examples", "disclaimer"],
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "name": {"type": "string", "pattern": NAME_PATTERN},
        "version": {"type": "string", "pattern": SEMVER_PATTERN},
        "title": _text(3, 80),
        "summary": _text(10, 200),
        "description": _text(80, 4000),
        "category": {"enum": list(CATEGORIES)},
        "builtin": {"type": "boolean"},
        "permanent": {"type": "boolean"},
        "author": _text(2, 80),
        "triggers": {
            "type": "object",
            "additionalProperties": False,
            "required": ["keywords", "patterns", "intents"],
            "properties": {
                "keywords": _list(_text(2, 40), min_items=1, max_items=30),
                "patterns": _list(_text(1, 200), max_items=10),
                "intents": _list({"enum": list(INTENTS)}, max_items=8),
            },
        },
        "routing": {"$ref": "#/$defs/routing"},
        "inputs": {"$ref": "#/$defs/io"},
        "outputs": {"$ref": "#/$defs/io"},
        "tools": _list({"type": "string", "pattern": TOOL_NAME_PATTERN}, max_items=20),
        "procedure": {"type": "array", "minItems": 0, "maxItems": 30, "items": {"$ref": "#/$defs/step"}},
        "handler": {"type": "string", "pattern": r"^builtin:[a-z][a-z0-9-]{2,63}$"},
        "safety": {
            "type": "object",
            "additionalProperties": False,
            "required": ["risk", "confirm_actions", "requires_password", "boundaries", "network"],
            "properties": {
                "risk": {"enum": list(RISKS)},
                "confirm_actions": _list({"type": "string", "pattern": TOOL_NAME_PATTERN}),
                "requires_password": {"type": "boolean"},
                "boundaries": _list(_text(5, 300), min_items=1, max_items=12),
                "network": {"enum": list(NETWORK)},
            },
        },
        "limits": {
            "type": "object",
            "additionalProperties": False,
            "required": ["max_runtime_s", "max_steps", "max_calls_per_hour"],
            "properties": {
                "max_runtime_s": {"type": "integer", "minimum": 5, "maximum": 3600},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": 30},
                "max_calls_per_hour": {"type": "integer", "minimum": 1, "maximum": 1000},
            },
        },
        "compatibility": {
            "type": "object",
            "additionalProperties": False,
            "required": ["min_app_version", "requires_features", "platforms"],
            "properties": {
                "min_app_version": {"type": "string", "pattern": SEMVER_PATTERN},
                "requires_features": _list({"enum": list(FEATURES)}),
                "platforms": _list({"enum": list(PLATFORMS)}, min_items=1, max_items=6),
            },
        },
        "examples": {
            "type": "array", "minItems": 1, "maxItems": 10,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["prompt", "expected", "inputs"],
                "properties": {"prompt": _text(3, 500), "expected": _text(3, 500), "inputs": {"type": "object"}},
            },
        },
        "disclaimer": _text(10, 500),
    },
    "$defs": {
        "prop": _PROP_SCHEMA,
        "io": _IO_SCHEMA,
        "condition": {
            "type": "object",
            "additionalProperties": False,
            "required": ["var", "op"],
            "properties": {
                "var": {"type": "string", "pattern": r"^(input|steps|context)(\.[A-Za-z0-9_-]+){1,6}$"},
                "op": {"enum": list(CONDITION_OPS)},
                "value": {},
            },
        },
        "step": {
            "type": "object",
            "additionalProperties": False,
            "required": ["id", "title", "tool", "args", "on_fail", "confirm"],
            "properties": {
                "id": {"type": "string", "pattern": STEP_ID_PATTERN},
                "title": _text(3, 120),
                "tool": {"type": "string", "pattern": TOOL_NAME_PATTERN},
                "args": {"type": "object", "maxProperties": 20, "propertyNames": {"pattern": PROP_NAME_PATTERN}},
                "on_fail": {"enum": list(ON_FAIL)},
                "confirm": {"type": "boolean"},
                "retries": {"type": "integer", "minimum": 1, "maximum": 3},
                "when": {"$ref": "#/$defs/condition"},
            },
        },
        "routing": _ROUTING_SCHEMA,
        "route": _ROUTE_SCHEMA,
        "quick_step": _QUICK_STEP_SCHEMA,
    },
}


# --------------------------------------------------------------------------- the tool contract (docs/TOOLS.md)
@dataclass(frozen=True)
class ContractTool:
    name: str
    required: tuple[str, ...]
    optional: tuple[str, ...]
    approval: bool = False  # [A] in docs/TOOLS.md
    network: str = "none"  # none | local | internet
    owner: str = ""

    @property
    def args(self) -> tuple[str, ...]:
        return self.required + self.optional


def _c(owner: str, rows: dict[str, tuple[tuple[str, ...], tuple[str, ...], str]]) -> dict[str, ContractTool]:
    out = {}
    for name, (req, opt, flags) in rows.items():
        network = "internet" if "I" in flags else "local" if "L" in flags else "none"
        out[name] = ContractTool(name, tuple(req), tuple(opt), approval="A" in flags, network=network, owner=owner)
    return out


TOOL_CONTRACT: dict[str, ContractTool] = {
    **_c("delete", {  # app/skills/delete_tools.py: each asks with the list of what would go
        "media.delete": (("which",), ("kind",), "A"),
        "memory.forget": (("which",), (), "A"),
        "notes.delete": (("which",), (), "A"),
        "todo.delete": (("which",), (), "A"),
        "reminder.delete": (("which",), (), "A"),
        "contacts.delete": (("which",), (), "A"),
    }),
    **_c("skills", {
        "memory.search": (("query",), ("kinds", "k"), ""),
        "memory.remember": (("kind", "content"), (), ""),
        "knowledge.search": (("query",), ("domain", "k"), ""),
        "knowledge.learn": (("domain", "title", "description"), ("indicators", "source_kind", "source_ref",
                                                                  "severity"), ""),
        "knowledge.match": (("text",), ("domains", "k"), ""),
        "skills.search": (("query",), ("k",), ""),
        "docs.search": (("query",), ("limit",), ""),
        "skills.create": (("manifest", "body"), (), "A"),
        "skills.load": (("name",), (), ""),
        "skills.unload": (("name",), (), ""),
        "api.find_alternative": (("task",), ("limit",), "I"),
        "answer.compose": (("instruction",), ("data", "style", "max_words"), ""),
    }),
    **_c("files", {
        "files.search": (("query",), ("category", "limit"), ""),
        "files.list": ((), ("folder", "offset", "limit"), ""),
        "files.request_access": (("purpose",), ("query", "file_id"), ""),
        "files.read": (("file_id",), (), ""),
        "files.create": (("name", "done"), ("content", "content_b64", "category", "project_id"), ""),
        "files.write": (("file_id", "content", "done"), ("note",), ""),
        "files.move": (("file_id", "folder"), (), ""),
        "files.rename": (("file_id", "name"), (), ""),
        "files.delete": ((), ("file_id", "which", "reason"), "A"),
        "files.undelete": (("which",), (), ""),
        "files.versions": (("file_id",), (), ""),
        "files.restore": (("file_id", "version_no"), (), "A"),
    }),
    **_c("office", {
        "office.create_document": (("title", "brief"), ("theme", "images"), ""),
        "office.create_sheet": (("title",), ("brief", "rows"), ""),
        "office.create_slides": (("title", "brief"), ("slides", "theme", "flux_backgrounds"), ""),
        "office.edit": (("file_id", "instruction"), (), ""),
        "office.export": (("file_id", "format"), (), ""),
    }),
    **_c("browser", {
        "web.search": (("query",), ("limit",), "I"),
        "web.fetch": (("url",), (), "I"),
        "browser.open": (("url",), ("tab",), "I"),
        "browser.scan": ((), ("tab",), "I"),
        "browser.screenshot": ((), ("tab", "grid"), "I"),
        "browser.ocr": ((), ("tab",), "I"),
        "browser.locate": (("target",), ("tab",), "I"),
        "browser.click": ((), ("target", "element_id", "x", "y", "tab"), "I"),
        "browser.type": (("text",), ("target", "tab"), "I"),
        "browser.press": (("key",), ("tab",), "I"),
        "browser.scroll": (("dy",), ("tab",), "I"),
        "browser.wait": ((), ("seconds", "text"), "I"),
        "browser.read": ((), ("tab",), "I"),
        "browser.download": (("url",), (), "I"),
        "products.track": (("url",), ("target_price",), "I"),
        "products.check": ((), ("product_id",), "I"),
    }),
    **_c("insights", {
        "news.latest": (("category",), ("limit", "region"), "I"),
        "news.update": ((), (), "I"),
        "scam.check": (("text",), (), ""),
        "market.quote": (("symbol",), (), "I"),
        "market.history": (("symbol",), ("days",), "I"),
        "market.montecarlo": (("symbol",), ("days", "paths"), "I"),
        "market.project_savings": (("monthly", "years", "annual_return"),
                                   ("volatility", "initial", "paths", "seed", "currency"), ""),
        "data.analyze_sheet": (("file_id",), (), ""),
        "data.chart_from_image": (("file_id",), (), ""),
        "viz.create": (("title", "chart", "data"), ("insight",), ""),
        "viz.ask": (("viz_id", "question"), (), ""),
        "planner.trip": (("destination", "days"), ("budget", "interests"), "I"),
        "estimate.from_drawing": (("file_id",), (), "I"),
        "receipts.to_sheet": (("file_ids",), (), ""),
    }),
    **_c("comms", {
        "notes.add": (("title", "body"), (), ""),
        "notes.search": ((), ("query",), ""),
        "todo.add": (("title",), ("due", "priority"), ""),
        "todo.list": ((), ("done",), ""),
        "todo.complete": ((), ("todo_id", "todo"), ""),
        "todo.change": (("todo",), ("title", "due", "priority", "notes"), ""),
        "notes.change": (("note",), ("add", "title", "tags", "body"), ""),
        "reminder.change": (("reminder",), ("when", "new_text", "repeat"), ""),
        "reminder.stop": (("reminder",), (), ""),
        "contacts.change": (("contact",), ("name", "email", "phone", "notes"), ""),
        "reminder.add": (("text", "when"), (), ""),
        "contacts.find": ((), ("query",), ""),
        "contacts.add": (("name",), ("email", "phone"), ""),
        "email.draft": (("intent",), ("to", "subject"), ""),
        "email.change": (("draft",), ("to", "subject", "instruction"), ""),
        "email.send": (("draft_id",), ("to",), "AI"),
        "email.triage": ((), ("limit",), "I"),
        "guard.scan_inbox": ((), ("limit",), "I"),
        "guard.block_sender": (("channel", "address", "reason"), (), "A"),
        "social.scan": (("platform",), (), "I"),
        "social.send": (("platform", "contact", "text"), (), "AI"),
    }),
    **_c("media", {
        "image.generate": (("prompt",), ("count", "aspect", "purpose"), ""),
        "music.generate": (("prompt",), ("lyrics", "duration", "instrumental"), ""),
        "media.play": ((), ("query", "mood", "kind"), "I"),
        "media.search_videos": ((), ("query", "mood"), "I"),
        "media.show": (("links",), (), ""),
        "voice.speak": (("text",), ("character_id",), ""),
        "voice.transcribe": (("file_id",), (), ""),
        "mood.today": ((), (), ""),
    }),
    **_c("devices", {
        "device.list": ((), (), "L"),
        "device.open_url": (("device", "url"), (), "L"),
        "device.launch_app": (("device", "app"), (), "L"),
        "device.screenshot": (("device",), (), "L"),
        "device.click_text": (("device", "text"), (), "L"),
        "device.type": (("device", "text"), (), "L"),
        "device.power": (("device", "action"), (), "AL"),
        "device.claude_code": (("device", "folder", "instruction"), (), "AL"),
        "device.command": (("device", "action", "args"), (), "L"),
        "device.block": ((), ("device_id", "client_id"), "AL"),
        "phone.list": ((), (), "L"),
        "phone.info": ((), ("phone",), "L"),
        "phone.screenshot": ((), ("phone",), "L"),
        "phone.open_url": (("url",), ("phone",), "L"),
        "phone.launch_app": (("app",), ("phone",), "L"),
        "phone.tap": (("x", "y"), ("phone",), "AL"),
        "phone.swipe": (("x1", "y1", "x2", "y2"), ("ms", "phone"), "AL"),
        "phone.type": (("text",), ("phone",), "AL"),
        "phone.key": (("key",), ("phone",), "L"),
    }),
    **_c("code", {
        "code.task": (("project", "instruction"), (), ""),
        "code.run": (("project", "command"), (), "A"),
        "code.scan_vulns": (("project",), (), ""),
        "code.bug_hunt": (("project",), (), ""),
        "github.create_repo": (("name",), ("private", "description"), "AI"),
        "github.push": (("repo",), ("project", "folder", "message"), "AI"),
        "github.clone": (("url",), (), "I"),
    }),
    **_c("models", {
        "models.ask": (("name", "prompt"), ("folder", "fallback"), "I"),  # a registered model can be a cloud service
        "models.list": ((), (), ""),
    }),
    **_c("activity", {
        "activity.search": ((), ("query", "actor", "kind", "since", "until", "limit"), ""),
        "text.fields": (("text",), ("given", "words", "patterns", "choices"), ""),
        "context.here": ((), ("place", "when", "until"), ""),
        "weather.forecast": ((), ("place", "when", "units"), "I"),
        "web.compare": (("about", "columns"), ("find", "searches", "pages", "need", "sort", "max_price", "open_now",
                                               "read", "rows", "avoid"), "I"),
    }),
    **_c("math", {
        "math.calculate": (("expression",), (), ""),
        "math.convert": (("value", "unit", "to"), (), ""),
        "math.count": (("text",), ("what",), ""),
    }),
    **_c("system", {
        "system.status": ((), (), ""),
    }),
}


def contract_tool(name: str) -> ContractTool | None:
    return TOOL_CONTRACT.get(name)


# --------------------------------------------------------------------------- versions
_SEMVER_RE = re.compile(SEMVER_PATTERN)


def semver_key(version: str) -> tuple[int, int, int, int, str]:
    """Sort key for semantic versions; a pre-release sorts before its release. Raises ValueError."""
    m = _SEMVER_RE.match(version or "")
    if not m:
        raise ValueError(f"not a semantic version: {version!r}")
    pre = (m.group(4) or "")[1:]
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), 0 if pre else 1, pre


def version_greater(new: str, old: str) -> bool:
    try:
        return semver_key(new) > semver_key(old)
    except ValueError:
        return False


#: What a skill can use that older versions of Elvin Ace do not have, with the first version that has it: a tool
#: ("tool:<name>"), a key of ``routing`` ("routing:<key>") or of one of its intents ("intent:<key>"). A skill that uses
#: one declares at least that ``compatibility.min_app_version``, so an older app refuses it with a clear message instead
#: of a schema error. Nothing is ever removed from the format: a skill made for an older version always imports.
#: The first published version: everything that is not in FEATURES_SINCE is in it
FIRST_RELEASE = "1.0.0"
FEATURES_SINCE: dict[str, str] = {
    **{f"tool:phone.{name}": "1.1.0" for name in ("list", "info", "screenshot", "open_url", "launch_app", "tap",
                                                    "swipe", "type", "key")},  # Android phones through adb
}


def features_used(manifest: dict[str, Any]) -> set[str]:
    """The tools and routing keys a skill uses, named as in :data:`FEATURES_SINCE`."""
    routing = manifest.get("routing") if isinstance(manifest.get("routing"), dict) else {}
    tools = set(manifest.get("tools") or ())
    tools |= {s.get("tool") for s in manifest.get("procedure") or () if isinstance(s, dict) and s.get("tool")}
    tools |= {t for r in routing.get("intents") or () if isinstance(r, dict) for t in r.get("tools") or ()}
    tools |= {s.get("tool") for s in routing.get("steps") or () if isinstance(s, dict) and s.get("tool")}
    out = {f"tool:{t}" for t in tools if isinstance(t, str)} | {f"routing:{k}" for k in routing}
    return out | {f"intent:{k}" for r in routing.get("intents") or () if isinstance(r, dict) for k in r}


def needed_version(manifest: dict[str, Any]) -> tuple[str, str] | None:
    """``(version, feature)`` of the newest feature the skill uses that is listed in :data:`FEATURES_SINCE`."""
    found = [(v, f) for f in features_used(manifest) if (v := FEATURES_SINCE.get(f))]
    return max(found, key=lambda vf: semver_key(vf[0])) if found else None


def next_version(version: str) -> str:
    """The next patch version: 1.2.3 -> 1.2.4 (a pre-release moves on too: 1.0.0-beta -> 1.0.1)."""
    major, minor, patch, _, _ = semver_key(version)
    return f"{major}.{minor}.{patch + 1}"


# --------------------------------------------------------------------------- front matter
def render_skill_markdown(manifest: dict[str, Any], body: str) -> str:
    """Assemble a skill file from a manifest and its Markdown body."""
    return "---json\n" + json.dumps(manifest, indent=2, ensure_ascii=False) + "\n---\n" + body.strip() + "\n"


def render_body(title: str, sections: dict[str, str]) -> str:
    """Markdown body with the required sections, in order (``sections`` keyed by the section title), and the
    instructions after "How to use" when there are any."""
    parts = [f"# {title}", ""]
    for name in REQUIRED_SECTIONS:
        parts += [f"## {name}", "", sections.get(name, "").strip(), ""]
        if name == "How to use" and sections.get(INSTRUCTIONS_SECTION, "").strip():
            parts += [f"## {INSTRUCTIONS_SECTION}", "", sections[INSTRUCTIONS_SECTION].strip(), ""]
    return "\n".join(parts).strip() + "\n"


_OPEN_RE = re.compile(r"\A---json[ \t]*\r?\n")
_CLOSE_RE = re.compile(r"^---[ \t]*\r?$", re.M)


def split_front_matter(text: str) -> tuple[str, str]:
    """``(json_text, markdown_body)``. Raises ValueError when the ``---json`` block is missing or unterminated."""
    if text.startswith("﻿"):
        text = text[1:]
    m = _OPEN_RE.match(text)
    if not m:
        raise ValueError("the file must start with a '---json' line (JSON front matter)")
    rest = text[m.end():]
    end = _CLOSE_RE.search(rest)
    if not end:
        raise ValueError("the JSON front matter is not closed by a '---' line")
    return rest[:end.start()], rest[end.end():].lstrip("\r\n")


# --------------------------------------------------------------------------- templating
class TemplateError(ValueError):
    """A template expression is malformed or references something that does not exist."""


class _Missing:
    _inst: _Missing | None = None

    def __new__(cls) -> _Missing:
        if cls._inst is None:
            cls._inst = super().__new__(cls)
        return cls._inst

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


#: A template that resolves to nothing (optional input not given, skipped step...). Whole-value args are omitted.
MISSING: Any = _Missing()

TEMPLATE_RE = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")
_WHOLE_RE = re.compile(r"\A\s*\{\{\s*([^{}]*?)\s*\}\}\s*\Z")
_PATH_RE = re.compile(r"\A(input|steps|context)((?:\.[A-Za-z0-9_-]+){1,6})\Z")


@dataclass
class TemplateRef:
    raw: str
    namespace: str
    path: list[str]
    filters: list[tuple[str, Any]] = field(default_factory=list)

    @property
    def dotted(self) -> str:
        return ".".join([self.namespace, *self.path])


def split_pipes(expr: str) -> list[str]:
    """Split on ``|`` outside double quotes."""
    parts, buf, quoted, escaped = [], [], False, False
    for ch in expr:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and quoted:
            buf.append(ch)
            escaped = True
            continue
        if ch == '"':
            quoted = not quoted
        if ch == "|" and not quoted:
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if quoted:
        raise TemplateError(f"unterminated string in template {{{{{expr}}}}}")
    parts.append("".join(buf).strip())
    return parts


def parse_template(expr: str) -> TemplateRef:
    """Parse the inside of ``{{ ... }}``. Raises TemplateError."""
    parts = split_pipes(expr.strip())
    parts[0] = re.sub(r"\[(\d+)\]", r".\1", parts[0])  # steps.s1.results[0].email == steps.s1.results.0.email
    m = _PATH_RE.match(parts[0])
    if not m:
        raise TemplateError(f"bad template path '{parts[0]}' (use input.<name>, steps.<id>.<field> or "
                            f"context.<key>)")
    namespace, path = m.group(1), [seg for seg in m.group(2).split(".") if seg]
    filters: list[tuple[str, Any]] = []
    for raw_filter in parts[1:]:
        name, _, arg_text = raw_filter.partition(":")
        name = name.strip()
        if name not in FILTERS:
            raise TemplateError(f"unknown filter '{name}' (allowed: {', '.join(FILTERS)})")
        arg: Any = None
        if arg_text.strip():
            try:
                arg = json.loads(arg_text.strip())
            except ValueError as exc:
                raise TemplateError(f"filter '{name}' needs a JSON literal argument, got {arg_text.strip()!r}") \
                    from exc
        if name == "default" and not arg_text.strip():
            raise TemplateError("filter 'default' needs a value, e.g. |default:\"\"")
        if name == "truncate" and not (isinstance(arg, int) and 1 <= arg <= 100000):
            raise TemplateError("filter 'truncate' needs an integer, e.g. |truncate:200")
        if name == "join" and arg is not None and not isinstance(arg, str):
            raise TemplateError("filter 'join' needs a string separator, e.g. |join:\", \"")
        filters.append((name, arg))
    if namespace == "context" and path[0] not in CONTEXT_KEYS:
        raise TemplateError(f"unknown context key '{path[0]}' (allowed: {', '.join(CONTEXT_KEYS)})")
    if namespace == "steps" and len(path) < 1:
        raise TemplateError("steps templates need a step id: steps.<id>.<field>")
    return TemplateRef(expr, namespace, path, filters)


def iter_template_exprs(value: Any) -> Iterator[str]:
    """Every ``{{ ... }}`` expression inside a (nested) args value."""
    if isinstance(value, str):
        for m in TEMPLATE_RE.finditer(value):
            yield m.group(1)
    elif isinstance(value, dict):
        for v in value.values():
            yield from iter_template_exprs(v)
    elif isinstance(value, list):
        for v in value:
            yield from iter_template_exprs(v)


class Placeholder:
    """Stands for a value that only exists at run time (dry-run tests)."""

    def __init__(self, label: str) -> None:
        self.label = label

    def __str__(self) -> str:
        return f"<{self.label}>"

    def __repr__(self) -> str:
        return f"Placeholder({self.label})"


def _lookup(base: Any, path: list[str], label: str) -> Any:
    cur = base
    for i, seg in enumerate(path):
        if isinstance(cur, Placeholder):
            return Placeholder(label)
        if cur is MISSING or cur is None:
            return MISSING
        if isinstance(cur, dict):
            cur = cur.get(seg, MISSING)
        elif isinstance(cur, (list, tuple)) and seg.isdigit():
            idx = int(seg)
            cur = cur[idx] if idx < len(cur) else MISSING
        else:
            return MISSING
        if i == len(path) - 1 and isinstance(cur, Placeholder):
            return Placeholder(label)
    return cur


def _apply_filters(value: Any, filters: list[tuple[str, Any]]) -> Any:
    for name, arg in filters:
        if name == "default":
            if value is MISSING or value is None or value == "":
                value = arg
            continue
        if value is MISSING:
            continue
        if isinstance(value, Placeholder):
            if name == "length":
                value = 1
            elif name in ("json", "join", "lower", "upper", "trim", "truncate", "urlencode"):
                value = str(value)
            continue
        if name == "json":
            value = json.dumps(value, ensure_ascii=False, default=str)
        elif name == "join":
            sep = ", " if arg is None else arg
            value = sep.join(str(v) for v in value) if isinstance(value, (list, tuple)) else str(value)
        elif name == "first":
            value = value[0] if isinstance(value, (list, tuple)) and value else MISSING
        elif name == "last":
            value = value[-1] if isinstance(value, (list, tuple)) and value else MISSING
        elif name == "length":
            value = len(value) if isinstance(value, (list, tuple, dict, str)) else 0
        elif name == "truncate":
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
            value = text if len(text) <= arg else text[: max(1, arg - 1)] + "…"
        elif name == "lower":
            value = str(value).lower()
        elif name == "upper":
            value = str(value).upper()
        elif name == "trim":
            value = str(value).strip()
        elif name == "urlencode":
            value = quote_plus(value if isinstance(value, str) else _as_text(value))
    return value


def resolve(ref: TemplateRef, scope: dict[str, Any]) -> Any:
    base = scope.get(ref.namespace, {})
    value = _lookup(base, ref.path, ref.dotted)
    return _apply_filters(value, ref.filters)


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Placeholder):
        return str(value)
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, bool):
        return "true" if value else "false"
    return "" if value is None else str(value)


def render_value(value: Any, scope: dict[str, Any], *,
                 typed: Callable[[Placeholder], Any] | None = None, strict_embedded: bool = False) -> Any:
    """Render templates in ``value`` (recursively). Whole-value templates keep their type; MISSING propagates for
    whole-value templates; embedded MISSING becomes "" (or raises with ``strict_embedded``)."""
    if isinstance(value, str):
        whole = _WHOLE_RE.match(value)
        if whole:
            out = resolve(parse_template(whole.group(1)), scope)
            if isinstance(out, Placeholder) and typed is not None:
                return typed(out)
            return out

        def sub(m: re.Match[str]) -> str:
            ref = parse_template(m.group(1))
            out = resolve(ref, scope)
            if out is MISSING:
                if strict_embedded:
                    raise TemplateError(f"{{{{{ref.dotted}}}}} has no value here (add |default:\"\")")
                return ""
            return _as_text(out)

        return TEMPLATE_RE.sub(sub, value)
    if isinstance(value, dict):
        out_dict = {}
        for k, v in value.items():
            rendered = render_value(v, scope, typed=None, strict_embedded=strict_embedded)
            if rendered is not MISSING:
                out_dict[k] = rendered
        return out_dict
    if isinstance(value, list):
        return [x for x in (render_value(v, scope, typed=None, strict_embedded=strict_embedded) for v in value)
                if x is not MISSING]
    return value


def render_args(args: dict[str, Any], scope: dict[str, Any], *,
                typed_for: Callable[[str, Placeholder], Any] | None = None,
                strict_embedded: bool = False) -> tuple[dict[str, Any], set[str]]:
    """Render a step's args. Returns ``(args, placeholder_args)``; args resolving to MISSING are omitted.
    ``placeholder_args`` are the top-level args that hold run-time placeholders (dry-run only)."""
    out: dict[str, Any] = {}
    placeholders: set[str] = set()
    for key, raw in (args or {}).items():
        typed = (lambda p, k=key: typed_for(k, p)) if typed_for else None
        value = render_value(raw, scope, typed=typed, strict_embedded=strict_embedded)
        if value is MISSING:
            continue
        if _contains_placeholder(raw, scope):
            placeholders.add(key)
        out[key] = value
    return out, placeholders


def _contains_placeholder(raw: Any, scope: dict[str, Any]) -> bool:
    for expr in iter_template_exprs(raw):
        try:
            ref = parse_template(expr)
        except TemplateError:
            continue
        if isinstance(_lookup(scope.get(ref.namespace, {}), ref.path, ref.dotted), Placeholder):
            return True
    return False


def eval_condition(cond: dict[str, Any] | None, scope: dict[str, Any]) -> bool:
    """Evaluate a step's ``when`` condition. Placeholders (dry-run) count as true so every step gets exercised."""
    if not cond:
        return True
    parts = cond["var"].split(".")
    value = _lookup(scope.get(parts[0], {}), parts[1:], cond["var"])
    if isinstance(value, Placeholder):
        return True
    op = cond["op"]
    expected = cond.get("value")
    present = value is not MISSING and value is not None
    if op == "truthy":
        return present and bool(value)
    if op == "falsy":
        return not (present and bool(value))
    if op == "eq":
        return present and value == expected
    if op == "ne":
        return not present or value != expected
    if op == "in":
        return present and isinstance(expected, list) and value in expected
    if op == "not_in":
        return not (present and isinstance(expected, list) and value in expected)
    if op == "contains":
        if not present:
            return False
        if isinstance(value, str):
            return isinstance(expected, str) and expected.lower() in value.lower()
        if isinstance(value, (list, tuple)):
            return expected in value
        return False
    return False
