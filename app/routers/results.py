"""Stress-test results (Prompts 3 + 13): the /results page and ``GET /api/results``.

Runs are produced by ``scripts/stress/run_stress.py`` (Locust headless against the running app), stored in
``stress_runs`` and as JSON under ``data/results/``. The page lists every run (AJAX pagination, live when a new run
is stored) and shows its users, duration, requests, failures, RPS, p50/p95/p99/max, the feature coverage table
(every built-in feature: requests, failures, p95, covered / skipped with the reason - ``GET
/api/results/{id}/coverage``, paginated), the per-endpoint table, the requests/s + latency over time chart and the
failure details.

The coverage table has no column of its own: run_stress.py stores it as one marker entry in the run's ``endpoints``
JSON (``{"name": "__coverage__", "coverage": [...]}``, scripts/stress/stress_coverage.py). This module strips that
entry from every endpoint list it serves. Runs stored before the table existed get one derived from their endpoint
names (``[feature] METHOD path``) when they have such names.

The optional UI check (``run_stress.py --ui``, scripts/stress/ui_check.py) is stored the same way, as a second marker
entry (``{"name": "__ui__", "ui": {"summary", "rows"}}``): pass / fail, problems and load time of every page at phone,
tablet and desktop width - ``GET /api/results/{id}/ui``, one paginated row per page.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import func, select

from app.core.guards import page, page_args
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.system import StressRun
from app.services.realtime import sync
from app.services.stress_results import run_detail, run_summary

router = APIRouter(tags=["results"])
NAV = [{"label": "Results", "href": "/results", "icon": "results", "order": 20, "group": "System"}]

#: The ``endpoints`` entry that carries the coverage table (scripts/stress/stress_coverage.py COVERAGE_MARKER).
COVERAGE_MARKER = "__coverage__"
COVERAGE_STATUSES = ("covered", "skipped")
#: The ``endpoints`` entry that carries the UI check (scripts/stress/run_stress.py UI_MARKER), and its widths.
UI_MARKER = "__ui__"
UI_WIDTHS = ("phone", "tablet", "desktop")
_FEATURE_NAME = re.compile(r"^\[([a-z0-9_]+)\]\s")
_ROW_KEYS = ("feature", "label", "what", "status", "requests", "failures", "failure_pct", "backpressure", "p50_ms",
             "p95_ms", "max_ms", "endpoints", "exact", "reason")


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def split_endpoints(endpoints: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
    """``(real endpoint rows, stored coverage rows or None)`` of a run's ``endpoints`` JSON."""
    real: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] | None = None
    for entry in endpoints or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("name") == COVERAGE_MARKER:
            if coverage is None and isinstance(entry.get("coverage"), list):
                coverage = [_clean_row(r) for r in entry["coverage"] if isinstance(r, dict)]
            continue
        if entry.get("name") == UI_MARKER:
            continue
        real.append(entry)
    return real, coverage


def _clean_row(row: dict[str, Any]) -> dict[str, Any]:
    out = {k: row.get(k) for k in _ROW_KEYS}
    out["feature"] = str(out["feature"] or "other")[:40]
    out["label"] = str(out["label"] or out["feature"])[:80]
    out["what"] = str(out["what"] or "")[:300]
    out["status"] = out["status"] if out["status"] in COVERAGE_STATUSES else "skipped"
    for key in ("requests", "failures", "backpressure", "endpoints"):
        out[key] = int(_num(out[key]))
    for key in ("failure_pct", "p50_ms", "p95_ms", "max_ms"):
        out[key] = round(_num(out[key]), 2)
    out["exact"] = bool(out["exact"])
    out["reason"] = str(out["reason"] or "")[:600]
    return out


