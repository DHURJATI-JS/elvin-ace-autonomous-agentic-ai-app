"""Public pages (no login): the stress-test summary at /stress, plus what the sign-in page (``auth.login_page``)
shows visitors - the feature overview and the "verified" strip with live numbers from the latest stress runs.

Nothing here needs a login, so nothing here may show private data. A stored run (``StressRun``) is reduced to an
explicit allow-list of aggregate numbers (:data:`PUBLIC_RUN_FIELDS`): its name (with paths, URLs and IP addresses
removed), date, users, duration, requests, failures, throughput and p50/p95/p99. Never the per-endpoint table,
failure messages, notes (they name the host) or the per-second history - a public map of the API was a security
finding. Those details stay on the signed-in /results page (app/routers/results.py); the heavy JSON columns are
not even loaded here.

Access: anonymous visitors pass the access gate anyway; "/stress" is in ``OPEN_PREFIXES`` (app/core/access.py) so
that signed-in users who have not accepted the legal notice yet can open it too, like /legal.
"""

from __future__ import annotations

import contextlib
import logging
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import INTEGRITY
from app.core.config import get_settings
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import OptionalUser
from app.models.system import StressRun
from app.services.stress_results import run_summary

router = APIRouter(tags=["public"])
ROUTER_ORDER = 6  # right after auth (5): both serve the pages visitors see before signing in

logger = logging.getLogger(__name__)

#: Runs listed on /stress (newest first), runs drawn in its chart, runs summed up in the sign-in page's strip.
STRESS_PAGE_RUNS = 12
CHART_RUNS = 8
VERIFIED_RUNS = 6
#: The only fields of a run a public page may show; everything else of ``run_summary()`` stays private.
PUBLIC_RUN_FIELDS = ("name", "users", "duration_s", "requests", "failures", "failure_pct", "rps",
                     "p50_ms", "p95_ms", "p99_ms", "created_at")
#: The scalar columns ``run_summary()`` reads (the JSON columns endpoints / history are never loaded here).
_SUMMARY_COLUMNS = (StressRun.id, StressRun.name, StressRun.users, StressRun.duration_s, StressRun.requests,
                    StressRun.failures, StressRun.rps, StressRun.p50_ms, StressRun.p95_ms, StressRun.p99_ms,
                    StressRun.max_ms, StressRun.created_at)
_NAME_MAX = 90
_URL_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)  # also catches http://[::1]:8777
_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?\b")
# "/api/chats", "(/v1/models)", "/auth/login?next=x" - but not "50/50" or "users/s" (a word character before "/").
_PATH_RE = re.compile(r"(?<![\w.:/])/[\w\-.~%{}\[\]]+(?:/[\w\-.~%{}\[\]]*)*(?:\?[^\s)\]}>,;]*)?")

