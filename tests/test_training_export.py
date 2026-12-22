"""Training data export + startup importer (app/services/training_data.py, scripts/export_training_data.py).

Every test builds its own SQLite databases in tmp_path (never the suite's shared database, never a real one):
the export must keep personal kinds out, scrub PII, be deterministic, and the importer must round-trip what the
export wrote without overriding what the user changed. The PostgreSQL round trip runs only when TEST_DATABASE_URL
names an empty scratch database (``pytest -m postgres``)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Personal-looking fixtures are assembled at run time: this file itself must pass scripts/check_publish_safe.py.
AT = "@"
MAIL = "priya.raman" + AT + "gmail.com"
BOSS_MAIL = "boss.person" + AT + "company.com"
PHONE = "+1 415 " + "867 5309"
PHONE_DASHED = "415-867" + "-5309"
PHONE_UK = "+44 7911 " + "123456"
USER = "jdoe"
HOST = "WS-" + "JDOE-42"
HOME_FILE = "C:" + "\\Users\\" + USER + "\\Documents\\codes.txt"
PERSONAL_TEXTS = ("pizza", "migraine", "Anna", "SMTP auth failed", "Zephyrine", "my-secret-plan", "415 867",
                  "867-5309", "7911 123456", MAIL, BOSS_MAIL, "192.168.1.44", USER)
ARTICLE = ("Scammers are sending text messages claiming that you owe unpaid road tolls and urging you to pay right "
           "away at a link. The link leads to a fake payment page. Do not click it; check the toll agency's site.")
PARCEL_ARTICLE = ("Criminals send texts that say a parcel is waiting and a small redelivery fee is due; the page "
                  "they link to collects card details.")


def run(coro: Any) -> Any:
    return asyncio.run(coro)


async def _engine(path: Path) -> tuple[Any, Any]:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db.init_db import create_all
    from app.db.session import build_engine

    engine = build_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
    await create_all(engine)
    return engine, async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


async def _seed(factory: Any, skills_root: Path) -> None:
    """A database like a real install's: learned knowledge of every provenance, personal memories, a correction,
    contacts, task patterns, feed articles and custom skills."""
    from app.models.insights import NewsItem
    from app.models.memory import KnowledgeItem, Memory, TaskPattern
    from app.models.productivity import Contact
    from app.models.skills import Skill
    from app.services import knowledge

    seed = knowledge.SEEDS[0]
    skill_md = ("---json\n{\"name\": \"auto-weekly-report\"}\n---\n# Weekly report\n\nSend it to "
                f"{BOSS_MAIL} every Friday.\r\n")
    (skills_root / "custom").mkdir(parents=True, exist_ok=True)
    (skills_root / "custom" / "auto-weekly-report.md").write_bytes(skill_md.encode())
    (skills_root / "custom" / "auto-changed.md").write_bytes(b"changed after it was verified")
    async with factory() as db:
        db.add(Contact(name="Priya Raman", email=MAIL, phone=PHONE))
        db.add(Contact(name="Mum"))
        db.add(NewsItem(category="scam", feed="FTC", title="Toll text scams", url="https://consumer.ftc.gov/toll",
                        summary=ARTICLE))
        db.add_all([
            KnowledgeItem(domain="scam", title="QR code parking scam", skill="scam-guard", severity="high",
                          description="Fake QR stickers on parking meters send drivers to a payment phishing site "
                                      "that steals card details.",
                          indicators={"phrases": ["Scan to pay parking"], "signals": ["QR sticker over the real one"],
                                      "channels": ["street"], "extracted_by": "ai"},
                          source_kind="trusted_feed", trust=0.8, status="active",
                          source_ref="https://consumer.ftc.gov/qr?utm_source=x#top https://www.ncsc.gov.uk/qr"),
            KnowledgeItem(domain="scam", title="Toll road text scam", description=ARTICLE[:180],
                          indicators={"phrases": ["owe unpaid road tolls"], "signals": ["toll", "urgency pressure"],
                                      "extracted_by": "rules"},
                          source_kind="trusted_feed", source_ref="https://consumer.ftc.gov/toll", trust=0.6,
                          status="active"),
            KnowledgeItem(domain="scam", title="Unpaid toll reminder", description=ARTICLE,
                          indicators={"phrases": ["pay right away"]}, source_kind="trusted_feed",
                          source_ref="https://consumer.ftc.gov/toll", trust=0.75, status="active"),
            # rule-extracted long ago: the article was pruned, the "extracted_by" marker never stored (learn()
            # keeps only the standard indicator keys) - the rule extractor's trust 0.6 still gives it away
            KnowledgeItem(domain="phishing", title="Fake parcel fee text", description=PARCEL_ARTICLE,
                          indicators={"phrases": ["small redelivery fee"], "signals": ["parcel", "fee"]},
                          source_kind="trusted_feed", source_ref="https://www.ncsc.gov.uk/parcel", trust=0.6,
                          status="active"),
            KnowledgeItem(domain="manipulation", title="Fake refund call from Priya", severity="high",
                          description=f"Someone called from {PHONE} pretending to be Priya Raman from my bank, "
                                      f"asked me to e-mail {MAIL} and to save my codes in {HOME_FILE} on "
                                      "192.168.1.44.",
                          indicators={"phrases": ["refund code"], "examples": ["Priya here, send the code"],
                                      "patterns": [r"\brefund\s+code\b", r"priya\.raman"]},
                          source_kind="user", trust=0.8, status="active"),
            KnowledgeItem(domain="site-flow", title="GitHub: upload a folder", skill="github-repo-upload",
                          description="Open the new repository, choose 'uploading an existing file', drop the folder "
                                      "and commit.", indicators={"steps": ["Open the repository", "Commit"]},
                          source_kind="ai", source_ref="https://docs.github.com/en/upload", trust=0.6,
                          status="active", severity="low"),
            KnowledgeItem(domain="scam", title="Shipped earlier", description="A technique from an earlier import.",
                          indicators={"phrases": ["earlier phrase"]}, source_kind="builtin",
                          source_ref="Elvin Ace training data", trust=0.9, status="active"),
            KnowledgeItem(domain="scam", title="Unreviewed AI guess", description="Something the AI inferred once.",
                          indicators={}, source_kind="ai", trust=0.4, status="pending"),
            KnowledgeItem(domain="scam", title="Rejected idea", description="The user switched this one off.",
                          indicators={}, source_kind="user", trust=0.8, status="rejected"),
            KnowledgeItem(domain=seed["domain"], title=seed["title"], description=seed["description"],
                          indicators={"phrases": seed["phrases"]}, source_kind="builtin", trust=0.9,
                          status="active"),
            KnowledgeItem(domain="devices", title="Gaming PC has Spotify", description="The user's Gaming PC runs "
                          "Spotify from the desktop.", indicators={}, source_kind="ai", trust=0.9, status="active"),
            Memory(kind="like", content="Likes: pizza"),
            Memory(kind="health", content="Health: migraine", meta={"condition": "migraine"}),
            Memory(kind="relationship", content="Relationship: sister: Anna"),
            Memory(kind="fact", content="Fact: my-secret-plan"),
            Memory(kind="error", content=f"tool:mail.send: SMTP auth failed for {MAIL}",
                   meta={"where": "tool:mail.send", "error": "SMTP auth failed"}, source="system"),
            Memory(kind="error", source="correction",
                   content="When the user asked “What's Priya's number?” ...",
                   meta={"where": "user_correction", "question": "What's Priya's number?",
                         "reply": f"It's {PHONE_DASHED}.",
                         "correction": f"No, it's {PHONE_UK} - and her mail is {MAIL}"}),
            TaskPattern(signature="project codename", example="what is my Zephyrine codename", count=3),
            Skill(name="auto-weekly-report", version="1.0.0", title="Weekly report", category="productivity",
                  builtin=False, path="custom/auto-weekly-report.md", status="unloaded",
                  checksum=hashlib.sha256(skill_md.encode()).hexdigest(), manifest={"tools": ["todo.list"]}),
            Skill(name="auto-changed", version="1.0.0", title="Changed on disk", category="productivity",
                  builtin=False, path="custom/auto-changed.md", status="loaded", checksum="0" * 64,
                  manifest={"tools": []}),
            Skill(name="auto-pending", version="1.0.0", title="Waiting for approval", category="productivity",
                  builtin=False, path="custom/auto-pending.md", status="pending", checksum="0" * 64),
        ])
        await db.commit()


@pytest.fixture
def skills_root(tmp_path, monkeypatch) -> Path:
    from app.skills import loader

    root = tmp_path / "skills"
    root.mkdir()
    monkeypatch.setattr(loader, "skills_root", lambda: root)
    return root


def _files(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def _export(tmp_path: Path, skills_root: Path, out: Path, **kwargs: Any) -> Any:
    from app.services.training_data import export_training

    async def main() -> Any:
        engine, factory = await _engine(tmp_path / "source.db")
        try:
            from sqlalchemy import func, select

            from app.models.memory import KnowledgeItem

            async with factory() as db:
                empty = not (await db.execute(select(func.count()).select_from(KnowledgeItem))).scalar_one()
            if empty:
                await _seed(factory, skills_root)
            kwargs.setdefault("origin", tmp_path / "source-origin.json")  # the source install's data/ marker
            return await export_training(out, session_factory=factory, **kwargs)
        finally:
            await engine.dispose()

    return run(main())


def test_export_keeps_personal_kinds_out_and_scrubs_pii(tmp_path, skills_root):
    out = tmp_path / "training"
    result = _export(tmp_path, skills_root, out)
    files = _files(out)
    assert sorted(files) == ["knowledge.json", "skills.json", "skills/auto-weekly-report.md", "soak_cases.json"]
    blob = b"\n".join(files.values()).decode("utf-8")
    for personal in PERSONAL_TEXTS:
        assert personal not in blob, personal
    assert "C:\\\\Users" not in blob and "Priya" not in blob

    data = json.loads(files["knowledge.json"])
    assert data["format"] == "elvin-ace-training/knowledge" and data["version"] == 1
    by_title = {i["title"]: i for i in data["items"]}
    # reviewed items only; built-in seeds stay in code; pending / rejected / device facts never leave
    assert set(by_title) == {"QR code parking scam", "Toll road text scam", "Unpaid toll reminder",
                             "Fake refund call from [name]", "GitHub: upload a folder", "Shipped earlier",
                             "Fake parcel fee text"}
    qr = by_title["QR code parking scam"]
    assert qr["provenance"] == {"origin": "trusted_feed", "trust": 0.8,
                                "sources": ["https://consumer.ftc.gov/qr", "https://www.ncsc.gov.uk/qr"]}
    assert sorted(qr["indicators"]) == ["examples", "patterns", "phrases", "signals", "steps"]
    assert qr["indicators"]["phrases"] == ["scan to pay parking"] and qr["skill"] == "scam-guard"
    assert qr["id"].startswith("kn-") and len(qr["id"]) == 15
    # third-party article text is never copied: rule-extracted and near-copies get our own description
    for title in ("Toll road text scam", "Unpaid toll reminder"):
        item = by_title[title]
        assert ARTICLE[:60] not in item["description"] and "consumer.ftc.gov" in item["description"]
        assert item["indicators"]["phrases"] == [] and item["provenance"]["sources"] == ["https://consumer.ftc.gov/toll"]
    assert "unpaid road tolls" not in blob
    parcel = by_title["Fake parcel fee text"]  # article pruned: the rule extractor's low trust decides
    assert PARCEL_ARTICLE[:40] not in blob and "www.ncsc.gov.uk" in parcel["description"]
    assert parcel["indicators"]["phrases"] == [] and parcel["indicators"]["signals"] == ["parcel", "fee"]
    refund = by_title["Fake refund call from [name]"]
    assert refund["provenance"] == {"origin": "curated", "sources": [], "trust": 0.8}
    for token in ("[phone]", "[email]", "[path]", "[ip]", "[name]"):
        assert token in refund["description"], token
    assert refund["indicators"]["patterns"] == [r"\brefund\s+code\b"]  # the pattern naming a contact is dropped
    assert by_title["GitHub: upload a folder"]["provenance"]["sources"] == ["https://docs.github.com/en/upload"]
    assert by_title["GitHub: upload a folder"]["indicators"]["steps"] == ["Open the repository", "Commit"]

    skills = json.loads(files["skills.json"])
    assert [s["name"] for s in skills["items"]] == ["auto-weekly-report"]
    md = files["skills/auto-weekly-report.md"].decode()
    assert "[email]" in md and "\r" not in md and skills["items"][0]["sha256"] == hashlib.sha256(
        md.encode()).hexdigest()
    assert "corrections.json" not in files  # the user's corrections only with include_corrections
    assert "lessons.json" not in files and "playbook.json" not in files  # no training run in this database

    report = result.report()
    for item in data["items"]:
        assert item["id"] in report
    assert "user-correction lessons (export with --include-corrections): 1" in report
    assert "system/tool error lessons (runtime diagnostics): 1" in report
    assert "memories: Likes (personal): 1" in report and "task patterns (the user's own repeated requests): 1" in report
    assert "file changed since it was verified" in report
    for personal in PERSONAL_TEXTS:
        assert personal not in report, personal


def test_export_is_deterministic_and_idempotent(tmp_path, skills_root):
    first = tmp_path / "a"
    second = tmp_path / "b"
    _export(tmp_path, skills_root, first, include_corrections=True)
    again = _export(tmp_path, skills_root, first, include_corrections=True)
    assert again.written == [] and again.removed == [] and len(again.unchanged) == 5
    _export(tmp_path, skills_root, second, include_corrections=True)
    assert _files(first) == _files(second)
    for name, data in _files(first).items():
        text = data.decode("utf-8")  # UTF-8 ...
        assert "\r" not in text and text.endswith("\n"), name  # ... LF, final newline
        assert not text.startswith("\ufeff")
    # dropping the flag removes the corrections file again (the folder always mirrors the last export)
    dropped = _export(tmp_path, skills_root, first)
    assert dropped.removed == ["corrections.json"] and not (first / "corrections.json").exists()


def test_corrections_only_with_the_flag_and_scrubbed(tmp_path, skills_root):
    out = tmp_path / "training"
    result = _export(tmp_path, skills_root, out, include_corrections=True)
    assert not (out / "lessons.json").exists()  # never mixed with the lessons of the training runs
    lessons = json.loads((out / "corrections.json").read_text(encoding="utf-8"))
    assert lessons["format"] == "elvin-ace-training/lessons"
    [item] = lessons["items"]
    assert item["kind"] == "user_correction" and item["id"].startswith("ls-")
    assert item["question"] == "What's [name]'s number?"
    assert "[phone]" in item["wrong_reply"] and "[phone]" in item["correction"] and "[email]" in item["correction"]
    text = (out / "corrections.json").read_text(encoding="utf-8")
    for personal in ("7911", "867", "gmail", "Priya", "SMTP"):
        assert personal not in text
    assert item["id"] in result.report() and "personal data removed" in result.report()


def test_importer_round_trips_and_is_idempotent(tmp_path, skills_root):
    from sqlalchemy import select

    from app.models.memory import KnowledgeItem, Memory
    from app.services import training_data as td
    from app.services.settings_store import get_setting

    exported = tmp_path / "exported"
    _export(tmp_path, skills_root, exported, include_corrections=True)

    async def main() -> None:
        engine, factory = await _engine(tmp_path / "fresh.db")
        try:
            stats = await td.import_training(exported, session_factory=factory, origin=False)
            assert stats["knowledge_added"] == 7 and stats["lessons_added"] == 1 and stats["knowledge_invalid"] == 0
            again = await td.import_training(exported, session_factory=factory, origin=False)
            assert again["knowledge_added"] == 0 and again["knowledge_unchanged"] == 7
            assert again["lessons_added"] == 0 and again["lessons_unchanged"] == 1
            async with factory() as db:
                rows = {r.title: r for r in (await db.execute(select(KnowledgeItem))).scalars()}
                assert len(rows) == 7 and all(r.status == "active" for r in rows.values())
                qr = rows["QR code parking scam"]
                assert qr.source_kind == "trusted_feed"
                assert qr.source_ref == "https://consumer.ftc.gov/qr https://www.ncsc.gov.uk/qr"
                curated = rows["Fake refund call from [name]"]
                assert curated.source_kind == "builtin" and curated.source_ref == td.CURATED_REF
                assert rows["GitHub: upload a folder"].source_ref == "https://docs.github.com/en/upload"
                ledger = await get_setting(db, td.LEDGER_KNOWLEDGE)
                assert len(ledger) == 7
                [lesson] = (await db.execute(select(Memory).where(Memory.kind == "error"))).scalars().all()
                assert lesson.source == "import" and lesson.meta["where"] == "user_correction"
                assert lesson.meta["training_id"].startswith("ls-") and "[phone]" in lesson.content
            # exporting the fresh install gives back exactly the files it was loaded from
            back = tmp_path / "back"
            await td.export_training(back, session_factory=factory, include_corrections=True,
                                     include_soak_cases=False)
            for name in ("knowledge.json", "corrections.json"):
                assert (back / name).read_bytes() == (exported / name).read_bytes(), name
        finally:
            await engine.dispose()

    run(main())


def test_the_exporting_install_never_loads_its_own_items_back(tmp_path, skills_root):
    """After "export, then restart", the source install must not get scrubbed duplicates of what it has: the item
    whose title held a contact's name ("... from [name]") and the user's own corrections stay single."""
    from sqlalchemy import select

    from app.models.memory import KnowledgeItem, Memory
    from app.services import training_data as td

    exported = tmp_path / "exported"
    marker = tmp_path / "source-origin.json"
    _export(tmp_path, skills_root, exported, include_corrections=True, origin=marker)
    ids = json.loads(marker.read_text(encoding="utf-8"))["ids"]
    assert len(ids) == 8 and all(i.startswith(("kn-", "ls-")) for i in ids)  # 7 knowledge items + 1 lesson

    async def main() -> None:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from app.db.session import build_engine

        engine = build_engine(f"sqlite+aiosqlite:///{(tmp_path / 'source.db').as_posix()}")
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        try:
            async with factory() as db:
                before = len((await db.execute(select(KnowledgeItem))).scalars().all())
            stats = await td.import_training(exported, session_factory=factory, origin=marker)
            assert stats["knowledge_added"] == 0 and stats["lessons_added"] == 0
            assert stats["knowledge_from_this_install"] == 7 and stats["lessons_from_this_install"] == 1
            async with factory() as db:
                titles = [r.title for r in (await db.execute(select(KnowledgeItem))).scalars()]
                assert len(titles) == before and "Fake refund call from [name]" not in titles
                lessons = (await db.execute(select(Memory).where(Memory.source == "import"))).scalars().all()
                assert lessons == []
        finally:
            await engine.dispose()

    run(main())


def test_importer_never_overrides_the_users_changes(tmp_path, skills_root):
    from sqlalchemy import select

    from app.models.memory import KnowledgeItem
    from app.services import training_data as td

    exported = tmp_path / "exported"
    _export(tmp_path, skills_root, exported)

    async def main() -> None:
        engine, factory = await _engine(tmp_path / "fresh.db")
        try:
            async with factory() as db:  # the user already knows one technique under the same title
                db.add(KnowledgeItem(domain="scam", title="QR code parking scam", description="My own words here.",
                                     indicators={}, source_kind="user", trust=0.8, status="active"))
                await db.commit()
            stats = await td.import_training(exported, session_factory=factory, origin=False)
            assert stats["knowledge_already_known"] == 1 and stats["knowledge_added"] == 6
            async with factory() as db:
                rows = {r.title: r for r in (await db.execute(select(KnowledgeItem))).scalars()}
                assert rows["QR code parking scam"].description == "My own words here."
                rows["Toll road text scam"].description = "Edited by the user on the Knowledge page."
                rows["Unpaid toll reminder"].status = "rejected"
                await db.delete(rows["Shipped earlier"])
                await db.commit()
            # a newer training file changes three items: only the untouched one may follow it
            data = json.loads((exported / "knowledge.json").read_text(encoding="utf-8"))
            for item in data["items"]:
                if item["title"] in ("Toll road text scam", "Unpaid toll reminder", "GitHub: upload a folder"):
                    item["description"] = "Updated in a newer version of the training data."
            (exported / "knowledge.json").write_text(json.dumps(data), encoding="utf-8")
            stats = await td.import_training(exported, session_factory=factory, origin=False)
            assert stats["knowledge_updated"] == 1 and stats["knowledge_added"] == 0
            assert stats["knowledge_kept_user_version"] == 3  # edited, rejected, deleted
            async with factory() as db:
                rows = {r.title: r for r in (await db.execute(select(KnowledgeItem))).scalars()}
                assert rows["Toll road text scam"].description == "Edited by the user on the Knowledge page."
                assert rows["Unpaid toll reminder"].status == "rejected"
                assert "Shipped earlier" not in rows  # a deleted item is not resurrected
                assert rows["GitHub: upload a folder"].description == "Updated in a newer version of the training data."
        finally:
            await engine.dispose()

    run(main())


def test_importer_validates_untrusted_training_files(tmp_path):
    from app.services import training_data as td

    good = {"id": "kn-1", "domain": "scam", "title": "Valid item", "description": "Long enough description.",
            "indicators": {"patterns": ["(a+)+$", r"\bok\b"], "phrases": ["Fine phrase"]}, "severity": "high",
            "provenance": {"origin": "curated", "sources": ["javascript:alert(1)", "https://x.example/a?b=1"],
                           "trust": 7}}
    state = td.stored_knowledge(good)
    assert state["indicators"]["patterns"] == [r"\bok\b"]  # ReDoS-prone pattern refused
    assert state["indicators"]["phrases"] == ["fine phrase"] and state["trust"] == 1.0
    assert state["source_ref"] == "https://x.example/a" and state["source_kind"] == "builtin"
    for bad in ({**good, "domain": "devices"}, {**good, "domain": "Not A Domain"}, {**good, "title": "x"},
                {**good, "provenance": {"origin": "user"}}, {**good, "description": "short"}):
        assert td.stored_knowledge(bad) is None
    (tmp_path / "knowledge.json").write_text(json.dumps({"format": "something-else", "items": []}),
                                             encoding="utf-8")
    with pytest.raises(ValueError):
        td._load_items(tmp_path / "knowledge.json", "knowledge")


def test_scrubber_keeps_placeholders_and_common_words():
    from app.services.training_data import Scrubber

    scrub = Scrubber(names=["Mum", "Priya Raman", "Bo"], username=USER, hostname=HOST)
    text = (f"Hi Mum, call 555-0142 or +1 (415) {PHONE_DASHED[4:]}; mail someone@example.com or priya{AT}gmail.com; "
            f"Priya said see C:\\Users\\{USER}\\x.txt and /home/{USER}/y on 10.0.0.7 or 127.0.0.1 from "
            f"{HOST}, key ghp_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3z5A" + ", url https://bob:pw@site.example/x")
    out = scrub(text)
    assert out.startswith("Hi Mum, call 555-0142 or [phone]; mail someone@example.com or [email];")
    assert "[name] said see [path] and [path] on [ip] or 127.0.0.1 from [host]" in out
    assert "[secret]" in out and "ghp_" not in out and "https://site.example/x" in out and "pw@" not in out
    assert scrub(out) == out  # scrubbing twice changes nothing (the round trip relies on it)


def test_soak_cases_export_is_portable(tmp_path):
    import importlib.util
    import sys

    from app.services.training_data import export_soak_cases

    data = export_soak_cases()
    spec = importlib.util.spec_from_file_location("_soak_cases_test", ROOT / "scripts" / "stress" / "soak_cases.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        expected = [c.id for c in module.catalogue()]
    finally:
        sys.modules.pop(spec.name, None)
    assert [c["id"] for c in data["cases"]] == expected
    assert data == export_soak_cases()  # deterministic
    text = json.dumps(data, ensure_ascii=False, sort_keys=True)
    assert "<function" not in text and " at 0x" not in text  # every check is described as data
    by_id = {c["id"]: c for c in data["cases"]}
    assert by_id["capital_australia"]["turns"][0]["checks"][0] == {
        "check": "has", "regex": [{"regex": "canberra", "flags": "is"}], "why": None}
    assert by_id["todo_plain"]["turns"][0]["checks"][0]["check"] == "created"
    custom = by_id["synonyms"]["turns"][0]["checks"][0]
    assert custom["check"] == "custom" and "fewer than three recognisable synonyms" in custom["strings"]


def test_startup_hook_is_registered_and_can_be_switched_off(monkeypatch):
    from app.services import startup
    from app.services import training_data as td

    assert td._import_on_startup in startup._STARTUP
    called = []

    async def fake_import(*args: Any, **kwargs: Any) -> dict[str, int]:
        called.append(1)
        return dict.fromkeys(("knowledge_added", "knowledge_updated", "lessons_added"), 0)

    monkeypatch.setattr(td, "import_training", fake_import)
    monkeypatch.setenv("TRAINING_IMPORT", "false")
    run(td._import_on_startup(None))
    assert called == []
    monkeypatch.setenv("TRAINING_IMPORT", "true")
    run(td._import_on_startup(None))
    assert called == [1]


def test_exported_training_folder_passes_the_publish_check(tmp_path, skills_root):
    import importlib.util
    import sys

    out = tmp_path / "repo" / "training"
    _export(tmp_path, skills_root, out, include_corrections=True)
    spec = importlib.util.spec_from_file_location("_publish_check", ROOT / "scripts" / "check_publish_safe.py")
    check = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = check
    try:
        spec.loader.exec_module(check)
        scanner = check.Scanner(tmp_path / "repo", identity=check.detect_identity(["Priya", "Raman"]),
                                env=check.EnvSecrets([]), allow=check.load_allowlist(
                                    ROOT / "scripts" / "publish_allowlist.json"))
        scanner.run()
    finally:
        sys.modules.pop(spec.name, None)
    assert scanner.files and all(f.startswith("training/") for f in scanner.files)
    assert [f"{f.path}:{f.line} {f.kind}" for f in scanner.findings] == []


@pytest.mark.postgres
@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="set TEST_DATABASE_URL to an empty scratch "
                                                                    "PostgreSQL database")
def test_round_trip_on_postgresql(tmp_path, skills_root):
    """PostgreSQL paths: the read-only export transaction, encrypted columns, the importer's advisory lock and
    ledger. PostgreSQL -> files -> SQLite -> files must be identical, and so must PostgreSQL -> files -> PostgreSQL."""
    from sqlalchemy import delete, make_url, select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db.init_db import create_all
    from app.db.session import build_engine
    from app.models.memory import KnowledgeItem, Memory
    from app.models.system import AppSetting
    from app.services import training_data as td

    url = os.environ["TEST_DATABASE_URL"]
    name = make_url(url).database or ""
    if not any(word in name for word in ("scratch", "test")):
        pytest.skip("TEST_DATABASE_URL must name a scratch/test database (it is filled and emptied by this test)")
    first, second, third = tmp_path / "pg", tmp_path / "sqlite", tmp_path / "pg-again"

    async def main() -> None:
        engine = build_engine(url, pool_size=2, max_overflow=0)
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        try:
            await create_all(engine)
            async with factory() as db:
                assert not (await db.execute(select(KnowledgeItem.id).limit(1))).first(), "scratch DB not empty"
            await _seed(factory, skills_root)
            await td.export_training(first, session_factory=factory, include_corrections=True, origin=False,
                                     include_soak_cases=False)
            sqlite_engine, sqlite_factory = await _engine(tmp_path / "fresh.db")
            try:
                stats = await td.import_training(first, session_factory=sqlite_factory, origin=False)
                assert stats["knowledge_added"] == 7 and stats["lessons_added"] == 1
                await td.export_training(second, session_factory=sqlite_factory, include_corrections=True,
                                         origin=False, include_soak_cases=False)
            finally:
                await sqlite_engine.dispose()
            # the same data loaded back into PostgreSQL itself (as a fresh install would)
            async with factory() as db:
                await db.execute(delete(KnowledgeItem))
                await db.execute(delete(Memory))
                await db.execute(delete(AppSetting).where(AppSetting.key.like("training.%")))
                await db.commit()
            stats = await td.import_training(first, session_factory=factory, origin=False)
            assert stats["knowledge_added"] == 7 and stats["lessons_added"] == 1
            again = await td.import_training(first, session_factory=factory, origin=False)
            assert again["knowledge_unchanged"] == 7 and again["knowledge_added"] == 0
            await td.export_training(third, session_factory=factory, include_corrections=True, origin=False,
                                     include_soak_cases=False)
        finally:
            await engine.dispose()

    run(main())
    for name_ in ("knowledge.json", "corrections.json"):
        assert (first / name_).read_bytes() == (second / name_).read_bytes() == (third / name_).read_bytes(), name_
    assert len(json.loads((first / "knowledge.json").read_text(encoding="utf-8"))["items"]) == 7