def derived_coverage(endpoints: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Coverage of a run stored without the table: endpoint rows grouped by their ``[feature]`` name prefix (p95 is
    the slowest endpoint's, so ``exact`` is false). Empty when the run's names carry no feature prefix."""
    groups: dict[str, dict[str, Any]] = {}
    for e in endpoints:
        match = _FEATURE_NAME.match(str(e.get("name") or ""))
        if not match:
            continue
        g = groups.setdefault(match.group(1), {"requests": 0, "failures": 0, "p50_ms": 0.0, "p95_ms": 0.0,
                                               "max_ms": 0.0, "endpoints": 0})
        g["requests"] += int(_num(e.get("requests")))
        g["failures"] += int(_num(e.get("failures")))
        g["p50_ms"] = max(g["p50_ms"], _num(e.get("median_ms")))
        g["p95_ms"] = max(g["p95_ms"], _num(e.get("p95")))
        g["max_ms"] = max(g["max_ms"], _num(e.get("max_ms")))
        g["endpoints"] += 1
    rows = []
    for key in sorted(groups):
        g = groups[key]
        rows.append(_clean_row({**g, "feature": key, "label": key, "exact": False,
                                "status": "covered" if g["requests"] else "skipped",
                                "failure_pct": 100.0 * g["failures"] / g["requests"] if g["requests"] else 0.0,
                                "reason": "derived from the endpoint names (this run has no stored coverage table)"}))
    return rows


def coverage_of(row: StressRun) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """``(endpoints without the marker, coverage rows, stored)`` of a run."""
    endpoints, stored = split_endpoints(row.endpoints)
    if stored is not None:
        return endpoints, stored, True
    return endpoints, derived_coverage(endpoints), False


def coverage_summary(rows: list[dict[str, Any]], stored: bool) -> dict[str, Any]:
    """Counts over the feature rows (the "other" row - requests without a feature name - is not a feature)."""
    features = [r for r in rows if r["feature"] != "other"]
    return {"features": len(features), "covered": sum(1 for r in features if r["status"] == "covered"),
            "skipped": sum(1 for r in features if r["status"] != "covered"),
            "failing": sum(1 for r in features if r["failures"] > 0), "stored": stored}


def _clean_view(view: dict[str, Any]) -> dict[str, Any]:
    """One page at one width. The run may come from an imported JSON file: every value is checked."""
    issues = [{"kind": str(i.get("kind") or "")[:20], "severity": "error" if i.get("severity") == "error" else "warn",
               "where": str(i.get("where") or "")[:160], "detail": str(i.get("detail") or "")[:240]}
              for i in (view.get("issues") if isinstance(view.get("issues"), list) else [])[:20] if isinstance(i, dict)]
    errors = max(int(_num(view.get("errors"))), sum(1 for i in issues if i["severity"] == "error"))
    return {"ok": errors == 0, "errors": errors, "warnings": int(_num(view.get("warnings"))),
            "load_ms": int(_num(view.get("load_ms"))) or None, "issues": issues}


def ui_check_of(row: StressRun) -> list[dict[str, Any]]:
    """The run's UI check, one row per page: ``{"page", "label", "path", "ok", "errors", "warnings", "views":
    {"phone" | "tablet" | "desktop": {"ok", "errors", "warnings", "load_ms", "issues"}}}``; pages with problems
    first. Empty when the run had none."""
    entry = next((e for e in row.endpoints or [] if isinstance(e, dict) and e.get("name") == UI_MARKER), None)
    ui = entry.get("ui") if entry else None
    pages: dict[str, dict[str, Any]] = {}
    for view in (ui.get("rows") if isinstance(ui, dict) and isinstance(ui.get("rows"), list) else []):
        if not isinstance(view, dict) or view.get("width") not in UI_WIDTHS:
            continue
        key = str(view.get("page") or "")[:40]
        path = str(view.get("path") or "")[:200]
        page_row = pages.setdefault(key, {"page": key, "label": str(view.get("label") or key)[:80],
                                          "path": path if path.startswith("/") and path[1:2] not in ("/", "\\") else "",
                                          "views": {}})
        page_row["views"][view["width"]] = _clean_view(view)
    for page_row in pages.values():
        views = page_row["views"].values()
        page_row["errors"] = sum(v["errors"] for v in views)
        page_row["warnings"] = sum(v["warnings"] for v in views)
        page_row["ok"] = page_row["errors"] == 0
    return sorted(pages.values(), key=lambda p: (p["ok"], -p["errors"]))


def ui_summary(pages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Totals of the UI check for the runs list and the run's header (None = the run had no UI check)."""
    views = [(width, v) for p in pages for width, v in p["views"].items()]
    if not views:
        return None
    loads = sorted(v["load_ms"] for _w, v in views if v["load_ms"])
    return {"pages": len(pages), "pages_ok": sum(1 for p in pages if p["ok"]), "checked": len(views),
            "passed": sum(1 for _w, v in views if v["ok"]), "errors": sum(v["errors"] for _w, v in views),
            "warnings": sum(v["warnings"] for _w, v in views),
            "widths": {w: {"checked": sum(1 for x, _v in views if x == w),
                           "passed": sum(1 for x, v in views if x == w and v["ok"])} for w in UI_WIDTHS},
            "median_load_ms": loads[len(loads) // 2] if loads else None, "max_load_ms": loads[-1] if loads else None}


def _summary(row: StressRun) -> dict[str, Any]:
    data = run_summary(row)
    endpoints, rows, stored = coverage_of(row)
    data["endpoint_count"] = len(endpoints)
    data["coverage"] = coverage_summary(rows, stored) if rows else None
    data["ui"] = ui_summary(ui_check_of(row))
    return data


@router.get("/results", response_class=HTMLResponse, name="results_page")
async def results_page(user: CurrentUser) -> Response:
    return render("results/index.html", {"title": "Stress-test results"})


@router.get("/api/results")
async def api_results(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 20) -> dict[str, Any]:
    off, lim = page_args(offset, limit, default=20)
    rows = (await db.execute(select(StressRun).order_by(StressRun.created_at.desc(), StressRun.id.desc())
                             .offset(off).limit(lim + 1))).scalars().all()
    total = int((await db.execute(select(func.count()).select_from(StressRun))).scalar_one())
    return page([_summary(r) for r in rows[:lim]], off, lim, len(rows) > lim, total=total)


@router.get("/api/results/{run_id}")
async def api_result(run_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = await db.get(StressRun, run_id)
    if row is None:
        raise HTTPException(404, "run not found")
    data = run_detail(row)
    endpoints, rows, stored = coverage_of(row)
    data["endpoints"] = endpoints
    data["endpoint_count"] = len(endpoints)
    data["failures_detail"] = [{"method": e.get("method", ""), "name": e.get("name", ""), **err}
                               for e in endpoints for err in (e.get("errors") or []) if isinstance(err, dict)]
    data["coverage"] = coverage_summary(rows, stored) if rows else None
    data["ui"] = ui_summary(ui_check_of(row))
    return data


@router.get("/api/results/{run_id}/ui")
async def api_result_ui(run_id: int, user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 20,
                        status: str = "") -> dict[str, Any]:
    """The run's UI check, one paginated row per page (``status`` = failed | passed filters it), problems first."""
    row = await db.get(StressRun, run_id)
    if row is None:
        raise HTTPException(404, "run not found")
    if status and status not in ("failed", "passed"):
        raise HTTPException(400, "status must be failed or passed")
    off, lim = page_args(offset, limit, default=20)
    pages = ui_check_of(row)
    summary = ui_summary(pages)
    if status:
        pages = [p for p in pages if p["ok"] == (status == "passed")]
    body = page(pages[off:off + lim], off, lim, len(pages) > off + lim, total=len(pages))
    body["summary"] = summary
    return body


@router.get("/api/results/{run_id}/coverage")
async def api_result_coverage(run_id: int, user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 20,
                              status: str = "") -> dict[str, Any]:
    """The run's feature coverage table, paginated (``status`` = covered | skipped filters it). Rows:
    ``{feature, label, what, status, requests, failures, failure_pct, backpressure, p50_ms, p95_ms, max_ms,
    endpoints, exact, reason}``."""
    row = await db.get(StressRun, run_id)
    if row is None:
        raise HTTPException(404, "run not found")
    if status and status not in COVERAGE_STATUSES:
        raise HTTPException(400, "status must be covered or skipped")
    off, lim = page_args(offset, limit, default=20)
    _endpoints, rows, stored = coverage_of(row)
    summary = coverage_summary(rows, stored)
    if status:
        rows = [r for r in rows if r["status"] == status]
    body = page(rows[off:off + lim], off, lim, len(rows) > off + lim, total=len(rows))
    body["summary"] = summary
    return body


@router.delete("/api/results/{run_id}")
async def api_delete_result(run_id: int, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Removes the run from the database (after the UI confirmation); its JSON file in data/results stays."""
    row = await db.get(StressRun, run_id)
    if row is None:
        raise HTTPException(404, "run not found")
    await db.delete(row)
    await db.commit()
    await sync(user.id, "stress_run", "delete", run_id)
    return {"ok": True}