#: The feature areas of the sign-in page (README "What it does" + security): icon, one line, a few highlights.
FEATURES: tuple[dict[str, Any], ...] = (
    {"key": "chat", "title": "Agentic chat", "icon": "chat",
     "text": "Plans multi-step work with skills and ~110 tools, shows each step live and asks before risky ones.",
     "tags": ("~110 tools", "Effort low → max", "Approval cards")},
    {"key": "live", "title": "Live talk", "icon": "mic",
     "text": "Hands-free voice with barge-in and sentence-by-sentence speech, plus an immersive 3D / WebXR view.",
     "tags": ("Voice detection", "Whisper + Kokoro", "WebXR")},
    {"key": "models", "title": "Models & GPU", "icon": "cpu",
     "text": "Gemma, Qwen3-Coder, FLUX.2, ACE-Step and the voice models run locally, sharing your GPU on demand.",
     "tags": ("Gemma 3 12B", "FLUX.2 9B", "GPU hand-over")},
    {"key": "memory", "title": "Memory", "icon": "brain",
     "text": "Remembers chats, files, notes and news with hybrid semantic search and a profile you control.",
     "tags": ("pgvector", "BM25 + RRF", "Reranker")},
    {"key": "skills", "title": "Skills", "icon": "puzzle",
     "text": "Markdown skills with strict schemas; new ones only after a virus scan, integrity checks, tests and "
             "your OK.",
     "tags": ("22 built-ins", "SHA-256 pinned", "Dry-run tests")},
    {"key": "knowledge", "title": "Knowledge", "icon": "book",
     "text": "Learns scam, manipulation and site-flow techniques from trusted feeds and from you, with provenance.",
     "tags": ("Trusted feeds", "Provenance", "Shared by skills")},
    {"key": "browser", "title": "Browser + extension", "icon": "globe",
     "text": "A real Chromium in the app with OCR + vision clicks, reader mode and price tracking, plus an MV3 "
             "extension.",
     "tags": ("SSRF-safe proxy", "OCR + vision", "MV3 extension")},
    {"key": "devices", "title": "Devices", "icon": "devices",
     "text": "Up to 10 paired agents launch apps, click, type, take screenshots and run power actions - with "
             "approval.",
     "tags": ("Windows", "macOS", "Linux")},
    {"key": "files", "title": "Files", "icon": "folder",
     "text": "A versioned workspace with diffs, semantic search, ClamAV on every file and a protected recycle bin.",
     "tags": ("Versions + diffs", "Virus-scanned", "Recycle bin")},
    {"key": "office", "title": "Office", "icon": "doc",
     "text": "Docs, sheets with formulas and charts, and slide decks with FLUX pictures - DOCX, XLSX and PPTX in "
             "and out.",
     "tags": ("Formula engine", "Slideshow", "DOCX · XLSX · PPTX")},
    {"key": "life", "title": "Life", "icon": "heart",
     "text": "Notes, to-dos, reminders, contacts, mail triage and media, with a wellbeing-aware message guard.",
     "tags": ("Notes", "To-dos", "Reminders", "Contacts", "Mail", "Media")},
    {"key": "insights", "title": "Insights", "icon": "trend",
     "text": "Daily news, scam and market updates, Monte Carlo simulations, chart Q&A, trip plans and receipts.",
     "tags": ("Monte Carlo", "Chart Q&A", "Trip planner")},
    {"key": "code", "title": "Code", "icon": "code",
     "text": "A coding agent: plan, diff approval, network-less sandbox, vulnerability scans, load tests and "
             "GitHub.",
     "tags": ("Qwen3-Coder", "Sandbox", "Vuln scan")},
    {"key": "system", "title": "System", "icon": "terminal",
     "text": "Live status, an in-app terminal and shell, a command palette, notifications on every device, an "
             "OpenAI-compatible API.",
     "tags": ("Terminal", "Ctrl + K", "Password vault")},
    {"key": "security", "title": "Security", "icon": "shield",
     "text": "Strict CSP, CSRF and SSRF guards, AES-256-GCM at rest, ClamAV scanning and approvals for risky "
             "actions.",
     "tags": ("AES-256-GCM", "CSP + CSRF", "Approvals")},
)


# ------------------------------------------------------------------ formatting
def public_name(name: str | None) -> str:
    """A run name fit for a public page: URLs, IP addresses and absolute paths become "…", at most 90 characters."""
    text = _URL_RE.sub("…", name or "")
    text = _IP_RE.sub("…", text)
    text = _PATH_RE.sub("…", text)
    text = " ".join(text.split())
    if len(text) > _NAME_MAX:
        text = text[:_NAME_MAX - 1].rstrip() + "…"
    return text or "Stress run"


def fmt_int(value: float | int) -> str:
    return f"{int(value):,}"


def fmt_ms(value: float | int | None) -> str:
    value = float(value or 0)
    return f"{round(value)} ms" if value < 1000 else f"{value / 1000:.1f} s"


def fmt_duration(seconds: float | int | None) -> str:
    minutes, rest = divmod(max(0, int(seconds or 0)), 60)
    if minutes and rest:
        return f"{minutes} min {rest} s"
    return f"{minutes} min" if minutes else f"{rest} s"


def fmt_pct(value: float | int | None) -> str:
    value = float(value or 0)
    return "0%" if value == 0 else f"{value:.3g}%"


