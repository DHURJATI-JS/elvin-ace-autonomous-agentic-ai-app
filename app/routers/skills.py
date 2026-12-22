"""Skills page + API: list (paginated, live), status/checksum/integrity checks, load/unload, upload (a skill file, with
its README.md, or a standalone package; full pipeline), untrusted files ("Verify & import"), detail (README, rendered
doc + manifest), "Regenerate README", export as a standalone package, usage stats, suggestions from repeated tasks,
delete (custom, approval + password) and re-trust (built-in, approval + password)."""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from app.core.guards import page, page_args
from app.core.limits import LIMITS
from app.core.templating import render
from app.db.session import DbSession
from app.decorators.auth import CurrentUser
from app.models.skills import Skill
from app.services import task_patterns
from app.skills import integrity, loader, registry
from app.skills import package as packages
from app.skills import readme as readmes
from app.skills import schema as S

router = APIRouter(tags=["skills"])
ROUTER_ORDER = 60
NAV = [{"label": "Skills", "href": "/skills", "icon": "puzzle", "order": 30, "group": "System"}]

NAME_PATTERN = S.NAME_PATTERN


def _clean_filename(name: str | None) -> str:
    name = unicodedata.normalize("NFKC", os.path.basename((name or "").replace("\\", "/")))
    return "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"/\\|?*').strip(" .")[:120] or "skill.md"


def _report_response(report: integrity.Report, row: Skill | None, *, ok_status: int = 200) -> JSONResponse:
    if row is not None and report.ok:
        return JSONResponse({"ok": True, "report": report.to_dict(), "skill": loader.skill_dict(row)},
                            status_code=ok_status)
    scan = next((c for c in report.checks if c.id == "clamav"), None)
    unreachable = scan is not None and not scan.ok and "unreachable" in scan.detail
    status = 503 if unreachable else 422
    first = report.errors()[0] if report.errors() else None
    detail = (f"Refused: {first.label} - {first.detail}" if first else "Refused")[:400]
    return JSONResponse({"ok": False, "detail": detail, "report": report.to_dict()}, status_code=status)


# --------------------------------------------------------------------------------------------- page
@router.get("/skills", response_class=HTMLResponse, name="skills_page")
async def skills_page(user: CurrentUser) -> Response:
    return render("skills/index.html", {"title": "Skills", "max_kb": LIMITS["skill_file_kb"],
                                        "max_readme_kb": readmes.max_bytes() // 1024,
                                        "max_zip_mb": packages.MAX_ZIP_BYTES // (1024 * 1024),
                                        "max_custom": LIMITS["custom_skills"], "schema_version": S.SCHEMA_VERSION})


# --------------------------------------------------------------------------------------------- collection routes
@router.get("/api/skills")
async def api_list(user: CurrentUser, db: DbSession, offset: int = 0, limit: int = 30, q: str = "",
                   status: str = "", kind: str = "", category: str = "") -> dict[str, Any]:
    off, lim = page_args(offset, limit)
    stmt = select(Skill)
    if status in loader.STATUSES:
        stmt = stmt.where(Skill.status == status)
    if kind == "builtin":
        stmt = stmt.where(Skill.builtin.is_(True))
    elif kind == "custom":
        stmt = stmt.where(Skill.builtin.is_(False))
    if category in S.CATEGORIES:
        stmt = stmt.where(Skill.category == category)
    needle = q.strip()[:80]
    if needle:
        like = f"%{needle}%"
        stmt = stmt.where(or_(Skill.name.ilike(like), Skill.title.ilike(like)))
    stmt = stmt.order_by(Skill.builtin.desc(), Skill.name).offset(off).limit(lim + 1)
    rows = (await db.execute(stmt)).scalars().all()
    return page([loader.skill_dict(r) for r in rows[:lim]], off, lim, len(rows) > lim)


