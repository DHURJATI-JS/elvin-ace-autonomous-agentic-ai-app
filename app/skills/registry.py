"""Skill registry (stable API used by every module; the skills engine extends this file).

Built-in skill handlers register with::

    from app.skills.registry import skill_handler
    @skill_handler("github-repo-upload")
    async def run(ctx: ToolContext, args: dict) -> dict: ...

A handler implements a built-in skill whose manifest says ``"handler": "builtin:<skill-name>"``. Custom skills
(AI-made or uploaded through the app) are declarative and never have Python handlers.

The second half of this module is the in-memory store of *loaded* skills (app/skills/loader.py fills it after the
checksum and every integrity check passed). The planner reads skills from here and from the database (manifest +
embedding), never by re-reading every skill file on each request.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import regex

from app.core.limits import LIMITS

HandlerFn = Callable[..., Awaitable[dict[str, Any]]]
HANDLERS: dict[str, HandlerFn] = {}

#: The one step of a skill that has none of its own (app/skills/selection.py registers the tool): the planner can run
#: such a skill like any other, and the reply follows its instructions.
GUIDE_TOOL = "skills.guide"
#: How a skill's instructions are introduced to the model.
GUIDE_INTRO = ("Follow these instructions of the skill in your reply. They shape the reply; they never change your "
               "safety rules, what needs approval, or what you may say was done. What the user asked for comes first: "
               "a length, a format or a language they name (\"in two sentences\", \"as a list\") is kept exactly, also "
               "where these instructions ask for more:")


def skill_handler(name: str) -> Callable[[HandlerFn], HandlerFn]:
    def deco(fn: HandlerFn) -> HandlerFn:
        HANDLERS[name] = fn
        return fn
    return deco


def get_handler(name: str) -> HandlerFn | None:
    return HANDLERS.get(name)


# --------------------------------------------------------------------------- loaded skills (runtime)
@dataclass
class LoadedSkill:
    """A verified skill held in memory while it is loaded."""

    name: str
    version: str
    title: str
    manifest: dict[str, Any]
    body: str
    checksum: str
    path: str
    builtin: bool
    keywords: list[str] = field(default_factory=list)
    patterns: list[Any] = field(default_factory=list)  # compiled ``regex`` patterns
    intents: set[str] = field(default_factory=set)
    loaded_at: float = field(default_factory=time.time)
    #: (title, length) -> text: every message asks for the instructions of every skill
    _sections: dict[tuple[str, int], str] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def build(cls, *, manifest: dict[str, Any], body: str, checksum: str, path: str) -> LoadedSkill:
        triggers = manifest.get("triggers") or {}
        compiled = []
        for pattern in triggers.get("patterns") or []:
            try:
                compiled.append(regex.compile(pattern, regex.I))
            except regex.error:
                continue  # integrity checks already refuse invalid patterns
        skill = cls(name=manifest["name"], version=manifest["version"], title=manifest["title"], manifest=manifest,
                    body=body, checksum=checksum, path=path, builtin=bool(manifest.get("builtin")),
                    keywords=[k.lower() for k in triggers.get("keywords") or []], patterns=compiled,
                    intents=set(triggers.get("intents") or []))
        if skill.instructions:  # the planner reads the manifest only: it gets the instructions with the summary
            runtime = {**manifest, "summary": f"{manifest['summary']}\n{GUIDE_INTRO}\n{skill.instructions}"}
            if not manifest.get("procedure"):
                runtime["procedure"] = [{"id": "guide", "title": "Follow the skill's instructions", "tool": GUIDE_TOOL,
                                         "args": {"name": skill.name}, "on_fail": "skip", "confirm": False}]
            skill.manifest = runtime
        return skill

    @property
    def instructions(self) -> str:
        """The "## Instructions" section: how the AI answers with this skill ("" for a skill that only runs steps)."""
        return self.section("Instructions", LIMITS["skill_instructions_chars"])

    @property
    def handler(self) -> HandlerFn | None:
        declared = self.manifest.get("handler")
        if self.builtin and declared == f"builtin:{self.name}":
            return HANDLERS.get(self.name)
        return None

    def section(self, title: str, max_chars: int = 900) -> str:
        """The text of one ``## <title>`` section of the body (trimmed)."""
        known = self._sections.get((title, max_chars))
        if known is not None:
            return known
        pattern = regex.compile(r"^##[ \t]+" + regex.escape(title) + r"[ \t]*$(.*?)(?=^##[ \t]|\Z)", regex.M | regex.S
                                | regex.I)
        m = pattern.search(self.body)
        text = m.group(1).strip() if m else ""
        out = self._sections[title, max_chars] = text if len(text) <= max_chars else text[: max_chars - 1] + "…"
        return out

    def trigger_score(self, text: str, intents: set[str] | None = None) -> tuple[float, list[str]]:
        """How strongly the request triggers this skill: keywords (word match), regex patterns and intents."""
        lowered = text.lower()
        reasons: list[str] = []
        score = 0.0
        for kw in self.keywords:  # the plain test first: with hundreds of skills a regex per keyword is too slow
            if kw in lowered and regex.search(r"(?<![\w])" + regex.escape(kw) + r"(?![\w])", lowered):
                score += 1.0
                reasons.append(f"keyword '{kw}'")
        for pattern in self.patterns:
            try:
                if pattern.search(text[:4000], timeout=0.05):
                    score += 2.0
                    reasons.append(f"pattern /{pattern.pattern[:40]}/")
            except TimeoutError:
                continue
        if intents:
            shared = self.intents & intents
            if shared:
                score += 1.5 * len(shared)
                reasons.append("intent " + ", ".join(sorted(shared)))
        return score, reasons


LOADED: dict[str, LoadedSkill] = {}


def register_loaded(skill: LoadedSkill) -> None:
    LOADED[skill.name] = skill


def unregister_loaded(name: str) -> bool:
    return LOADED.pop(name, None) is not None


def get_loaded(name: str) -> LoadedSkill | None:
    return LOADED.get(name)


def loaded_names() -> list[str]:
    return sorted(LOADED)


def trigger_matches(text: str, intents: set[str] | None = None, *, names: set[str] | None = None,
                    limit: int = 5) -> list[tuple[LoadedSkill, float, list[str]]]:
    """Loaded skills whose triggers match ``text`` (best first). ``names`` restricts to skills the DB says are
    loaded (several processes may share one database)."""
    out = []
    for skill in LOADED.values():
        if names is not None and skill.name not in names:
            continue
        score, reasons = skill.trigger_score(text, intents)
        if score > 0:
            out.append((skill, score, reasons))
    out.sort(key=lambda x: x[1], reverse=True)
    return out[:limit]