def _when(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


# ------------------------------------------------------------------ data
def public_run(columns: dict[str, Any]) -> dict[str, Any]:
    """One stored run as the allow-listed public dict, plus display strings.

    ``columns`` are the scalar columns of :data:`_SUMMARY_COLUMNS` by name. ``run_summary()`` - the /results service -
    does the maths (failure %, rounding, ISO date); it only reads attributes, so the per-endpoint table, the history
    and the notes are handed over empty, and :data:`PUBLIC_RUN_FIELDS` filters its output again anyway.
    """
    summary = run_summary(SimpleNamespace(**{**columns, "endpoints": (), "notes": ""}))
    run = {key: summary[key] for key in PUBLIC_RUN_FIELDS}
    run["name"] = public_name(run["name"])
    moment = _when(run["created_at"])
    run["date"] = f"{moment.astimezone(UTC):%d %b %Y, %H:%M} UTC" if moment else ""  # js shows the local time
    run["display"] = {
        "users": fmt_int(run["users"]), "duration": fmt_duration(run["duration_s"]),
        "requests": fmt_int(run["requests"]), "failures": fmt_int(run["failures"]),
        "failure_pct": fmt_pct(run["failure_pct"]), "rps": f"{run['rps']:g}",
        "p50": fmt_ms(run["p50_ms"]), "p95": fmt_ms(run["p95_ms"]), "p99": fmt_ms(run["p99_ms"]),
    }
    return run


async def public_runs(db: AsyncSession, limit: int) -> list[dict[str, Any]] | None:
    """The newest ``limit`` stored runs as public dicts (newest first); ``None`` when the database cannot be read
    (the page then renders without numbers instead of failing - the sign-in page must always work)."""
    try:
        result = await db.execute(select(*_SUMMARY_COLUMNS)
                                  .order_by(StressRun.created_at.desc(), StressRun.id.desc()).limit(limit))
        keys, rows = list(result.keys()), result.all()
    except (SQLAlchemyError, OSError) as exc:
        logger.warning("stress-run summary unavailable (%s)", type(exc).__name__)
        with contextlib.suppress(SQLAlchemyError, OSError):
            await db.rollback()
        return None
    return [public_run(dict(zip(keys, row, strict=True))) for row in rows]


def run_totals(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Sums over ``runs`` (all public numbers): how many runs, requests, failures, failure %, peak users."""
    requests = sum(r["requests"] for r in runs)
    failures = sum(r["failures"] for r in runs)
    pct = round(100.0 * failures / requests, 3) if requests else 0.0
    peak = max((r["users"] for r in runs), default=0)
    return {"runs": len(runs), "requests": requests, "failures": failures, "failure_pct": pct, "peak_users": peak,
            "display": {"requests": fmt_int(requests), "failures": fmt_int(failures), "failure_pct": fmt_pct(pct),
                        "peak_users": fmt_int(peak)}}


async def verified_summary(db: AsyncSession) -> dict[str, Any] | None:
    """The sign-in page's "verified" strip: the latest run plus totals over the last few; ``None`` without runs."""
    runs = await public_runs(db, VERIFIED_RUNS)
    if not runs:
        return None
    return {"latest": runs[0], "totals": run_totals(runs)}


def chart_points(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the /stress latency chart draws (newest first): name, ISO time (shown in the viewer's time zone),
    p50 / p95 / p99 in ms."""
    return [{"name": r["name"], "at": r["created_at"], "p50": r["p50_ms"], "p95": r["p95_ms"], "p99": r["p99_ms"]}
            for r in runs]


def shell_allowed(user: Any) -> bool:
    """Whether a public page may render inside the app shell: only for users through every access gate. The
    shell's scripts also write (presence, "seen" markers...), which the gates refuse with 428 / 423 before the legal
    notice is accepted or while the file-integrity check blocks the app."""
    return (user is not None and user.legal_accepted == get_settings().LEGAL_VERSION
            and not INTEGRITY["blocked"])


# ------------------------------------------------------------------ page
@router.get("/stress", response_class=HTMLResponse, name="stress_public")
async def stress_public(db: DbSession, user: OptionalUser) -> Response:
    """The public stress-test summary: the latest runs (aggregate numbers only) with a latency chart. Signed-in
    users see it in the app shell; anyone still in front of a gate gets the public layout with a way back in."""
    runs = await public_runs(db, STRESS_PAGE_RUNS)
    listed = runs or []
    context: dict[str, Any] = {
        "title": "Stress tests", "runs": listed, "unavailable": runs is None, "totals": run_totals(listed),
        "chart": chart_points(listed[:CHART_RUNS]),
    }
    if user is not None and not shell_allowed(user):
        context.update(current_user=None, pending_gate=True)  # base.html: the public layout, no shell scripts
    return render("public/stress.html", context)
