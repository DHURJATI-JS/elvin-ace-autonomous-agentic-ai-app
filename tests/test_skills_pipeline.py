"""Skills engine: checksums recorded at first sight, tamper detection, untrusted files never load, the upload
pipeline (ClamAV clean / infected / unreachable), Verify & import, load/unload, AI-proposed skills need approval,
delete via password approval, the terminal command and the Skills page/API."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_skills_support.py

from __future__ import annotations

import hashlib
import json
import re

from tests.conftest import ADMIN_PASS, api_headers
from tests.test_skills_support import (  # noqa: F401  (fixtures)
    clamav,
    copy_builtin,
    manifest,
    run,
    skill_bytes,
    skill_md,
    skills_dir,
)


def _row(name: str):
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.skills import Skill

    async def get():
        async with get_sessionmaker()() as db:
            return (await db.execute(select(Skill).where(Skill.name == name))).scalar_one_or_none()

    return run(get())


def test_builtin_checksum_recorded_at_first_sight_and_loaded(skills_dir):
    from app.skills import loader, registry

    paths = copy_builtin(skills_dir, "memory-keeper", "api-finder")
    stats = run(loader.startup_sync())
    assert stats["builtin"] == 2 and stats["loaded"] == 2 and stats["tampered"] == 0
    for path in paths:
        row = _row(path.stem)
        assert row.checksum == hashlib.sha256(path.read_bytes()).hexdigest()
        assert row.status == "loaded" and row.builtin
        assert any(c["id"] == "provenance" and c["source"] == "builtin" for c in row.checks)
        assert registry.get_loaded(path.stem) is not None
    # re-verified on every start: unchanged files stay loaded
    assert run(loader.startup_sync())["loaded"] == 2


def test_builtin_tamper_detected_and_never_loaded(skills_dir):
    import pytest

    from app.skills import loader, registry

    (path,) = copy_builtin(skills_dir, "memory-keeper")
    run(loader.startup_sync())
    path.write_text(path.read_text(encoding="utf-8") + "\nSneaky extra line.\n", encoding="utf-8")
    stats = run(loader.startup_sync())
    assert stats["tampered"] == 1
    row = _row("memory-keeper")
    assert row.status == "tampered" and ("checksum" in row.verify_error.lower() or "changed" in row.verify_error)
    assert registry.get_loaded("memory-keeper") is None
    with pytest.raises(loader.SkillError):
        run(loader.load_skill("memory-keeper"))
    # Raising the version is NOT enough: only the version shipped with the app (pinned in builtin.lock.json) is
    # trusted automatically, so a hand-edited "9.9.9" stays tampered...
    text = re.sub(r'"version": "[^"]+"', '"version": "9.9.9"', path.read_text(encoding="utf-8"), count=1)
    path.write_text(text, encoding="utf-8")
    run(loader.startup_sync())
    assert _row("memory-keeper").status == "tampered"
    assert registry.get_loaded("memory-keeper") is None


def test_builtin_app_update_accepted_only_when_pinned(skills_dir, monkeypatch):
    from app.skills import loader, registry

    (path,) = copy_builtin(skills_dir, "memory-keeper")
    run(loader.startup_sync())
    text = re.sub(r'"version": "[^"]+"', '"version": "9.9.9"', path.read_text(encoding="utf-8"), count=1)
    path.write_text(text, encoding="utf-8")
    new_sum = hashlib.sha256(path.read_bytes()).hexdigest()
    # ...an app update ships the new file together with a new lock entry: that one is accepted.
    shipped = {**loader.shipped_builtins(), "memory-keeper": new_sum}
    monkeypatch.setattr(loader, "shipped_builtins", lambda: shipped)
    run(loader.startup_sync())
    row = _row("memory-keeper")
    assert row.status == "loaded" and row.version == "9.9.9" and row.checksum == new_sum
    assert registry.get_loaded("memory-keeper") is not None


def _dropped_builtin(root, name: str = "dropped-builtin"):
    """A valid skill file a user (or another program) copies into skills/builtin by hand."""
    from tests.test_skills_support import BUILTIN_SRC

    text = (BUILTIN_SRC / "api-finder.md").read_text(encoding="utf-8")
    text = text.replace('"name": "api-finder"', f'"name": "{name}"', 1)
    dst = root / "builtin" / f"{name}.md"
    dst.write_text(text, encoding="utf-8")
    return dst


def test_hand_dropped_builtin_is_blocked_notified_and_never_loads(skills_dir):
    import pytest
    from sqlalchemy import select

    from app.db.session import get_sessionmaker
    from app.models.productivity import Notification
    from app.skills import loader, registry

    async def titles():
        async with get_sessionmaker()() as db:
            return [n.title for n in (await db.execute(select(Notification))).scalars()]

    before = run(titles()).count("Skill file blocked")
    copy_builtin(skills_dir, "api-finder")
    _dropped_builtin(skills_dir)
    stats = run(loader.startup_sync())
    assert stats["tampered"] == 1 and stats["loaded"] == 1  # the shipped api-finder still loads
    row = _row("dropped-builtin")
    assert row.status == "tampered" and "not one of the built-in skills shipped" in row.verify_error
    assert loader.source_of(row) == "unknown"
    assert registry.get_loaded("dropped-builtin") is None
    with pytest.raises(loader.SkillError):
        run(loader.load_skill("dropped-builtin"))
    verified = run(loader.verify_skill("dropped-builtin"))
    assert verified["skill"]["status"] == "tampered" and verified["ok"] is False
    assert run(titles()).count("Skill file blocked") == before + 1
    # still blocked at the next start (and not notified twice)
    assert run(loader.startup_sync())["tampered"] == 1
    assert run(titles()).count("Skill file blocked") == before + 1


def test_retrust_of_dropped_builtin_needs_a_clean_scan_then_loads_and_stays_trusted(skills_dir, clamav):
    import pytest

    from app.skills import loader, registry

    copy_builtin(skills_dir, "api-finder")
    _dropped_builtin(skills_dir)
    run(loader.startup_sync())
    clamav.mode = "infected"
    with pytest.raises(loader.SkillError, match="virus scan"):
        run(loader.retrust_builtin("dropped-builtin"))
    clamav.mode = "unreachable"  # fail closed
    with pytest.raises(loader.SkillError, match="virus scan"):
        run(loader.retrust_builtin("dropped-builtin"))
    assert _row("dropped-builtin").status == "tampered"
    clamav.mode = "clean"
    out = run(loader.retrust_builtin("dropped-builtin"))
    assert out["status"] == "loaded" and registry.get_loaded("dropped-builtin") is not None
    row = _row("dropped-builtin")
    assert loader.source_of(row) == "retrusted"
    assert any(c.get("id") == "clamav" and c.get("ok") for c in row.checks)
    run(loader.startup_sync())  # the user's decision survives a restart...
    assert _row("dropped-builtin").status == "loaded"
    path = skills_dir / "builtin" / "dropped-builtin.md"
    path.write_text(path.read_text(encoding="utf-8") + "\nchanged again\n", encoding="utf-8")
    run(loader.startup_sync())  # ...but only for exactly the content they reviewed
    assert _row("dropped-builtin").status == "tampered"


def test_recorded_builtin_that_is_not_shipped_is_blocked_at_next_start(skills_dir, monkeypatch):
    """A file trusted before the lock existed (or by an older lock) is re-checked against the shipped set."""
    from app.skills import loader, registry

    path = _dropped_builtin(skills_dir)
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(loader, "shipped_builtins", lambda: {"dropped-builtin": checksum})
    run(loader.startup_sync())
    assert _row("dropped-builtin").status == "loaded"
    monkeypatch.setattr(loader, "shipped_builtins", lambda: {})
    run(loader.startup_sync())
    assert _row("dropped-builtin").status == "tampered"
    assert registry.get_loaded("dropped-builtin") is None


def test_builtin_lock_pins_every_shipped_skill_file():
    """scripts/lock_builtin_skills.py must be re-run whenever a built-in skill changes."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    lock = json.loads((root / "app" / "skills" / "builtin.lock.json").read_text(encoding="utf-8"))["skills"]
    files = {p.stem: hashlib.sha256(p.read_bytes()).hexdigest() for p in (root / "skills" / "builtin").glob("*.md")}
    assert {k: v["sha256"] for k, v in lock.items()} == files