@router.get("/api/skills/stats")
async def api_stats(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    counts = dict((await db.execute(select(Skill.status, func.count()).group_by(Skill.status))).all())
    builtin = int((await db.execute(select(func.count()).select_from(Skill).where(Skill.builtin.is_(True))))
                  .scalar_one())
    total = int(sum(counts.values()))
    return {"total": total, "builtin": builtin, "custom": total - builtin,
            "by_status": {s: int(counts.get(s, 0)) for s in loader.STATUSES},
            "untrusted": len(await loader.untrusted_files()), "in_memory": registry.loaded_names(),
            "max_custom": LIMITS["custom_skills"], "max_kb": LIMITS["skill_file_kb"]}


@router.get("/api/skills/untrusted")
async def api_untrusted(user: CurrentUser) -> dict[str, Any]:
    items = await loader.untrusted_files()
    return {"items": items, "count": len(items)}


class ImportBody(BaseModel):
    filename: str = Field(min_length=4, max_length=120)
    load: bool = True


@router.post("/api/skills/import")
async def api_import(body: ImportBody, user: CurrentUser) -> JSONResponse:
    try:
        report, row = await loader.import_file(body.filename, load=body.load)
    except loader.SkillError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _report_response(report, row)


async def _read_part(part: UploadFile | None, cap: int) -> bytes | None:
    if part is None:
        return None
    data = await part.read(cap + 1)
    await part.close()
    return data


@router.post("/api/skills/upload")
async def api_upload(user: CurrentUser, file: UploadFile = File(...), load: bool = Form(True),
                     readme: UploadFile | None = File(None), package: UploadFile | None = File(None),
                     update: str = Form("", max_length=64)) -> JSONResponse:
    """``file``: the skill (.md) or a standalone package (.zip). Optional: ``readme`` (README.md), ``package``
    (skill.json) and ``update`` (install it as the next version of this custom skill instead of as a new one)."""
    filename = _clean_filename(file.filename)
    if not filename.lower().endswith((".md", ".zip")) or readmes.is_readme(filename):
        raise HTTPException(400, "Skills are Markdown files: upload a .md file named <skill-name>.md (a README.md "
                                 "can come with it), or the .zip of an exported skill")
    if update and not re.match(NAME_PATTERN, update):
        raise HTTPException(400, "unknown skill to update")
    is_zip = filename.lower().endswith(".zip")
    data = await _read_part(file, packages.MAX_ZIP_BYTES if is_zip else S.MAX_FILE_BYTES) or b""
    if not data:
        raise HTTPException(400, "The file is empty.")
    checks: list[integrity.Check] = []
    try:
        if is_zip:
            incoming = packages.read_zip(data)
        else:
            incoming = packages.Incoming(filename, data, await _read_part(readme, readmes.max_bytes()),
                                         await _read_part(package, packages.MAX_JSON_BYTES))
    except packages.PackageError as exc:
        raise HTTPException(400, f"This package cannot be installed: {exc}.") from exc
    skill_bytes = incoming.skill
    if incoming.manifest is not None:
        skill_bytes, check = packages.check_package(incoming)
        checks.append(check)
    try:
        report, row = await loader.install(skill_bytes, filename=incoming.filename, source="upload", load=load,
                                           actor=f"user {user.id}", readme=incoming.readme, checks=checks,
                                           update_of=update)
    except loader.SkillError as exc:
        raise HTTPException(409, str(exc)) from exc
    return _report_response(report, row, ok_status=200)


@router.get("/api/skills/patterns")
async def api_patterns(user: CurrentUser, offset: int = 0, limit: int = 20, all: bool = False) -> dict[str, Any]:
    return await task_patterns.list_patterns(offset, limit, include_done=all)


@router.post("/api/skills/patterns/{pattern_id}/build")
async def api_pattern_build(pattern_id: int, user: CurrentUser) -> dict[str, Any]:
    try:
        job_id = await task_patterns.start_build(pattern_id, user_id=user.id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "job_id": job_id}


@router.post("/api/skills/patterns/{pattern_id}/dismiss")
async def api_pattern_dismiss(pattern_id: int, user: CurrentUser) -> dict[str, Any]:
    try:
        return await task_patterns.dismiss(pattern_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/api/skills/schema")
async def api_schema(user: CurrentUser) -> dict[str, Any]:
    return {"schema_version": S.SCHEMA_VERSION, "schema": S.SKILL_SCHEMA,
            "required_sections": list(S.REQUIRED_SECTIONS), "categories": list(S.CATEGORIES),
            "intents": list(S.INTENTS), "features": list(S.FEATURES), "platforms": list(S.PLATFORMS),
            "context_keys": list(S.CONTEXT_KEYS)}


@router.get("/api/skills/tools")
async def api_tools(user: CurrentUser) -> dict[str, Any]:
    from app.skills.tools import catalog

    live = {t["name"]: t for t in catalog()}
    contract = [{"name": c.name, "owner": c.owner, "required": list(c.required), "optional": list(c.optional),
                 "approval": c.approval or integrity.risky_tool(c.name), "network": c.network,
                 "loaded": c.name in live} for c in S.TOOL_CONTRACT.values()]
    extra = [{"name": n, "owner": "", "required": list((t["params"] or {}).get("required") or []),
              "optional": [], "approval": t["confirm"], "network": "", "loaded": True}
             for n, t in live.items() if n not in S.TOOL_CONTRACT]
    return {"items": sorted(contract + extra, key=lambda x: x["name"])}


@router.get("/api/skills/authoring")
async def api_authoring(user: CurrentUser) -> dict[str, Any]:
    from app.core.config import BASE_DIR

    for path in (loader.skills_root() / "SKILL_AUTHORING.md", BASE_DIR / "skills" / "SKILL_AUTHORING.md"):
        try:
            return {"markdown": path.read_text(encoding="utf-8")}
        except OSError:
            continue
    raise HTTPException(404, "The authoring guide is missing.")


# --------------------------------------------------------------------------------------------- single skill
def _name(name: str) -> str:
    if not re.match(NAME_PATTERN, name or ""):
        raise HTTPException(404, "no such skill")
    return name


@router.get("/api/skills/{name}")
async def api_detail(name: str, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = (await db.execute(select(Skill).where(Skill.name == _name(name)))).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "no such skill")
    return loader.skill_dict(row, detail=True)


@router.get("/api/skills/{name}/raw")
async def api_raw(name: str, user: CurrentUser, db: DbSession) -> PlainTextResponse:
    row = (await db.execute(select(Skill).where(Skill.name == _name(name)))).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "no such skill")
    try:
        data = loader.read_capped(loader.abs_path(row.path))
    except (OSError, ValueError) as exc:
        raise HTTPException(404, "the skill file is missing") from exc
    if integrity.sha256(data) != row.checksum:
        raise HTTPException(409, "The file no longer matches its verified checksum - it is not shown.")
    return PlainTextResponse(data.decode("utf-8", "replace"), media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f'inline; filename="{row.name}.md"',
                                      "X-Content-Type-Options": "nosniff"})


