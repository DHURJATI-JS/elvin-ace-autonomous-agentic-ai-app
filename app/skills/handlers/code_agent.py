"""Built-in skill handler ``code-agent``: the Elvin coding agent from the chat.

Inputs (skills/builtin/code-agent.md): ``project``, ``instruction``, optional ``run_command``; the planner adds
``request`` (the user's full message). Starts a coding task (plan -> library gate -> write -> permission dialog
with the exact diff -> journal -> version -> sandbox tests -> fix), or stores a project memory for
"remember: ...", or runs one sandbox command after approval. Nothing is written before the user approves.
"""

from __future__ import annotations

from typing import Any

from app.skills import routing
from app.skills.registry import skill_handler
from app.skills.tools import ToolContext


def wanted(instruction: str) -> str | None:
    """"scan" or "hunt" instead of a coding task; the words are in skills/builtin/code-agent.md (routing "phrases")."""
    asks = routing.rules("code-agent").phrases
    return next((kind for kind in ("scan", "hunt") if asks[kind].search(instruction)), None)


@skill_handler("code-agent")
async def run(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.skills import code_tools as tools

    project = args.get("project")
    instruction = str(args.get("instruction") or args.get("request") or "").strip()
    command = str(args.get("run_command") or "").strip()
    if not instruction and not command:
        return {"ok": False, "error": "tell Elvin what to change or build"}
    kind = wanted(instruction) if instruction and not command else None
    if kind:
        return await (tools.code_scan_vulns if kind == "scan" else tools.code_bug_hunt)(ctx, project)
    request = str(args.get("request") or "").strip()
    only_run = routing.rules("code-agent").phrases["only_run"]
    if command and (not instruction or (instruction == request and only_run.match(instruction))):
        return await tools.code_run(ctx, project, command)
    if command:
        instruction = f"{instruction}\n\nAfter the change, test it with: {command}"
    return await tools.code_task(ctx, project, instruction, effort=args.get("effort") or ctx.effort)
