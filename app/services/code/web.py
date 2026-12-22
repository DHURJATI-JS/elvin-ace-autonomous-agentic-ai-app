"""Shared bits of the coding-agent pages: project tabs, the disclaimer, project lookup for routes, rate limits."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.guards import incr_window
from app.core.templating import render
from app.models.chat import Project
from app.services.code.projects import project_info

DISCLAIMER = ("No warranty, no liability: AI-written code, security findings, vulnerability reports, licence "
              "summaries and load-test numbers can be wrong or incomplete. Review every change before you approve "
              "it, keep your own backups, and only scan, clone or load-test systems you own or are authorised "
              "to test.")

TABS: list[dict[str, str]] = [
    {"key": "tasks", "label": "Elvin", "icon": "sparkles", "path": ""},
    {"key": "editor", "label": "Editor", "icon": "edit", "path": "/editor"},
    {"key": "history", "label": "History", "icon": "clock", "path": "/history"},
    {"key": "bughunt", "label": "Bug Hunt", "icon": "scan", "path": "/bughunt"},
    {"key": "vulns", "label": "Vuln Scan", "icon": "shield", "path": "/vulns"},
    {"key": "loadtest", "label": "Load Test", "icon": "gauge", "path": "/loadtest"},
    {"key": "git", "label": "Git & GitHub", "icon": "upload", "path": "/git"},
]


def tabs_for(project_id: int) -> list[dict[str, str]]:
    return [{**t, "href": f"/code/p/{project_id}{t['path']}"} for t in TABS]


async def project_or_404(db: AsyncSession, project_id: int) -> Project:
    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    return project


def project_page(template: str, project: Project, tab: str, title: str,
                 extra: dict[str, Any] | None = None) -> Response:
    """Render a project tool page (templates extend ``code/_base.html``)."""
    return render(template, {"title": title, "project": project_info(project), "tabs": tabs_for(project.id),
                             "active_tab": tab, "disclaimer": DISCLAIMER, **(extra or {})})


async def rate_limit(user_id: int | None, bucket: str, per_minute: int) -> None:
    """Per-user, per-minute cap for an expensive action (429 when exceeded)."""
    n = await incr_window(f"elvin-ace:code:{bucket}:{user_id or 'anon'}", 60)
    if n > per_minute:
        raise HTTPException(429, f"Too many requests: at most {per_minute} per minute for this action.")
