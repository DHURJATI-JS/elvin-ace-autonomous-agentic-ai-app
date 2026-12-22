"""``system.*`` tools of the system assistant (docs/TOOLS.md "system" row): real numbers about the PC Elvin runs on.

* ``system.diagnose``      why is it busy: load, top programs by CPU / memory / disk, Elvin's jobs, the likely cause
* ``system.gpu``           who is using the GPU: memory and engine time per program
* ``system.devices``       browsers signed in and online, device agents, this PC
* ``system.connections``   internet, DNS, gateway, Docker Model Runner, Postgres, Redis, ClamAV, helpers, agents
* ``system.troubleshoot``  the same checks, repairs Elvin's own parts and asks for approval for anything else

The first four only read (app/services/system_diag.py); the last one changes only the app's own connections and helpers
(app/services/self_heal.py). Results start with ``summary``, the sentence an answer is built on.
"""

from __future__ import annotations

from typing import Any

from app.services import system_diag as diag
from app.skills.tools import FLOWS, PRIVATE, READ, WRITE, Flow, ToolContext, tool

for _name in ("system.diagnose", "system.gpu", "system.devices", "system.connections"):
    FLOWS.setdefault(_name, Flow(PRIVATE, READ))
FLOWS.setdefault("system.troubleshoot", Flow(PRIVATE, WRITE))


def _result(report: dict[str, Any], note: str = "") -> dict[str, Any]:
    """The summary first, then the measured lines (short enough for the answer's prompt)."""
    details = [" ".join(line.split()) for line in report["lines"][1:] if line.strip()]
    out = {"ok": report.get("ok", True), "summary": report["summary"], "details": details[:14]}
    if not out["ok"]:
        out["error"] = report.get("error") or report["summary"]
    if note:
        out["note"] = note
    return out


@tool("system.diagnose", "Why is this PC busy or slow right now: CPU, memory, disk and GPU load, the top programs, "
      "Elvin's own jobs and model servers, and the likely cause. Read-only.", category="system")
async def system_diagnose(ctx: ToolContext) -> dict[str, Any]:
    return _result(await diag.report("busy"), "Measured just now on the PC Elvin runs on. Quote these numbers exactly.")


@tool("system.gpu", "Who is using the GPU of this PC: GPU memory and load per program, including the AI model servers. "
      "Read-only.", category="system")
async def system_gpu(ctx: ToolContext) -> dict[str, Any]:
    return _result(await diag.report("gpu"), "Measured just now on the PC Elvin runs on. Quote these numbers exactly.")


@tool("system.devices", "How many devices use Elvin: browsers signed in and online, paired device agents and their "
      "state, this PC. Read-only.", category="system")
async def system_devices(ctx: ToolContext) -> dict[str, Any]:
    return _result(await diag.report("devices"))


@tool("system.connections", "Check every connection with its speed or the reason it fails: internet, DNS, AI gateway, "
      "Docker Model Runner, database, Redis, virus scanner, model helpers, device agents. Read-only.",
      category="system")
async def system_connections(ctx: ToolContext) -> dict[str, Any]:
    return _result(await diag.report("connections"))


@tool("system.troubleshoot", "Fix connection problems: checks everything, tries again, repairs Elvin's own parts "
      "(connection pools, model helpers, this PC's agent) and asks for approval before any other step.",
      category="system")
async def system_troubleshoot(ctx: ToolContext) -> dict[str, Any]:
    from app.services.self_heal import get_healer

    await ctx.say("Checking every connection and repairing what Elvin may repair…")
    report = await get_healer().troubleshoot(ask=True, chat_id=ctx.chat_id, user_id=ctx.user_id)
    out = _result(report)
    for key in ("repaired", "still_down", "approval_requests"):
        if report[key]:
            out[key] = report[key]
    return out
