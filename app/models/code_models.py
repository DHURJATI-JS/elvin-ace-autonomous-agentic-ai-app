"""Tables of the Elvin coding agent (the shared ``CodeTask`` lives in app/models/system.py).

* ``CodeVersion``      timestamped, hash-chained snapshot of a project (content-addressed blobs on disk, the
                        manifest here AND as a local JSON copy, so tampering with either is detected);
* ``CodeChangeSet``    one proposed multi-file change of a task step (all-or-nothing, shown as a diff);
* ``CodeTaskEvent``    the task chat timeline (plan, library checks, diffs, approvals, sandbox output, summary);
* ``CodeRun``          sandbox runs (editor Run button, task tests, ``code.run``);
* ``CodeBugHunt`` / ``CodeVulnScan`` / ``CodeLoadTest`` (+ presets) - the project tools;
* ``CodeClone``        repositories cloned into quarantine (README + licence terms -> agreement -> ClamAV -> import);
* ``CodeGithubRepo``   repositories this app created or pushed (read-only once pushed).

``project_id`` columns point at ``projects.id`` (shared table) without a foreign key: deleting a project keeps
its history until the startup cleanup removes orphans.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin

__all__ = ["CodeBugHunt", "CodeChangeSet", "CodeClone", "CodeGithubRepo", "CodeLoadTest", "CodeLoadTestPreset",
           "CodeRun", "CodeTaskEvent", "CodeVersion", "CodeVulnScan"]


class CodeVersion(Base):
    __tablename__ = "code_versions"
    __table_args__ = (UniqueConstraint("project_id", "version_no"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    version_no: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(200), default="")
    author: Mapped[str] = mapped_column(String(16), default="user")  # user | ai | system
    task_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    # {"relative/path": [sha256, size]} - paths and hashes only, file bytes live in the blob store.
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    skipped: Mapped[list[str]] = mapped_column(JSON, default=list)  # too big / unreadable (not restorable)
    manifest_hash: Mapped[str] = mapped_column(String(64))
    prev_hash: Mapped[str] = mapped_column(String(64))
    chain_hash: Mapped[str] = mapped_column(String(64))
    # ISO-8601 UTC stamp used in the chain hash (a DateTime column may lose the zone on some databases).
    stamp: Mapped[str] = mapped_column(String(40))
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    total_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    verify_ok: Mapped[bool | None] = mapped_column(Boolean, default=None)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class CodeChangeSet(TimestampMixin, Base):
    __tablename__ = "code_change_sets"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(Integer, index=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    step: Mapped[int] = mapped_column(Integer, default=1)
    # proposed | applying | applied | declined | stopped | expired | stale | failed
    status: Mapped[str] = mapped_column(String(16), default="proposed", index=True)
    files: Mapped[list[dict[str, Any]]] = mapped_column(EncryptedJSON("code_change_sets.files"), default=list)
    deletes: Mapped[list[str]] = mapped_column(JSON, default=list)
    commands: Mapped[list[str]] = mapped_column(JSON, default=list)
    diff: Mapped[str] = mapped_column(EncryptedText("code_change_sets.diff"), default="")
    # parse problems, library-gate verdicts, notes shown in the permission dialog
    checks: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # sha256 of every touched file when the diff was made (None = did not exist): stale-preview protection
    base_hashes: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    selected: Mapped[list[str] | None] = mapped_column(JSON, default=None)  # partial approval (paths)
    approval_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    version_id: Mapped[int | None] = mapped_column(Integer, default=None)


class CodeTaskEvent(Base):
    __tablename__ = "code_task_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(Integer, index=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    # user | plan | gate | write | rejected | repair | proposal | approval | applied | version | run | fix |
    # design | memory | summary | error | info | stopped
    kind: Mapped[str] = mapped_column(String(24))
    title: Mapped[str] = mapped_column(String(300), default="")
    data: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON("code_task_events.data"), default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class CodeRun(Base):
    __tablename__ = "code_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    task_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    command: Mapped[str] = mapped_column(Text, default="")
    image: Mapped[str] = mapped_column(String(120), default="")
    source: Mapped[str] = mapped_column(String(16), default="editor")  # editor | task | tool | chat
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued|running|ok|failed|timeout|refused|error
    exit_code: Mapped[int | None] = mapped_column(Integer, default=None)
    output: Mapped[str] = mapped_column(EncryptedText("code_runs.output"), default="")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    job_id: Mapped[str | None] = mapped_column(String(36), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class CodeBugHunt(Base):
    __tablename__ = "code_bug_hunts"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued | running | done | failed
    folder: Mapped[str] = mapped_column(String(400), default="")  # "" = whole project
    use_llm: Mapped[bool] = mapped_column(Boolean, default=True)
    route: Mapped[str] = mapped_column(String(16), default="code")
    files_scanned: Mapped[int] = mapped_column(Integer, default=0)
    llm_files: Mapped[int] = mapped_column(Integer, default=0)
    llm_note: Mapped[str] = mapped_column(String(300), default="")
    findings: Mapped[list[dict[str, Any]]] = mapped_column(EncryptedJSON("code_bug_hunts.findings"), default=list)
    counts: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(String(500), default=None)
    job_id: Mapped[str | None] = mapped_column(String(36), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class CodeVulnScan(Base):
    __tablename__ = "code_vuln_scans"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued | running | done | failed
    manifests: Mapped[list[str]] = mapped_column(JSON, default=list)
    deps_count: Mapped[int] = mapped_column(Integer, default=0)
    findings: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    counts: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(String(500), default=None)
    job_id: Mapped[str | None] = mapped_column(String(36), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class CodeLoadTest(Base):
    __tablename__ = "code_load_tests"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    target: Mapped[str] = mapped_column(String(500))
    # {"users", "spawn_rate", "duration_s", "endpoints": [{"method", "path", "weight", "name", "body"}]}
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued|running|done|failed|stopped
    stats: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # aggregated totals
    endpoints: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)  # per-endpoint stats
    history: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)  # per-second points
    failures: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(String(500), default=None)
    job_id: Mapped[str | None] = mapped_column(String(36), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class CodeLoadTestPreset(TimestampMixin, Base):
    __tablename__ = "code_load_test_presets"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    name: Mapped[str] = mapped_column(String(120))
    target: Mapped[str] = mapped_column(String(500))
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class CodeClone(TimestampMixin, Base):
    __tablename__ = "code_clones"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(String(500))
    # queued | cloning | awaiting | scanning | imported | rejected | failed | cancelled
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    quarantine: Mapped[str] = mapped_column(String(600), default="")
    readme: Mapped[str] = mapped_column(EncryptedText("code_clones.readme"), default="")
    license_id: Mapped[str] = mapped_column(String(40), default="")
    license_name: Mapped[str] = mapped_column(String(120), default="")
    license_text: Mapped[str] = mapped_column(EncryptedText("code_clones.license_text"), default="")
    terms: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    plain: Mapped[str] = mapped_column(Text, default="")  # plain-language explanation (AI, on request)
    agreed: Mapped[list[str]] = mapped_column(JSON, default=list)
    files: Mapped[int] = mapped_column(Integer, default=0)
    bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    infected: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    project_id: Mapped[int | None] = mapped_column(Integer, default=None)
    error: Mapped[str | None] = mapped_column(String(500), default=None)
    job_id: Mapped[str | None] = mapped_column(String(36), default=None)


class CodeGithubRepo(TimestampMixin, Base):
    __tablename__ = "code_github_repos"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    full_name: Mapped[str] = mapped_column(String(200), index=True)
    html_url: Mapped[str] = mapped_column(String(400), default="")
    private: Mapped[bool] = mapped_column(Boolean, default=True)
    default_branch: Mapped[str] = mapped_column(String(100), default="main")
    last_commit: Mapped[str] = mapped_column(String(64), default="")
    last_push_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
