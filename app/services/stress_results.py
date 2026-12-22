"""Locust stress-test results: parse Locust's CSV output, store runs (``stress_runs``) and serve them to /results.

``scripts/stress/run_stress.py`` runs Locust headless with ``--csv <prefix> --csv-full-history`` and then calls
:func:`parse_locust_csv` + :func:`save_run`. The files Locust writes:

* ``<prefix>_stats.csv``          one row per endpoint + the "Aggregated" row (counts, latencies, percentiles)
* ``<prefix>_stats_history.csv``  one row per second (and per endpoint with --csv-full-history)
* ``<prefix>_failures.csv``       Method, Name, Error, Occurrences (attached to the matching endpoint)
* ``<prefix>_exceptions.csv``     client-side exceptions inside the locustfile (kept in the run notes)
"""

from __future__ import annotations

import csv
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.system import StressRun

#: Runs kept in the database (oldest removed first).
MAX_RUNS = 500
MAX_HISTORY_POINTS = 3600
MAX_ENDPOINTS = 300
PERCENTILES = {"p50": "50%", "p66": "66%", "p75": "75%", "p80": "80%", "p90": "90%", "p95": "95%", "p98": "98%",
               "p99": "99%", "p999": "99.9%", "p100": "100%"}


def results_dir() -> Path:
    return get_settings().DATA_DIR / "results"


def _num(value: Any) -> float:
    try:
        text = str(value).strip()
        if not text or text.upper() == "N/A":
            return 0.0
        return float(text)
    except (TypeError, ValueError):
        return 0.0


