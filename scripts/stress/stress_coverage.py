"""Feature catalogue + coverage table of the Locust stress test (shared by locustfile.py and run_stress.py).

Every request the locustfile makes is named ``[<feature>] <METHOD> <path>`` (``[files] PUT /api/files/[id]/text``),
so the per-endpoint numbers group into one row per built-in feature. At the end of a run the locustfile writes a
small JSON file (``ELVIN_STRESS_COVERAGE_FILE``) with the exact per-feature numbers (Locust's own response-time
histograms merged per feature) and the reason for every step it skipped; :func:`build_coverage` turns that file plus
the parsed Locust CSV into the table run_stress.py prints and stores with the run (``run["coverage"]``; in the
database inside the ``endpoints`` JSON as one marker entry, see :func:`coverage_marker`).

Imports nothing from Locust or the app: run_stress.py and the tests use it freely.
"""

from __future__ import annotations

import re
import textwrap
from typing import Any

#: ``endpoints`` entry that carries the coverage table in the ``stress_runs`` row (app/routers/results.py reads it).
COVERAGE_MARKER = "__coverage__"

#: (key, label, what the test does there) - in the order the table shows them.
FEATURES: tuple[tuple[str, str, str], ...] = (
    ("chat", "Chat", "chat list + pagination, create, rename, export, delete; AI: send, stream the reply, regenerate"),
    ("projects", "Projects", "list, create a stress- project, rename, delete it (its empty folder goes to the bin)"),
    ("memory", "Memory", "overview, emotions, list, semantic search; add + delete a stress- event memory"),
    ("knowledge", "Knowledge", "list, domains, match; teach + delete a stress- technique in its own domain"),
    ("skills", "Skills", "list, stats, info, raw, schema, tools (read only: deleting a skill needs an approval)"),
    ("files", "Files", "upload, list, search, preview, edit to a new version, versions, diff, recycle bin, restore"),
    ("office", "Office", "create doc/sheet/slides without AI, edit, versions, export docx/xlsx/pptx, delete"),
    ("charts", "Charts", "list, create + view + delete a chart, CSV upload; AI: analyse the CSV, ask a question"),
    ("insights", "Insights", "news, scams, market lists + history, Monte Carlo; AI: scam check"),
    ("planner", "Planner & trips", "plan lists + pages; AI: a 1-day trip plan (a few per run, deleted again)"),
    ("estimator", "Cost estimator", "page + estimates list; AI: one estimate from a tiny drawing per run"),
    ("products", "Products", "list, page (tracking a product fetches shop pages: not done)"),
    ("browser", "Built-in browser", "open https://example.com, scan, read, close (one tab at a time)"),
    ("mail", "Mail", "status, folders, threads, blocks; draft create/edit/delete (never sends)"),
    ("social", "Social guard", "last scan results only (never scans an account, never sends)"),
    ("devices", "Devices", "overview, list, sessions, commands, pairings, blocked, local agent status"),
    ("media", "Media library", "library, features, mood; --with-media: one FLUX image + one ACE-Step track"),
    ("voice", "Voice", "status, Kokoro voices, speak one short sentence (one at a time)"),
    ("characters", "Characters", "list, page, create + view + edit + delete a stress- character"),
    ("live", "Live talk", "live talk + immersive pages"),
    ("vault", "Vault", "meta, items, create + delete one random ciphertext item (needs an existing vault)"),
    ("terminal", "Terminal", "help, status, queue, jobs commands + queue / jobs / log polling"),
    ("code", "Code", "status, projects, editor page, run history; one tiny sandbox run per test"),
    ("system", "System", "overview, latency, GPU, services, models, skills, integrity"),
    ("notifications", "Notifications", "list, unread; marks only the test's own sign-in notice read"),
    ("approvals", "Approvals", "pending + all lists (never decides one)"),
    ("results", "Results", "runs list, run detail, coverage table, page"),
    ("settings", "Settings", "settings, prefs, well-being, API keys, page (read only)"),
    ("productivity", "Notes, to-dos, reminders, contacts", "lists + pages; add + delete a note, to-do and "
                                                             "contact; parse a reminder"),
    ("openai", "OpenAI-compatible API", "/v1/models; AI: chat completion, plain and streamed"),
    ("public", "Public pages", "login, legal notice, /stress summary, health, 401 for anonymous API calls"),
    ("help", "Docs & help search", "/help page + /api/help/search"),
)
FEATURE_KEYS: frozenset[str] = frozenset(k for k, _, _ in FEATURES)
LABELS: dict[str, str] = {k: label for k, label, _ in FEATURES}

#: Steps that call the language model (tag ``ai``): skipped with --no-ai.
AI_ITEMS: dict[str, str] = {
    "chat": "send + stream + regenerate",
    "charts": "analyse the CSV + ask AI",
    "insights": "scam check",
    "planner": "trip plan",
    "estimator": "estimate from a drawing",
    "openai": "chat completions (plain + streamed)",
}
#: GPU-heavy generation (tag ``media``): only with --with-media.
MEDIA_ITEMS: dict[str, str] = {"media": "FLUX image + ACE-Step music"}

_NAME_RE = re.compile(r"^\[([a-z0-9_]+)\]\s")
MAX_REASON = 600


