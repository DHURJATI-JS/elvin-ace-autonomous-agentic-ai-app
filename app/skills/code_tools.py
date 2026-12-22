"""Tools of the coding agent (docs/TOOLS.md "code" row): code.task, code.run [A], code.scan_vulns, code.bug_hunt,
github.create_repo [A], github.push [A], github.clone - plus code.load_test [A].

Approval rules: tools marked [A] always end in an explicit user decision. When the planner already asked the user
in its own permission dialog for exactly this call (``ctx.extra["approved"]``), the tool runs it without a second
dialog; otherwise it opens its own detailed dialog (diff / command / push plan) and never acts before approval.
Tools never claim success they did not achieve.
"""

from __future__ import annotations

from typing import Any

from app.db.session import get_sessionmaker
from app.models.chat import Chat
from app.services.approvals import wait_for_decision
from app.services.code import agent, project_memory, sandbox, vulns
from app.services.code.paths import project_root
from app.services.code.projects import get_project
from app.skills.tools import ToolContext, tool

PROJECT = {"type": ["string", "integer"], "description": "Project id, folder name or name", "minLength": 1,
           "maxLength": 200}


def _pre_approved(ctx: ToolContext) -> bool:
    return bool((ctx.extra or {}).get("approved") is True)


async def resolve_project(ctx: ToolContext, project: Any) -> Any:
    """The project by id/slug/name; empty -> the project of the chat this tool runs in."""
    async with get_sessionmaker()() as db:
        if project in (None, "") and ctx.chat_id:
            chat = await db.get(Chat, ctx.chat_id)
            if chat is not None and chat.project_id:
                project = chat.project_id
        if project in (None, ""):
            raise LookupError("name the project (or run this from a chat inside a project)")
        found = await get_project(db, project)
        await db.commit()
        return found


async def _say(ctx: ToolContext, message: str) -> None:
    if ctx.step:
        await ctx.step(message)


@tool("code.task", "Start the Elvin coding agent on a project: plan, library gate (OSV.dev), write the code, "
      "permission dialog with the exact diff, crash-safe apply, hash-chained version, sandbox tests, fix rounds. "
      "'remember: <fact>' stores a project memory instead.",
      params={"type": "object", "properties": {
          "project": PROJECT,
          "instruction": {"type": "string", "minLength": 3, "maxLength": 8000},
          "effort": {"type": "string", "enum": ["low", "medium", "high", "max"]}},
          "required": ["project", "instruction"], "additionalProperties": False},
      risk="medium", category="code")