def _rows(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return [dict(r) for r in csv.DictReader(fh)]


def _endpoint(row: dict[str, str]) -> dict[str, Any]:
    requests = int(_num(row.get("Request Count")))
    failures = int(_num(row.get("Failure Count")))
    out: dict[str, Any] = {
        "method": (row.get("Type") or "").strip(),
        "name": (row.get("Name") or "").strip()[:200],
        "requests": requests,
        "failures": failures,
        "failure_pct": round(100.0 * failures / requests, 2) if requests else 0.0,
        "median_ms": _num(row.get("Median Response Time")),
        "avg_ms": round(_num(row.get("Average Response Time")), 1),
        "min_ms": _num(row.get("Min Response Time")),
        "max_ms": _num(row.get("Max Response Time")),
        "avg_bytes": round(_num(row.get("Average Content Size")), 1),
        "rps": round(_num(row.get("Requests/s")), 3),
        "fps": round(_num(row.get("Failures/s")), 3),
        "errors": [],
    }
    for key, column in PERCENTILES.items():
        out[key] = _num(row.get(column))
    return out


def parse_locust_csv(prefix: str | Path, *, name: str = "", users: int | None = None,
                     duration_s: int | None = None, notes: str = "") -> dict[str, Any]:
    """Read the CSV files Locust wrote for ``prefix`` and return one run dict (JSON-serialisable)."""
    prefix = str(prefix)
    stats = _rows(Path(prefix + "_stats.csv"))
    if not stats:
        raise FileNotFoundError(f"no Locust stats found at {prefix}_stats.csv (did the run start?)")
    endpoints = []
    total: dict[str, Any] | None = None
    for row in stats:
        if (row.get("Name") or "").strip() == "Aggregated":
            total = _endpoint(row)
        else:
            endpoints.append(_endpoint(row))
    if total is None:  # older Locust versions name it "Total"
        total = _endpoint({"Request Count": str(sum(e["requests"] for e in endpoints)),
                           "Failure Count": str(sum(e["failures"] for e in endpoints))})
    by_key = {(e["method"], e["name"]): e for e in endpoints}
    failures = []
    for row in _rows(Path(prefix + "_failures.csv")):
        item = {"method": (row.get("Method") or "").strip(), "name": (row.get("Name") or "").strip()[:200],
                "error": (row.get("Error") or "").strip()[:500], "occurrences": int(_num(row.get("Occurrences")))}
        failures.append(item)
        target = by_key.get((item["method"], item["name"]))
        if target is None:
            target = {"method": item["method"], "name": item["name"], "requests": 0, "failures": 0, "failure_pct": 0.0,
                      "errors": []}
            endpoints.append(target)
            by_key[(item["method"], item["name"])] = target
        target["errors"].append({"error": item["error"], "occurrences": item["occurrences"]})
    exceptions = [{"count": int(_num(r.get("Count"))), "message": (r.get("Message") or "")[:500],
                   "traceback": (r.get("Traceback") or "")[-2000:]} for r in _rows(Path(prefix + "_exceptions.csv"))]
    history = []
    for row in _rows(Path(prefix + "_stats_history.csv")):
        if (row.get("Name") or "").strip() != "Aggregated":
            continue
        history.append({"t": int(_num(row.get("Timestamp"))), "users": int(_num(row.get("User Count"))),
                        "rps": round(_num(row.get("Requests/s")), 3), "fps": round(_num(row.get("Failures/s")), 3),
                        "p50": _num(row.get("50%")), "p95": _num(row.get("95%")), "p99": _num(row.get("99%")),
                        "avg_ms": round(_num(row.get("Total Average Response Time")), 1),
                        "requests": int(_num(row.get("Total Request Count"))),
                        "failures": int(_num(row.get("Total Failure Count")))})
    history.sort(key=lambda p: p["t"])
    if len(history) > MAX_HISTORY_POINTS:
        step = len(history) / MAX_HISTORY_POINTS
        history = [history[int(i * step)] for i in range(MAX_HISTORY_POINTS)]
    measured = (history[-1]["t"] - history[0]["t"] + 1) if len(history) > 1 else 0
    peak_users = max((p["users"] for p in history), default=0)
    endpoints.sort(key=lambda e: e.get("requests", 0), reverse=True)
    exc_note = "; ".join(f"{e['count']}× {e['message'][:140]}" for e in exceptions[:5])
    all_notes = " · ".join(x for x in (notes.strip(), f"Locust exceptions: {exc_note}" if exc_note else "") if x)
    started = datetime.fromtimestamp(history[0]["t"], UTC).isoformat() if history else None
    return {
        "name": (name or f"Stress run {datetime.now(UTC):%Y-%m-%d %H:%M}")[:120],
        "users": int(users if users is not None else peak_users),
        "duration_s": int(duration_s if duration_s is not None else measured),
        "requests": int(total["requests"]),
        "failures": int(total["failures"]),
        "rps": float(total["rps"]),
        "p50_ms": float(total.get("p50") or total.get("median_ms") or 0.0),
        "p95_ms": float(total.get("p95") or 0.0),
        "p99_ms": float(total.get("p99") or 0.0),
        "max_ms": float(total.get("max_ms") or 0.0),
        "endpoints": endpoints[:MAX_ENDPOINTS],
        "history": history,
        "failures_detail": failures,
        "exceptions": exceptions,
        "notes": all_notes[:4000],
        "started_at": started,
    }


def write_json(run: dict[str, Any], directory: Path | None = None, stem: str | None = None) -> Path:
    directory = directory or results_dir()
    directory.mkdir(parents=True, exist_ok=True)
    stem = stem or datetime.now(UTC).strftime("run-%Y%m%d-%H%M%S")
    path = directory / f"{stem}.json"
    path.write_text(json.dumps(run, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def _clean_run(run: dict[str, Any]) -> dict[str, Any]:
    """Validate/normalise a run dict (from the parser or an imported JSON file)."""
    if not isinstance(run, dict):
        raise ValueError("run must be an object")
    endpoints = run.get("endpoints") or []
    history = run.get("history") or []
    if not isinstance(endpoints, list) or not isinstance(history, list):
        raise ValueError("endpoints and history must be lists")
    return {
        "name": str(run.get("name") or "Stress run")[:120],
        "users": max(0, int(_num(run.get("users")))),
        "duration_s": max(0, int(_num(run.get("duration_s")))),
        "requests": max(0, int(_num(run.get("requests")))),
        "failures": max(0, int(_num(run.get("failures")))),
        "rps": max(0.0, _num(run.get("rps"))),
        "p50_ms": _num(run.get("p50_ms")),
        "p95_ms": _num(run.get("p95_ms")),
        "p99_ms": _num(run.get("p99_ms")),
        "max_ms": _num(run.get("max_ms")),
        "endpoints": [e for e in endpoints if isinstance(e, dict)][:MAX_ENDPOINTS],
        "history": [p for p in history if isinstance(p, dict)][:MAX_HISTORY_POINTS],
        "notes": str(run.get("notes") or "")[:4000],
    }


async def save_run(db: AsyncSession, run: dict[str, Any]) -> StressRun:
    data = _clean_run(run)
    row = StressRun(**data)
    db.add(row)
    await db.flush()
    old = (await db.execute(select(StressRun.id).order_by(StressRun.id.desc()).offset(MAX_RUNS))).scalars().all()
    if old:
        await db.execute(delete(StressRun).where(StressRun.id.in_(old)))
    return row


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


def run_summary(row: StressRun) -> dict[str, Any]:
    return {"id": row.id, "name": row.name, "users": row.users, "duration_s": row.duration_s,
            "requests": row.requests, "failures": row.failures,
            "failure_pct": round(100.0 * row.failures / row.requests, 2) if row.requests else 0.0,
            "rps": round(row.rps, 2), "p50_ms": row.p50_ms, "p95_ms": row.p95_ms, "p99_ms": row.p99_ms,
            "max_ms": row.max_ms, "endpoint_count": len(row.endpoints or []), "notes": row.notes,
            "created_at": _iso(row.created_at)}


def run_detail(row: StressRun) -> dict[str, Any]:
    data = run_summary(row)
    endpoints = list(row.endpoints or [])
    data["endpoints"] = endpoints
    data["history"] = list(row.history or [])
    data["failures_detail"] = [{"method": e.get("method", ""), "name": e.get("name", ""), **err}
                               for e in endpoints for err in (e.get("errors") or [])]
    return data