class ReadmeBody(BaseModel):
    overwrite: bool = False  # also replace a README written by a person


@router.post("/api/skills/{name}/readme")
async def api_readme(name: str, user: CurrentUser, body: ReadmeBody | None = None) -> dict[str, Any]:
    """"Regenerate README" (custom skills): a background job writes it; the page refreshes when it is done."""
    try:
        job_id = await loader.start_readme(_name(name), overwrite=bool(body and body.overwrite), user_id=user.id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except loader.SkillError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "job_id": job_id}


async def _package(name: str) -> packages.Package:
    try:
        return await loader.export_package(_name(name))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except loader.SkillError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/api/skills/{name}/package")
async def api_package(name: str, user: CurrentUser) -> dict[str, Any]:
    """What an export holds (files, SHA-256) and what to review before publishing it."""
    return (await _package(name)).info()


@router.get("/api/skills/{name}/export")
async def api_export(name: str, user: CurrentUser) -> Response:
    """The standalone package of a skill as a zip."""
    pkg = await _package(name)
    return Response(pkg.to_zip(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{pkg.zip_name}"',
                             "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@router.post("/api/skills/{name}/load")
async def api_load(name: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return await loader.load_skill(_name(name), actor=f"user {user.id}")
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except loader.SkillError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/skills/{name}/unload")
async def api_unload(name: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return await loader.unload_skill(_name(name), actor=f"user {user.id}")
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/skills/{name}/verify")
async def api_verify(name: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return await loader.verify_skill(_name(name))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/skills/{name}/delete")
async def api_delete(name: str, user: CurrentUser) -> dict[str, Any]:
    """Creates a password-protected approval (kind skill.delete); the skill is deleted only after approval."""
    try:
        return await loader.request_delete(_name(name), user_id=user.id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except loader.SkillError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/skills/{name}/retrust")
async def api_retrust(name: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return await loader.request_retrust(_name(name), user_id=user.id)
    except loader.SkillError as exc:
        raise HTTPException(409, str(exc)) from exc