def feature_of(name: str) -> str:
    """``"[files] GET /api/files"`` -> ``"files"``; names without a feature prefix -> ``"other"``."""
    match = _NAME_RE.match(name or "")
    return match.group(1) if match else "other"


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _from_endpoints(endpoints: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per-feature totals from the parsed Locust CSV. Percentiles of a group cannot be rebuilt from per-endpoint
    percentiles, so p50/p95 here are the slowest endpoint's (``exact`` False) - used when the locustfile's own
    numbers are missing."""
    out: dict[str, dict[str, Any]] = {}
    for e in endpoints or []:
        if not isinstance(e, dict) or e.get("name") == COVERAGE_MARKER:
            continue
        key = feature_of(str(e.get("name") or ""))
        row = out.setdefault(key, {"requests": 0, "failures": 0, "p50": 0.0, "p95": 0.0, "max": 0.0,
                                   "endpoints": 0, "exact": False})
        row["requests"] += int(_num(e.get("requests")))
        row["failures"] += int(_num(e.get("failures")))
        row["endpoints"] += 1
        row["p50"] = max(row["p50"], _num(e.get("median_ms") or e.get("p50")))
        row["p95"] = max(row["p95"], _num(e.get("p95")))
        row["max"] = max(row["max"], _num(e.get("max_ms")))
    return out


def _clip(text: str, size: int = MAX_REASON) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= size else text[: size - 3] + "..."


def build_coverage(endpoints: list[dict[str, Any]], sidecar: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """One row per feature (catalogue order, unknown groups at the end):

    ``{"feature", "label", "what", "status": "covered" | "skipped", "requests", "failures", "failure_pct",
    "backpressure", "p50_ms", "p95_ms", "max_ms", "endpoints", "exact", "reason"}``

    ``sidecar`` is the locustfile's coverage file (exact numbers + skip reasons); without it the numbers come from
    the endpoints alone."""
    side = sidecar if isinstance(sidecar, dict) else {}
    exact: dict[str, Any] = side.get("features") if isinstance(side.get("features"), dict) else {}
    skips: dict[str, Any] = side.get("skips") if isinstance(side.get("skips"), dict) else {}
    notes: dict[str, Any] = side.get("notes") if isinstance(side.get("notes"), dict) else {}
    approx = _from_endpoints(endpoints)
    keys = [k for k, _, _ in FEATURES]
    keys += sorted(k for k in {*approx, *exact} if k not in FEATURE_KEYS and k != "other")
    if "other" in approx or "other" in exact:
        keys.append("other")
    rows = []
    for key in keys:
        src = exact.get(key) if isinstance(exact.get(key), dict) else None
        stats = {**(approx.get(key) or {}), **(src or {})} if src else (approx.get(key) or {})
        requests = int(_num(stats.get("requests")))
        failures = int(_num(stats.get("failures")))
        skipped = skips.get(key) if isinstance(skips.get(key), dict) else {}
        parts = [f"{item}: {why}" for item, why in skipped.items()]
        parts += [str(n) for n in (notes.get(key) or []) if n]
        if requests:
            status = "covered"
            reason = "; ".join(parts)
        else:
            status = "skipped"
            reason = "; ".join(parts) or ("no requests recorded - see the Locust log" if side else
                                          "no requests recorded (no coverage file from Locust)")
        rows.append({
            "feature": key, "label": LABELS.get(key, "Other requests" if key == "other" else key),
            "what": next((w for k, _, w in FEATURES if k == key), ""), "status": status,
            "requests": requests, "failures": failures,
            "failure_pct": round(100.0 * failures / requests, 2) if requests else 0.0,
            "backpressure": int(_num(stats.get("backpressure"))),
            "p50_ms": round(_num(stats.get("p50")), 1), "p95_ms": round(_num(stats.get("p95")), 1),
            "max_ms": round(_num(stats.get("max")), 1), "endpoints": int(_num(stats.get("endpoints"))),
            "exact": bool(src and src.get("exact", True)), "reason": _clip(reason),
        })
    return rows


def coverage_summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    known = [r for r in rows if r.get("feature") in FEATURE_KEYS]
    return {"features": len(known), "covered": sum(1 for r in known if r.get("status") == "covered"),
            "skipped": sum(1 for r in known if r.get("status") != "covered"),
            "failing": sum(1 for r in known if int(_num(r.get("failures"))) > 0)}


def coverage_lines(rows: list[dict[str, Any]], width: int = 118) -> list[str]:
    """The table run_stress.py prints (fixed-width, ASCII; long reasons wrap onto indented lines)."""
    s = coverage_summary(rows)
    head = (f"Feature coverage: {s['covered']} of {s['features']} features covered, {s['skipped']} skipped, "
            f"{s['failing']} with failures")
    lines = [head, f"  {'Feature':<26} {'Requests':>8} {'Failures':>8} {'p95 ms':>8}  {'Status':<8} Reason / notes"]
    for r in rows:
        p95 = f"{r['p95_ms']:.0f}" + ("" if r.get("exact") or not r["requests"] else "*")
        prefix = (f"  {_clip(r['label'], 26):<26} {r['requests']:>8} {r['failures']:>8} {p95:>8}  "
                  f"{r['status']:<8} ")
        reason = (r.get("reason") or "-").encode("ascii", "replace").decode("ascii")
        wrapped = textwrap.wrap(reason, max(30, width - len(prefix))) or ["-"]
        lines.append(prefix + wrapped[0])
        lines += [" " * len(prefix) + more for more in wrapped[1:]]
    if any(not r.get("exact") and r["requests"] for r in rows):
        lines.append("  * p95 of the slowest endpoint (the per-feature histogram was not available)")
    return lines


def coverage_marker(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The ``endpoints`` entry that stores the table in the ``stress_runs`` row (the table has no column of its own;
    /results strips this entry from the endpoint list and serves it as ``/api/results/{id}/coverage``)."""
    return {"method": "", "name": COVERAGE_MARKER, "kind": "coverage", "requests": 0, "failures": 0,
            "failure_pct": 0.0, "errors": [], "coverage": rows, "summary": coverage_summary(rows)}