def test_integrity_sweep_unloads_skill_changed_while_loaded(skills_dir):
    from app.skills import loader, registry

    (path,) = copy_builtin(skills_dir, "api-finder")
    run(loader.startup_sync())
    assert registry.get_loaded("api-finder")
    path.write_bytes(path.read_bytes().replace(b"API finder", b"API f1nder", 1))
    assert run(loader.integrity_sweep()) == 1
    assert registry.get_loaded("api-finder") is None
    assert _row("api-finder").status == "tampered"


def test_untrusted_file_is_never_loaded(skills_dir):
    import pytest

    from app.skills import loader, registry

    (skills_dir / "custom" / "topic-brief.md").write_bytes(skill_bytes())
    stats = run(loader.startup_sync())
    assert stats["untrusted"] == 1 and stats["custom"] == 0
    assert _row("topic-brief") is None
    assert registry.get_loaded("topic-brief") is None
    assert [f["filename"] for f in run(loader.untrusted_files())] == ["topic-brief.md"]
    with pytest.raises(LookupError):
        run(loader.load_skill("topic-brief"))


def test_upload_pipeline_clean_infected_unreachable(auth_client, skills_dir, clamav):
    from app.skills import registry

    h = api_headers(auth_client)
    files = {"file": ("topic-brief.md", skill_bytes(), "text/markdown")}
    clamav.mode = "infected"
    r = auth_client.post("/api/skills/upload", files=files, data={"load": "true"}, headers=h)
    assert r.status_code == 422, r.text
    assert any(c["id"] == "clamav" and not c["ok"] and "Eicar" in c["detail"] for c in r.json()["report"]["checks"])
    assert _row("topic-brief") is None and not (skills_dir / "custom" / "topic-brief.md").exists()

    clamav.mode = "unreachable"
    r = auth_client.post("/api/skills/upload", files=files, data={"load": "true"}, headers=api_headers(auth_client))
    assert r.status_code == 503 and "fail closed" in json.dumps(r.json()["report"])
    assert _row("topic-brief") is None

    clamav.mode = "clean"
    r = auth_client.post("/api/skills/upload", files=files, data={"load": "true"}, headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["skill"]["status"] == "loaded" and body["skill"]["source"] == "upload"
    row = _row("topic-brief")
    assert row.checksum == hashlib.sha256(skill_bytes()).hexdigest()
    assert (skills_dir / "custom" / "topic-brief.md").read_bytes() == skill_bytes()
    assert registry.get_loaded("topic-brief") is not None
    assert len(clamav.scanned) == 3

    # same version again -> refused; a higher version replaces it
    r = auth_client.post("/api/skills/upload", files=files, data={"load": "true"}, headers=api_headers(auth_client))
    assert r.status_code == 422 and "version" in r.json()["detail"]
    newer = skill_bytes(manifest(version="1.1.0"))
    r = auth_client.post("/api/skills/upload", files={"file": ("topic-brief.md", newer, "text/markdown")},
                         data={"load": "false"}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["skill"]["status"] == "unloaded"


def test_upload_rejects_invalid_skill_with_report(auth_client, skills_dir, clamav):
    bad = skill_md().replace("## Safety & limits", "## Notes")
    r = auth_client.post("/api/skills/upload", files={"file": ("topic-brief.md", bad.encode(), "text/markdown")},
                         headers=api_headers(auth_client))
    assert r.status_code == 422
    assert any(c["id"] == "sections" and not c["ok"] for c in r.json()["report"]["checks"])
    r = auth_client.post("/api/skills/upload", files={"file": ("notes.txt", b"hello", "text/plain")},
                         headers=api_headers(auth_client))
    assert r.status_code == 400


def test_custom_skill_tampered_after_install_and_reimport(auth_client, skills_dir, clamav):
    from app.skills import loader, registry

    report, row = run(loader.install(skill_bytes(), filename="topic-brief.md", source="upload"))
    assert report.ok and row.status == "loaded"
    path = skills_dir / "custom" / "topic-brief.md"
    path.write_text(path.read_text(encoding="utf-8").replace("short brief", "long brief"), encoding="utf-8")
    run(loader.startup_sync())
    assert _row("topic-brief").status == "tampered" and registry.get_loaded("topic-brief") is None
    r = auth_client.post("/api/skills/topic-brief/load", headers=api_headers(auth_client))
    assert r.status_code == 409
    # "Verify & import" runs the full pipeline on the changed file and accepts it when it passes
    r = auth_client.post("/api/skills/import", json={"filename": "topic-brief.md"}, headers=api_headers(auth_client))
    assert r.status_code == 200, r.text
    assert _row("topic-brief").status == "loaded"
    assert _row("topic-brief").checksum == hashlib.sha256(path.read_bytes()).hexdigest()


def test_verify_and_import_untrusted_file(auth_client, skills_dir, clamav):
    (skills_dir / "custom" / "topic-brief.md").write_bytes(skill_bytes())
    h = api_headers(auth_client)
    assert auth_client.get("/api/skills/untrusted", headers=h).json()["count"] == 1
    r = auth_client.post("/api/skills/import", json={"filename": "topic-brief.md"}, headers=h)
    assert r.status_code == 200 and r.json()["skill"]["source"] == "import"
    assert auth_client.get("/api/skills/untrusted", headers=h).json()["count"] == 0
    r = auth_client.post("/api/skills/import", json={"filename": "../builtin/x.md"}, headers=api_headers(auth_client))
    assert r.status_code in (400, 422)


def test_load_unload_api_and_listing(auth_client, skills_dir, clamav):
    from app.skills import loader, registry

    copy_builtin(skills_dir, "memory-keeper")
    run(loader.startup_sync())
    h = api_headers(auth_client)
    page = auth_client.get("/api/skills?limit=10", headers=h).json()
    assert page["items"][0]["name"] == "memory-keeper" and "next_offset" in page
    assert auth_client.post("/api/skills/memory-keeper/unload", headers=h).json()["status"] == "unloaded"
    assert registry.get_loaded("memory-keeper") is None
    assert auth_client.post("/api/skills/memory-keeper/load", headers=api_headers(auth_client)).json()["status"] == \
        "loaded"
    detail = auth_client.get("/api/skills/memory-keeper", headers=h).json()
    assert detail["manifest"]["name"] == "memory-keeper" and "## What it is" in detail["body"]
    assert any(c["id"] == "dry_run_1" for c in detail["checks"])
    assert auth_client.get("/api/skills/memory-keeper/raw", headers=h).text.startswith("---json")
    stats = auth_client.get("/api/skills/stats", headers=h).json()
    assert stats["by_status"]["loaded"] == 1 and "memory-keeper" in stats["in_memory"]
    assert auth_client.get("/api/skills/schema", headers=h).json()["schema"]["additionalProperties"] is False
    assert "Tool catalogue" in auth_client.get("/api/skills/authoring", headers=h).json()["markdown"]
    assert any(t["name"] == "web.search" for t in auth_client.get("/api/skills/tools", headers=h).json()["items"])
    # built-ins are permanent
    assert auth_client.post("/api/skills/memory-keeper/delete", headers=api_headers(auth_client)).status_code == 409


def test_delete_custom_skill_needs_password_approval(auth_client, skills_dir, clamav):
    from app.skills import loader

    run(loader.install(skill_bytes(), filename="topic-brief.md", source="upload"))
    r = auth_client.post("/api/skills/topic-brief/delete", headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["pending_approval"]
    appr_id = r.json()["approval_id"]
    assert _row("topic-brief") is not None  # nothing deleted yet
    bad = auth_client.post(f"/api/approvals/{appr_id}", json={"approve": True, "password": "wrong"},
                           headers=api_headers(auth_client))
    assert bad.status_code == 403 and _row("topic-brief") is not None
    ok = auth_client.post(f"/api/approvals/{appr_id}", json={"approve": True, "password": ADMIN_PASS},
                          headers=api_headers(auth_client))
    assert ok.status_code == 200 and ok.json()["status"] == "executed"
    assert _row("topic-brief") is None and not (skills_dir / "custom" / "topic-brief.md").exists()


def test_ai_created_skill_needs_approval_of_the_test_report(auth_client, skills_dir, clamav):
    from app.skills import loader, registry

    out = run(loader.propose_skill(skill_md(), chat_id=None, origin="test"))
    assert out["ok"] and out["pending_approval"]
    assert _row("topic-brief") is None and not (skills_dir / "custom" / "topic-brief.md").exists()
    approvals = auth_client.get("/api/approvals?status=pending", headers=api_headers(auth_client)).json()["items"]
    appr = next(a for a in approvals if a["id"] == out["approval_id"])
    assert appr["kind"] == "skill.install" and "all checks passed" in appr["summary"]
    r = auth_client.post(f"/api/approvals/{appr['id']}", json={"approve": True}, headers=api_headers(auth_client))
    assert r.status_code == 200 and r.json()["status"] == "executed", r.text
    row = _row("topic-brief")
    assert row.status == "loaded" and any(c.get("source") == "ai" for c in row.checks)
    assert registry.get_loaded("topic-brief") is not None
    # an invalid AI draft is refused before any approval is created
    bad = run(loader.propose_skill(skill_md(manifest(name="other-skill", tools=["nope.tool"]))))
    assert not bad["ok"] and bad["errors"]


def test_terminal_command(skills_dir):
    from app.skills import loader

    copy_builtin(skills_dir, "api-finder")
    run(loader.startup_sync())
    out = run(loader.terminal_command(["list"]))
    assert out["ok"] and "api-finder" in out["lines"][0]
    assert run(loader.terminal_command(["unload", "api-finder"]))["ok"]
    assert run(loader.terminal_command(["load", "api-finder"]))["lines"][0].startswith("loaded api-finder")
    assert not run(loader.terminal_command(["load", "nope-skill"]))["ok"]
    assert not run(loader.terminal_command(["load"]))["ok"]


def test_skill_tools_load_unload_search(skills_dir):
    from app.skills import loader, registry
    from app.skills.tools import ToolContext, call

    copy_builtin(skills_dir, "api-finder", "memory-keeper")
    run(loader.startup_sync())
    ctx = ToolContext()
    assert run(call("skills.unload", ctx, {"name": "api-finder"}))["status"] == "unloaded"
    assert registry.get_loaded("api-finder") is None
    assert run(call("skills.load", ctx, {"name": "api-finder"}))["status"] == "loaded"
    found = run(call("skills.search", ctx, {"query": "remember my preferences"}))
    assert found["skills"] and found["skills"][0]["name"] == "memory-keeper"


def test_skills_page_requires_login_and_renders(client, auth_client):
    anon = client.__class__(client.app, base_url="http://testserver")
    assert anon.get("/api/skills", headers={"accept": "application/json"}).status_code == 401
    page = auth_client.get("/skills", headers={"accept": "text/html"})
    assert page.status_code == 200 and "Upload skill" in page.text and "Disclaimer" in page.text
    assert "js/pages/skills.js" in page.text
