"""Vuln Scan: every dependency of a project checked against OSV.dev, with the smallest upgrade that fixes ALL of
its advisories, a diff preview and a one-click fix (approval) - or a vetted alternative when no fix exists.

Manifests and lockfiles: requirements*.txt, pyproject.toml, poetry.lock, Pipfile.lock, package.json,
package-lock.json, yarn.lock, go.mod, go.sum (Go), Cargo.lock (crates.io), Gemfile.lock (RubyGems) and
composer.lock (Packagist). Packages that do not exist on their registry (AI-invented names) and known-malicious
packages are reported too.

Lockfile rules (no false alarms for code that is not from the public registry):

* Cargo.lock - only crates whose ``source`` is the crates.io index; workspace/path crates (no source) and git or
  private-registry crates are not looked up;
* Gemfile.lock - only the ``GEM`` section(s) served by rubygems.org; ``GIT``/``PATH`` gems are skipped and the
  platform suffix is removed (``nokogiri (1.16.0-x86_64-linux)`` -> 1.16.0);
* composer.lock - ``packages`` and ``packages-dev``; ``v1.2.3`` -> 1.2.3, branch versions (``dev-main``,
  ``2.x-dev``) count as unpinned;
* go.sum - per module the highest version whose code was downloaded (lines with an ``h1:`` hash of the module,
  not only of its ``go.mod``); a module that go.mod in the same folder already lists with that version is checked
  once. Go versions are sent to OSV without the leading ``v``.
"""

from __future__ import annotations

import asyncio
import json
import re
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.chat import Project
from app.models.code_models import CodeVulnScan
from app.services.approvals import approval_executor, create_approval
from app.services.code import gate as gate_mod
from app.services.code import limits as L
from app.services.code import osv, versions
from app.services.code.fsutil import project_lock, run_uncancellable, sha256_bytes
from app.services.code.journal import Change, apply_changes
from app.services.code.paths import PathRefused, iter_files, project_root, resolve_in
from app.services.code.projects import iso
from app.services.queue import JobContext, enqueue, job_handler
from app.services.realtime import sync

SEV_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "unknown": 4}
EDITABLE = re.compile(r"(^|/)(requirements[\w.-]*\.(txt|in)|package\.json|pyproject\.toml)$", re.I)
MANIFEST = re.compile(r"(^|/)(requirements[\w.-]*\.(txt|in)|pyproject\.toml|poetry\.lock|Pipfile\.lock|"
                      r"package\.json|package-lock\.json|yarn\.lock|go\.mod|go\.sum|Cargo\.lock|Gemfile\.lock|"
                      r"composer\.lock)$", re.I)
#: Cargo.lock ``source`` values of crates.io (git index and the sparse protocol)
_CRATES_IO = re.compile(r"^(registry|sparse)\+https://(github\.com/rust-lang/crates\.io-index|index\.crates\.io)",
                        re.I)
_GEM_SPEC = re.compile(r"^ {4}([A-Za-z0-9_.-]+) \(([^()\s]+)\)\s*$")
_GO_VERSION = re.compile(r"^v\d[\w.+-]*$")


# ------------------------------------------------------------------ parsing
def _dep(eco: str, name: str, version: str | None, manifest: str, spec: str = "") -> dict[str, Any]:
    return {"ecosystem": eco, "name": name.strip(), "version": (version or "").strip() or None,
            "manifest": manifest, "spec": spec[:200]}


