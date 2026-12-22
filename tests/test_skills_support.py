"""Shared helpers for the skills / planner / knowledge tests (no tests here)."""

from __future__ import annotations

import asyncio
import copy
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUILTIN_SRC = ROOT / "skills" / "builtin"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def ensure_db() -> None:
    from app.db.init_db import create_all

    run(create_all())


async def _clear_skills() -> None:
    from sqlalchemy import delete

    from app.db.session import get_sessionmaker
    from app.models.memory import TaskPattern
    from app.models.skills import Skill

    async with get_sessionmaker()() as db:
        await db.execute(delete(Skill))
        await db.execute(delete(TaskPattern))
        await db.commit()


@pytest.fixture
def skills_dir(tmp_path, monkeypatch) -> Path:
    """A private skills folder (builtin/ + custom/) and a clean skills table / in-memory registry."""
    from app.core.config import get_settings
    from app.skills import registry

    ensure_db()
    (tmp_path / "builtin").mkdir()
    (tmp_path / "custom").mkdir()
    monkeypatch.setattr(get_settings(), "SKILLS_DIR", tmp_path)
    registry.LOADED.clear()
    run(_clear_skills())
    yield tmp_path
    registry.LOADED.clear()
    run(_clear_skills())


def copy_builtin(root: Path, *names: str) -> list[Path]:
    out = []
    for name in names:
        dst = root / "builtin" / f"{name}.md"
        shutil.copyfile(BUILTIN_SRC / f"{name}.md", dst)
        out.append(dst)
    return out


class FakeScanner:
    def __init__(self, mode: str = "clean") -> None:
        self.mode = mode
        self.scanned: list[int] = []

    async def scan_bytes(self, data: bytes) -> Any:
        from app.services.clamav import ClamAVUnavailable, ScanResult

        self.scanned.append(len(data))
        if self.mode == "unreachable":
            raise ClamAVUnavailable("connection refused (test)")
        if self.mode == "infected":
            return ScanResult(clean=False, signature="Eicar-Test-Signature", raw="stream: Eicar-Test-Signature FOUND")
        return ScanResult(clean=True, raw="stream: OK")


@pytest.fixture
def clamav(monkeypatch) -> FakeScanner:
    from app.services import clamav as clamav_module

    scanner = FakeScanner("clean")
    monkeypatch.setattr(clamav_module, "get_clamav", lambda: scanner)
    return scanner


def register_tool(monkeypatch, name: str, fn: Any, params: dict[str, Any] | None = None, *, risk: str = "low",
                  confirm: bool = False, category: str = "test") -> None:
    from app.skills.tools import TOOLS, Tool

    schema = params or {"type": "object", "properties": {}, "additionalProperties": False}
    monkeypatch.setitem(TOOLS, name, Tool(name, f"Test tool {name}", fn, schema, risk, confirm, None, category))


BASE_MANIFEST: dict[str, Any] = {
    "schema_version": "1.0",
    "name": "topic-brief",
    "version": "1.0.0",
    "title": "Topic brief",
    "summary": "Looks up what the knowledge base knows about a topic and writes a short brief.",
    "description": "Topic brief searches the knowledge base for a topic and then writes a short, friendly brief from "
                   "the results. Use it when you want a quick overview of what the app already knows.",
    "category": "knowledge",
    "builtin": False,
    "permanent": False,
    "author": "Test author",
    "triggers": {"keywords": ["topic brief", "what do you know"], "patterns": [r"\bbrief\s+on\b"],
                 "intents": ["knowledge"]},
    "inputs": {"type": "object",
               "properties": {"topic": {"type": "string", "description": "Topic", "minLength": 2, "maxLength": 300},
                              "k": {"type": "integer", "description": "Results", "minimum": 1, "maximum": 20}},
               "required": ["topic"], "additionalProperties": False},
    "outputs": {"type": "object", "properties": {"summary": {"type": "string", "description": "Brief"}},
                "required": [], "additionalProperties": False},
    "tools": ["knowledge.search", "answer.compose"],
    "procedure": [
        {"id": "find", "title": "Search the knowledge base", "tool": "knowledge.search",
         "args": {"query": "{{input.topic}}", "k": "{{input.k|default:5}}"}, "on_fail": "abort", "confirm": False},
        {"id": "write", "title": "Write the brief", "tool": "answer.compose",
         "args": {"instruction": "Write a short brief about {{input.topic}}.", "data": "{{steps.find.items}}"},
         "on_fail": "skip", "confirm": False},
    ],
    "safety": {"risk": "low", "confirm_actions": [], "requires_password": False,
               "boundaries": ["Read-only: it never changes anything."], "network": "none"},
    "limits": {"max_runtime_s": 60, "max_steps": 2, "max_calls_per_hour": 30},
    "compatibility": {"min_app_version": "1.0.0", "requires_features": [], "platforms": ["any"]},
    "examples": [{"prompt": "Give me a brief on phishing", "expected": "A short brief about phishing",
                  "inputs": {"topic": "phishing"}}],
    "disclaimer": "Briefs summarise stored knowledge and can be incomplete.",
}

BASE_BODY = """# Topic brief

## What it is

A small read-only skill that summarises what the knowledge base knows about a topic.

## When to use

Use it when you want a quick overview of a scam, technique or topic the app has learned about.

## How to use

Give the topic. The skill searches the knowledge base and writes a short brief from the results.

## Safety & limits

- Read-only, two steps, one minute at most.
- The brief only reflects stored knowledge.

## Examples

- "Give me a brief on phishing" → a short brief about phishing techniques.
"""


def manifest(**changes: Any) -> dict[str, Any]:
    m = copy.deepcopy(BASE_MANIFEST)
    for key, value in changes.items():
        m[key] = value
    return m


def skill_md(m: dict[str, Any] | None = None, body: str = BASE_BODY) -> str:
    return "---json\n" + json.dumps(m or BASE_MANIFEST, indent=2) + "\n---\n" + body


def skill_bytes(m: dict[str, Any] | None = None, body: str = BASE_BODY) -> bytes:
    return skill_md(m, body).encode("utf-8")