async def code_task(ctx: ToolContext, project: Any, instruction: str, effort: str | None = None) -> dict[str, Any]:
    try:
        proj = await resolve_project(ctx, project)
    except LookupError as exc:
        return {"ok": False, "error": str(exc)}
    fact = project_memory.parse_remember(instruction)
    async with get_sessionmaker()() as db:
        proj = await db.get(type(proj), proj.id)
        if fact:
            row, created = await project_memory.remember(db, proj, fact)
            await db.commit()
            return {"ok": True, "memory": project_memory.memory_dict(row), "created": created,
                    "message": f"Saved to the memory of {proj.name} (used only in that project)."}
        try:
            task = await agent.create_task(db, proj, instruction, effort=effort or ctx.effort or "medium",
                                           user_id=ctx.user_id, chat_id=ctx.chat_id, enforce_queue=False)
        except (agent.TaskConflict, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
    url = f"/code/p/{proj.id}?task={task.id}"
    await _say(ctx, f"Started coding task #{task.id} in {proj.name}")
    return {"ok": True, "task_id": task.id, "project": proj.name, "status": "started", "url": url,
            "message": (f"Elvin started task #{task.id} in {proj.name}: it plans, checks every library and then shows "
                        "a permission dialog with the exact diff - nothing is written before you approve. The "
                        "summary is posted here when it finishes."),
            "artifacts": [{"type": "link", "url": url, "title": f"Coding task #{task.id} ({proj.name})"}]}


@tool("code.run", "Run a shell command in a project's Docker sandbox (no network, CPU/memory limits, 180 s, throw-away "
      "copy of the project). Always needs the user's approval.",
      params={"type": "object", "properties": {"project": PROJECT,
                                               "command": {"type": "string", "minLength": 1, "maxLength": 2000}},
              "required": ["project", "command"], "additionalProperties": False},
      risk="medium", category="code")
async def code_run(ctx: ToolContext, project: Any, command: str) -> dict[str, Any]:
    try:
        proj = await resolve_project(ctx, project)
    except LookupError as exc:
        return {"ok": False, "error": str(exc)}
    why = sandbox.refuse_reason(command)
    if why:
        return {"ok": False, "error": f"Refused: {why}"}
    if not _pre_approved(ctx):
        appr = await agent.request_run_approval(proj, command, user_id=ctx.user_id, chat_id=ctx.chat_id,
                                                job_id=ctx.job_id, skill=ctx.skill)
        if not ctx.job_id:
            return {"ok": True, "pending_approval": appr.id,
                    "message": "Waiting for your approval - the command runs in the sandbox after you approve."}
        await _say(ctx, "Waiting for your approval to run the command")
        decision = await wait_for_decision(appr.id, timeout=1800)
        if decision != "approved":
            return {"ok": False, "declined": True, "error": f"Not run: the approval was {decision}."}
    await _say(ctx, f"Running in the sandbox: {command[:80]}")
    result = await sandbox.run_command(project_root(proj.slug), command, say=ctx.step)
    run = await agent.record_run(proj.id, command, task_id=None, source="tool", job_id=ctx.job_id, result=result)
    ok = result.status == "ok"
    return {"ok": ok, "status": result.status, "exit_code": result.exit_code, "output": result.output[-4000:],
            "run_id": run["id"], "image": result.image,
            **({} if ok else {"error": f"the command {result.status}" + (f" (exit {result.exit_code})"
                                                                         if result.exit_code is not None else "")})}


@tool("code.scan_vulns", "Check every dependency of a project (manifests + lockfiles) on OSV.dev: vulnerable "
      "versions with the smallest fixing upgrade, packages that do not exist, known-malicious packages.",
      params={"type": "object", "properties": {"project": PROJECT}, "required": ["project"],
              "additionalProperties": False}, risk="low", category="code")
async def code_scan_vulns(ctx: ToolContext, project: Any) -> dict[str, Any]:
    try:
        proj = await resolve_project(ctx, project)
    except LookupError as exc:
        return {"ok": False, "error": str(exc)}
    result = await vulns.tool_scan(proj, step=ctx.step)
    if result.get("status") != "done":
        return {"ok": False, "error": result.get("error") or "the scan failed"}
    url = f"/code/p/{proj.id}/vulns"
    return {"ok": True, "scan_id": result["scan_id"], "counts": result.get("counts"), "top": result.get("top"),
            "url": url, "artifacts": [{"type": "link", "url": url, "title": f"Vuln Scan of {proj.name}"}]}


@tool("code.bug_hunt", "White-box security review of a project: rule-based pre-scan (secrets, eval, SQL concatenation, "
      "shell=True, weak crypto, path traversal...) plus an AI review in parallel chunks. CSV export on the page.",
      params={"type": "object", "properties": {"project": PROJECT}, "required": ["project"],
              "additionalProperties": False}, risk="low", category="code")
async def code_bug_hunt(ctx: ToolContext, project: Any) -> dict[str, Any]:
    from app.services.code import bughunt

    return await bughunt.tool_bug_hunt(ctx, project)


@tool("code.load_test", "Load-test a web app you own with Locust (targets limited to this computer/LAN). Always needs "
      "the user's approval.",
      params={"type": "object", "properties": {
          "project": PROJECT, "target": {"type": "string", "minLength": 8, "maxLength": 500},
          "users": {"type": "integer", "minimum": 1, "maximum": 500},
          "duration": {"type": "integer", "minimum": 5, "maximum": 1800},
          "spawn_rate": {"type": "number", "exclusiveMinimum": 0, "maximum": 100},
          "paths": {"type": "array", "items": {"type": "string", "maxLength": 500}, "maxItems": 30}},
          "required": ["project", "target"], "additionalProperties": False},
      risk="medium", category="code")
async def code_load_test(ctx: ToolContext, project: Any, target: str, users: int = 10, duration: int = 30,
                         spawn_rate: float | None = None, paths: list[str] | None = None) -> dict[str, Any]:
    from app.services.code import loadtest

    return await loadtest.tool_load_test(ctx, project, target, users=users, duration=duration, spawn_rate=spawn_rate,
                                         paths=paths)


@tool("github.create_repo", "Create a new GitHub repository (private by default) with GITHUB_TOKEN. Needs approval; "
      "nothing on GitHub is ever deleted or rewritten.",
      params={"type": "object", "properties": {
          "name": {"type": "string", "minLength": 1, "maxLength": 100},
          "private": {"type": "boolean"}, "description": {"type": ["string", "null"], "maxLength": 350}},
          "required": ["name"], "additionalProperties": False},
      risk="medium", category="code")
async def github_create_repo(ctx: ToolContext, name: str, private: bool = True,
                             description: str | None = None) -> dict[str, Any]:
    from app.services.code import gitops

    if _pre_approved(ctx):
        prep = await gitops.prepare_create(name=name, private=private, description=description or "")
        if not prep.get("ok"):
            return prep
        return await gitops.perform_create(prep["spec"], user_id=ctx.user_id,
                                           project_id=prep["spec"].get("project_id"))
    return await gitops.github_create_repo(ctx, name, private=private, description=description or "")


@tool("github.push", "Push a project (or a workspace folder) to a GitHub repository: secret scan, safe .gitignore, "
      "no-reply commit e-mail, never force. Needs approval.",
      params={"type": "object", "properties": {
          "repo": {"type": "string", "minLength": 1, "maxLength": 200},
          "project": {"type": ["string", "integer", "null"], "maxLength": 200},
          "folder": {"type": ["string", "null"], "maxLength": 400},
          "message": {"type": ["string", "null"], "maxLength": 500}},
          "required": ["repo"], "additionalProperties": False},
      risk="medium", category="code")
async def github_push(ctx: ToolContext, repo: str, project: Any = None, folder: str | None = None,
                      message: str | None = None) -> dict[str, Any]:
    from app.services.code import gitops

    if project in (None, "") and not folder and ctx.chat_id:
        try:
            project = (await resolve_project(ctx, None)).id
        except LookupError:
            project = None
    if project in (None, "") and not folder:
        return {"ok": False, "error": "name the project or the workspace folder to push"}
    if _pre_approved(ctx):
        prep = await gitops.prepare_push(repo=repo, project=project, folder=folder, message=message)
        if not prep.get("ok"):
            return prep
        return await gitops.perform_push(prep["spec"], step=ctx.step, user_id=ctx.user_id)
    return await gitops.github_push(ctx, repo, project=project, folder=folder, message=message)


@tool("github.clone", "Clone a public repository into quarantine; the user reads the README and licence terms, agrees, "
      "every file is scanned by ClamAV, then it becomes a project.",
      params={"type": "object", "properties": {"url": {"type": "string", "minLength": 10, "maxLength": 500}},
              "required": ["url"], "additionalProperties": False}, risk="low", category="code")
async def github_clone(ctx: ToolContext, url: str) -> dict[str, Any]:
    from app.services.code import clone

    return await clone.github_clone(ctx, url)


# the built-in skill handler (handlers/ is autoloaded too; importing here guarantees registration order)
from app.skills.handlers import code_agent as _code_agent  # noqa: E402,F401