def _cargo_lock(text: str, rel: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for pkg in tomllib.loads(text).get("package") or []:
        if not isinstance(pkg, dict) or not pkg.get("name"):
            continue
        source = str(pkg.get("source") or "").strip()
        if source and not _CRATES_IO.match(source):
            continue  # a git or private-registry crate: OSV's crates.io data does not describe it
        dep = _dep("crates.io", str(pkg["name"]), pkg.get("version"), rel)
        if not source:
            dep["local"] = True  # a workspace / path crate of the project itself (collect() leaves it out)
        out.append(dep)
    return out


def _gemfile_lock(text: str, rel: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    section, from_rubygems, in_specs = "", True, False
    for line in text.splitlines():
        if line and not line.startswith(" "):
            section, from_rubygems, in_specs = line.strip(), True, False
            continue
        if section != "GEM":
            continue  # GIT / PATH gems, PLATFORMS, DEPENDENCIES, BUNDLED WITH ...
        stripped = line.strip()
        if line.startswith("  remote:"):
            from_rubygems = "rubygems.org" in stripped.split(":", 1)[1]
            continue
        if stripped == "specs:":
            in_specs = True
            continue
        m = _GEM_SPEC.match(line) if in_specs and from_rubygems else None
        if m:  # 4 spaces = a locked gem; its own dependencies (6 spaces) are listed as gems of their own
            out.append(_dep("RubyGems", m.group(1), m.group(2).split("-", 1)[0], rel))
    return out


def _composer_lock(text: str, rel: str) -> list[dict[str, Any]]:
    data = json.loads(text)
    out: list[dict[str, Any]] = []
    for section in ("packages", "packages-dev"):
        for pkg in data.get(section) or []:
            if not isinstance(pkg, dict) or not pkg.get("name"):
                continue
            version = str(pkg.get("version") or "").strip()
            if version.startswith("dev-") or version.endswith("-dev"):
                version = ""  # a branch, not a release: reported as unpinned
            out.append(_dep("Packagist", str(pkg["name"]), version.removeprefix("v"), rel))
    return out


def _go_sum(text: str, rel: str) -> list[dict[str, Any]]:
    best: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 3 or not parts[2].startswith("h1:"):
            continue
        module, version = parts[0], parts[1]
        if version.endswith("/go.mod") or not _GO_VERSION.match(version):
            continue  # only the module's go.mod was downloaded (module graph), not its code
        current = best.get(module)
        if current is None or osv.compare("Go", version, current) > 0:
            best[module] = version
    return [_dep("Go", module, version, rel) for module, version in sorted(best.items())]


def parse_manifest(rel: str, text: str) -> list[dict[str, Any]]:
    name = rel.rsplit("/", 1)[-1].lower()
    out: list[dict[str, Any]] = []
    try:
        if re.fullmatch(r"requirements[\w.-]*\.(txt|in)", name):
            out = [_dep("PyPI", d.name, d.version, rel, d.spec) for d in gate_mod.deps_from_requirements(text, rel)
                   if d.name != "custom-index"]
        elif name == "pyproject.toml":
            out = [_dep("PyPI", d.name, d.version, rel, d.spec) for d in gate_mod.deps_from_pyproject(text, rel)]
        elif name == "package.json":
            out = [_dep("npm", d.name, d.version, rel, d.spec) for d in gate_mod.deps_from_package_json(text, rel)]
        elif name == "poetry.lock":
            data = tomllib.loads(text)
            out = [_dep("PyPI", p.get("name", ""), p.get("version"), rel) for p in data.get("package") or []
                   if isinstance(p, dict) and p.get("name")
                   and (p.get("source") or {}).get("type") not in ("git", "directory", "file", "url")]
        elif name == "cargo.lock":
            out = _cargo_lock(text, rel)
        elif name == "pipfile.lock":
            data = json.loads(text)
            for section in ("default", "develop"):
                for pkg, info in (data.get(section) or {}).items():
                    ver = str((info or {}).get("version", "")).lstrip("=")
                    out.append(_dep("PyPI", pkg, ver or None, rel))
        elif name == "package-lock.json":
            data = json.loads(text)
            for key, info in (data.get("packages") or {}).items():
                if not key or not isinstance(info, dict) or info.get("link"):
                    continue
                pkg = key.rsplit("node_modules/", 1)[-1]
                out.append(_dep("npm", pkg, info.get("version"), rel))
            if not data.get("packages"):
                for pkg, info in (data.get("dependencies") or {}).items():
                    out.append(_dep("npm", pkg, (info or {}).get("version"), rel))
        elif name == "yarn.lock":
            current: list[str] = []
            for line in text.splitlines():
                if line and not line.startswith((" ", "#")) and line.rstrip().endswith(":"):
                    current = [s.strip().strip('"') for s in line.rstrip(":").split(",")]
                elif line.strip().startswith("version") and current:
                    ver = line.split(None, 1)[1].strip().strip('"')
                    spec = current[0]
                    pkg = spec.rsplit("@", 1)[0] if not spec.startswith("@") else "@" + spec[1:].rsplit("@", 1)[0]
                    out.append(_dep("npm", pkg, ver, rel))
                    current = []
        elif name == "go.mod":
            in_block = False
            for line in text.splitlines():
                s = line.strip()
                if s.startswith("require ("):
                    in_block = True
                    continue
                if in_block and s == ")":
                    in_block = False
                    continue
                m = re.match(r"^(?:require\s+)?([\w./-]+\.[\w./-]+)\s+(v[\w.+-]+)", s)
                if m and (in_block or s.startswith("require")):
                    out.append(_dep("Go", m.group(1), m.group(2), rel))
        elif name == "go.sum":
            out = _go_sum(text, rel)
        elif name == "gemfile.lock":
            out = _gemfile_lock(text, rel)
        elif name == "composer.lock":
            out = _composer_lock(text, rel)
    except (ValueError, tomllib.TOMLDecodeError, KeyError, TypeError, IndexError, AttributeError):
        return []
    return [d for d in out if d["name"]]


def _folder(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def collect(base: Path) -> tuple[list[str], list[dict[str, Any]]]:
    manifests: list[str] = []
    deps: list[dict[str, Any]] = []
    for entry in iter_files(base, max_files=20000):
        if MANIFEST.search(entry.rel) and entry.size < 8 * 1024 * 1024:
            manifests.append(entry.rel)
            try:
                text = entry.path.read_text("utf-8", "replace")
            except OSError:
                continue
            deps.extend(parse_manifest(entry.rel, text))
    deps = [d for d in deps if not d.get("local")]  # the project's own crates are not on a registry
    in_go_mod = {(_folder(d["manifest"]), d["name"], d["version"]) for d in deps
                 if d["ecosystem"] == "Go" and d["manifest"].lower().endswith("go.mod")}
    deps = [d for d in deps if not (d["manifest"].lower().endswith("go.sum")
                                    and (_folder(d["manifest"]), d["name"], d["version"]) in in_go_mod)]
    unique: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for d in deps:
        key = (d["ecosystem"], osv.normalize_name(d["ecosystem"], d["name"]), d["version"] or "", d["manifest"])
        unique.setdefault(key, d)
    return manifests, list(unique.values())[:L.VULN_MAX_DEPS]


# ------------------------------------------------------------------ checking
async def check_dep(dep: dict[str, Any]) -> dict[str, Any] | None:
    """A finding for ``dep`` or None when it is fine."""
    eco, name, version = dep["ecosystem"], dep["name"], dep["version"]
    finding = {**dep, "advisories": [], "severity": "unknown", "fix_version": None, "status": "ok",
               "fixable": False, "alternative": gate_mod.ALTERNATIVES.get(eco, {}).get(osv.normalize_name(eco, name))}
    info = None
    if eco in ("PyPI", "npm"):
        try:
            info = await osv.registry_info(eco, name)
        except osv.LookupFailed as exc:
            finding.update(status="unverified", note=str(exc))
            return finding
        if not info.exists:
            finding.update(status="missing", severity="high",
                           note=f"'{name}' does not exist on {eco} (invented or misspelled)")
            return finding
    try:
        vulns = await osv.query(eco, name, version) if version else await osv.query(eco, name)
    except osv.LookupFailed as exc:
        finding.update(status="unverified", note=str(exc))
        return finding
    if osv.is_malicious(vulns):
        finding.update(status="malicious", severity="critical", advisories=[osv.advisory_summary(v) for v in vulns[:8]],
                       note="known-malicious package - remove it", alternative=finding["alternative"] or
                       "a maintained package for the same job")
        return finding
    if not version:
        finding.update(status="unpinned", severity="low",
                       note="no exact version pinned - the scan cannot tell which release you install")
        return finding
    if not vulns:
        return None
    try:
        all_vulns = await osv.query(eco, name)
    except osv.LookupFailed:
        all_vulns = vulns
    fix = osv.smallest_fix(all_vulns, eco, name, version, info.versions if info and info.versions else None)
    if fix and eco == "Go" and not fix.startswith("v"):
        fix = f"v{fix}"  # Go module versions are written with a "v" (go.mod / go get)
    advisories = [osv.advisory_summary(v) for v in vulns[:20]]
    worst = min((a["severity"] for a in advisories), key=lambda s: SEV_ORDER.get(s, 9), default="unknown")
    finding.update(status="vulnerable", severity=worst, advisories=advisories, fix_version=fix,
                   fixable=bool(fix and EDITABLE.search(dep["manifest"])),
                   note=(f"upgrade to {fix} (the smallest version that fixes all {len(vulns)} advisories)" if fix
                         else "no fixed release exists - use an alternative"))
    return finding


async def run_scan(scan_id: int, *, step: Any = None, user_id: int | None = None) -> dict[str, Any]:
    async with get_sessionmaker()() as db:
        scan = await db.get(CodeVulnScan, scan_id)
        if scan is None:
            return {"error": "scan not found"}
        project = await db.get(Project, scan.project_id)
        scan.status = "running"
        await db.commit()
    await sync(user_id, "code_vulnscan", "update", scan_id, {"status": "running"})
    try:
        if project is None:
            raise LookupError("project not found")
        manifests, deps = await asyncio.to_thread(collect, project_root(project.slug))
        if step:
            await step(f"Checking {len(deps)} dependencies from {len(manifests)} manifest(s) on OSV.dev…")
        sem = asyncio.Semaphore(8)

        async def one(d: dict[str, Any]) -> dict[str, Any] | None:
            async with sem:
                return await check_dep(d)

        results = await asyncio.gather(*(one(d) for d in deps))
        findings = sorted((r for r in results if r), key=lambda f: (SEV_ORDER.get(f["severity"], 9), f["name"]))
        counts: dict[str, int] = {"dependencies": len(deps), "ok": len(deps) - len(findings)}
        for f in findings:
            counts[f["status"]] = counts.get(f["status"], 0) + 1
        status, error = "done", None
    except Exception as exc:  # noqa: BLE001 - the scan reports its own failure
        findings, manifests, counts, status, error, deps = [], [], {}, "failed", str(exc)[:500], []
    async with get_sessionmaker()() as db:
        scan = await db.get(CodeVulnScan, scan_id)
        if scan is None:
            return {"error": "scan deleted"}
        scan.status, scan.error = status, error
        scan.manifests, scan.findings, scan.counts = manifests, findings, counts
        scan.deps_count = len(deps)
        scan.finished_at = datetime.now(UTC)
        await db.commit()
        data = scan_dict(scan)
        old = (await db.execute(select(CodeVulnScan.id).where(CodeVulnScan.project_id == scan.project_id)
                                .order_by(CodeVulnScan.id.desc()).offset(L.VULN_SCANS_KEPT))).scalars().all()
        for sid in old:
            row = await db.get(CodeVulnScan, sid)
            if row is not None:
                await db.delete(row)
        await db.commit()
    await sync(user_id, "code_vulnscan", "update", scan_id, data)
    return {"scan_id": scan_id, "status": status, "counts": counts, "error": error}


def scan_dict(s: CodeVulnScan, *, full: bool = True) -> dict[str, Any]:
    data = {"id": s.id, "project_id": s.project_id, "status": s.status, "manifests": s.manifests or [],
            "deps_count": s.deps_count, "counts": s.counts or {}, "error": s.error, "job_id": s.job_id,
            "created_at": iso(s.created_at), "finished_at": iso(s.finished_at)}
    if full:
        data["findings"] = s.findings or []
    return data


async def start_scan(db: Any, project: Project, *, user_id: int | None = None) -> CodeVulnScan:
    scan = CodeVulnScan(project_id=project.id, status="queued")
    db.add(scan)
    await db.commit()
    job_id = await enqueue("code.vulnscan", {"scan_id": scan.id}, title=f"Vuln scan: {project.name}",
                           user_id=user_id, lane="background")
    async with get_sessionmaker()() as session:
        row = await session.get(CodeVulnScan, scan.id)
        if row is not None:
            row.job_id = job_id
            await session.commit()
            scan = row
    await sync(user_id, "code_vulnscan", "create", scan.id, scan_dict(scan, full=False))
    return scan


@job_handler("code.vulnscan", lane="background", timeout_s=1200, max_attempts=1, title="Vulnerability scan")
async def _scan_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    return await run_scan(int(payload["scan_id"]), step=ctx.step, user_id=ctx.user_id)


# ------------------------------------------------------------------ fixes
def rewrite_manifest(rel: str, text: str, name: str, new_version: str) -> str:
    low = rel.rsplit("/", 1)[-1].lower()
    if low == "package.json":
        return gate_mod.pin_package_json(text, {name: new_version})
    if low == "pyproject.toml":
        pattern = re.compile(rf"([\"']){re.escape(name)}(\[[^\]]*\])?\s*(==|>=|~=|===)\s*[\w.*+!-]+", re.I)
        return pattern.sub(lambda m: f"{m.group(1)}{name}{m.group(2) or ''}=={new_version}", text)
    return gate_mod.pin_requirements(text, {name: new_version})


async def preview_fix(db: Any, project: Project, scan_id: int, index: int) -> dict[str, Any]:
    scan = await db.get(CodeVulnScan, scan_id)
    if scan is None or scan.project_id != project.id:
        raise LookupError("scan not found")
    findings = scan.findings or []
    if not 0 <= index < len(findings):
        raise LookupError("finding not found")
    f = findings[index]
    if not f.get("fixable") or not f.get("fix_version"):
        raise ValueError("this finding has no automatic fix - " + (f.get("note") or "see the advisory"))
    base = project_root(project.slug)
    try:
        target = resolve_in(base, f["manifest"])
        old = target.read_bytes()
    except (PathRefused, OSError) as exc:
        raise ValueError(f"cannot read {f['manifest']}") from exc
    new = rewrite_manifest(f["manifest"], old.decode("utf-8", "replace"), f["name"], f["fix_version"]).encode()
    if new == old:
        raise ValueError(f"{f['manifest']} does not pin {f['name']} in a way that can be rewritten automatically")
    diff = versions.unified_diff(f["manifest"], old, new)
    return {"finding": f, "manifest": f["manifest"], "diff": diff, "base_sha": sha256_bytes(old),
            "content": new.decode("utf-8")}


async def request_fix(db: Any, project: Project, scan_id: int, index: int, *, user_id: int | None) -> Approval:
    prev = await preview_fix(db, project, scan_id, index)
    f = prev["finding"]
    await db.commit()
    return await create_approval(
        "code.vuln_fix", f"Upgrade {f['name']} to {f['fix_version']} in {project.name}",
        f"Vuln Scan found {len(f['advisories'])} advisor{'y' if len(f['advisories']) == 1 else 'ies'} for "
        f"**{f['name']} {f['version']}**. Upgrade to **{f['fix_version']}** - the smallest release that fixes all of "
        f"them - in `{prev['manifest']}`. Re-lock your lockfile afterwards if you use one.",
        payload={"project_id": project.id, "manifest": prev["manifest"], "content": prev["content"],
                 "base_sha": prev["base_sha"], "name": f["name"], "version": f["fix_version"], "user_id": user_id},
        preview={"diff": prev["diff"]}, risk="medium", skill="code-agent", ttl_s=L.APPROVAL_TTL_S, user_id=user_id)


@approval_executor("code.vuln_fix")
async def _apply_fix(db: Any, appr: Approval) -> dict[str, Any]:
    p = appr.payload or {}
    project = await db.get(Project, int(p.get("project_id") or 0))
    if project is None:
        return {"ok": False, "error": "project not found"}
    await db.commit()
    async with project_lock(project.id):
        base = project_root(project.slug)
        target = resolve_in(base, p["manifest"])
        current = target.read_bytes() if target.is_file() else b""
        if sha256_bytes(current) != p.get("base_sha"):
            return {"ok": False, "error": f"{p['manifest']} changed after the preview - rescan and try again "
                                          "(stale preview, nothing was changed)"}
        await run_uncancellable(apply_changes, project.id, base, [Change(p["manifest"], p["content"].encode())],
                                label=f"vuln fix {p['name']}")
        async with get_sessionmaker()() as session:
            proj = await session.get(Project, project.id)
            version, _ = await versions.snapshot_unlocked(session, proj, label=f"upgrade {p['name']} to "
                                                          f"{p['version']} (Vuln Scan)", author="user")
    await sync(p.get("user_id"), "code_version", "create", version.id if version else None,
               {"project_id": project.id})
    return {"ok": True, "manifest": p["manifest"], "version_id": version.id if version else None}


async def tool_scan(project: Project, *, step: Any = None) -> dict[str, Any]:
    """Inline scan for the ``code.scan_vulns`` tool."""
    async with get_sessionmaker()() as db:
        scan = CodeVulnScan(project_id=project.id, status="running")
        db.add(scan)
        await db.commit()
        scan_id = scan.id
    result = await run_scan(scan_id, step=step)
    async with get_sessionmaker()() as db:
        scan = await db.get(CodeVulnScan, scan_id)
        findings = (scan.findings if scan else []) or []
    return {**result, "top": [{k: f.get(k) for k in ("name", "version", "ecosystem", "status", "severity",
                                                      "fix_version", "note", "manifest")} for f in findings[:10]]}
