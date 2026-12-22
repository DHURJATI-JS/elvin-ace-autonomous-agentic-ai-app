"""No second skill of the same kind: the same name or alias, or the same purpose, is refused at upload, import and AI
creation and names the installed skill; a custom one can be updated instead; a built-in is never replaced; skills that
only share a topic are accepted."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_skills_support.py

from __future__ import annotations

import copy
import json
import re

import pytest

from tests.conftest import api_headers
from tests.test_skills_support import (  # noqa: F401  (fixtures)
    BASE_BODY,
    BUILTIN_SRC,
    ROOT,
    clamav,
    copy_builtin,
    manifest,
    run,
    skill_bytes,
    skill_md,
    skills_dir,
)

#: The sample skill in other words: same job, other name, title and texts.
REWORDED = {
    "name": "quick-overview", "title": "Quick overview",
    "summary": "Searches the knowledge base for a topic and writes a short brief from what it finds.",
    "description": "Quick overview looks a topic up in the knowledge base and writes a short, friendly brief from the "
                   "results. Use it for a quick overview of what the app already knows about something.",
    "triggers": {"keywords": ["topic brief", "what do you know", "quick overview"], "patterns": [],
                 "intents": ["knowledge"]},
}
#: A different job about the same material.
DIFFERENT = {
    "name": "flashcards", "title": "Flashcards",
    "summary": "Turns what the knowledge base knows about a subject into question and answer cards to learn from.",
    "description": "Flashcards searches the knowledge base for a subject and turns the facts it finds into ten "
                   "question and answer cards, so you can test yourself before an exam.",
    "triggers": {"keywords": ["flashcards", "quiz me", "study cards"], "patterns": [], "intents": ["knowledge"]},
}


def _load(name: str) -> dict:
    from app.skills import schema as S

    return json.loads(S.split_front_matter((BUILTIN_SRC / f"{name}.md").read_text(encoding="utf-8"))[0])


BUILTINS = {p.stem: _load(p.stem) for p in sorted(BUILTIN_SRC.glob("*.md"))}


def _copy_of(builtin: str, /, **changes) -> dict:
    """A custom skill made from a built-in one."""
    from app.skills.package import standalone

    m = copy.deepcopy(standalone(BUILTINS[builtin]))
    m.update(changes)
    return m


def _upload(client, m: dict, **form: str):
    files = {"file": (f"{m['name']}.md", skill_bytes(m), "text/markdown")}
    return client.post("/api/skills/upload", files=files, data=form, headers=api_headers(client))


def _twin(response) -> dict:
    return next(c for c in response.json()["report"]["checks"] if c["id"] == "duplicate")


# ------------------------------------------------------------------------------------------------ the measure
def test_no_builtin_skill_counts_as_a_duplicate_of_another():
    from app.skills import duplicates

    for name, m in BUILTINS.items():
        others = [o for n, o in BUILTINS.items() if n != name]
        assert duplicates.find(m, others) is None, name


def test_the_check_stays_fast_with_a_hundred_skills_installed():
    import time

    from app.skills import duplicates

    many = [{**m, "name": f"{n}-{i}", "title": f"{m['title']} {'abcdefgh'[i]}x"} for i in range(5)
            for n, m in BUILTINS.items()]
    started = time.perf_counter()
    assert duplicates.find(manifest(), many) is None
    assert time.perf_counter() - started < 3  # about 0.1 s on a normal PC


@pytest.mark.parametrize("a,b,same", [
    ("web-navigator", "web-navigator-2", True), ("web-navigator", "My web navigator", True),
    ("web-navigator", "Navigator web", True), ("web-navigator", "WebNavigator", True),
    ("web-navigator", "web-scraper", False), ("price-tracker", "market-analyst", False),
])
def test_aliases_ignore_filler_numbers_and_word_order(a, b, same):
    from app.skills import duplicates

    assert bool(duplicates.aliases({"name": a}) & duplicates.aliases({"name": b})) is same


def test_the_embedding_similarity_counts_too_but_never_alone():
    from app.skills import duplicates

    other_words = manifest(
        name="lookup", title="Lookup", summary="Summarises stored facts.", category="research",
        description="Reads what was learned before and tells you the essentials in a few friendly sentences, no more.",
        triggers={"keywords": ["what do you know", "topic brief"], "patterns": [], "intents": ["knowledge"]})
    assert duplicates.find(other_words, [manifest()]) is None  # the words alone do not match
    found = duplicates.find(other_words, [manifest()], [0.91])  # ... but the meaning does, and the triggers overlap
    assert found and found.name == "topic-brief" and found.why == "purpose"
    assert duplicates.find(manifest(**DIFFERENT), [manifest()], [0.91]) is None  # similar text, other requests


# ------------------------------------------------------------------------------------------------ uploads
def test_the_same_kind_as_a_builtin_is_refused_and_named(auth_client, skills_dir, clamav):
    from app.skills import loader, registry

    copy_builtin(skills_dir, "price-tracker")
    run(loader.startup_sync())
    same_name = _upload(auth_client, _copy_of("price-tracker", version="9.0.0"))
    assert same_name.status_code == 422, same_name.text
    assert _twin(same_name)["duplicate_of"] == "price-tracker" and _twin(same_name)["duplicate_builtin"] is True
    title = BUILTINS["price-tracker"]["title"]
    assert title in same_name.json()["detail"] and "cannot be replaced" in _twin(same_name)["detail"]
    alias = _upload(auth_client, _copy_of("price-tracker", name="my-price-tracker-2", title="Better price tracker"))
    assert alias.status_code == 422 and "same name" in _twin(alias)["detail"]
    purpose = _upload(auth_client, _copy_of("price-tracker", name="deal-watch", title="Deal watch"))
    assert purpose.status_code == 422 and "same requests" in _twin(purpose)["detail"]
    assert not list((skills_dir / "custom").iterdir())
    # "update" cannot be used to replace a built-in either
    r = _upload(auth_client, _copy_of("price-tracker", name="deal-watch", title="Deal watch"), update="price-tracker")
    assert r.status_code == 409 and registry.get_loaded("price-tracker").builtin is True


def test_the_name_of_any_file_in_the_builtin_folder_is_taken(auth_client, skills_dir, clamav):
    """Also one the app does not trust (dropped there by hand): an upload must never take over its place."""
    from app.skills import loader

    dropped = skills_dir / "builtin" / "topic-brief.md"
    dropped.write_bytes(skill_bytes(manifest(builtin=True, permanent=True)))
    run(loader.startup_sync())
    r = _upload(auth_client, manifest(version="9.0.0"))
    assert r.status_code == 422 and _twin(r)["duplicate_builtin"] is True
    assert not (skills_dir / "custom" / "topic-brief.md").exists()
    detail = auth_client.get("/api/skills/topic-brief", headers=api_headers(auth_client)).json()
    assert detail["builtin"] is True and detail["status"] == "tampered"


def test_the_same_purpose_as_a_custom_skill_is_refused_with_the_offer_to_update_it(auth_client, skills_dir, clamav):
    from app.skills import registry

    assert _upload(auth_client, manifest()).status_code == 200
    second = manifest(**REWORDED)
    r = _upload(auth_client, second)
    assert r.status_code == 422, r.text
    twin = _twin(r)
    assert twin["duplicate_of"] == "topic-brief" and twin["duplicate_builtin"] is False
    assert "Topic brief" in r.json()["detail"] and "Update that skill instead" in twin["detail"]
    assert not (skills_dir / "custom" / "quick-overview.md").exists()
    # the offer: the uploaded file becomes the next version of the installed skill
    r = _upload(auth_client, second, update="topic-brief")
    assert r.status_code == 200, r.text
    skill = r.json()["skill"]
    assert (skill["name"], skill["version"], skill["title"]) == ("topic-brief", "1.0.1", "Quick overview")
    assert sorted(p.name for p in (skills_dir / "custom").glob("*.md")) == ["topic-brief.md"]
    assert registry.get_loaded("topic-brief").version == "1.0.1"
    readme = (skills_dir / "custom" / "topic-brief" / "README.md").read_text(encoding="utf-8")
    assert "Version **1.0.1**" in readme and readme.startswith("# Quick overview")


def test_a_different_purpose_is_accepted(auth_client, skills_dir, clamav):
    copy_builtin(skills_dir, "knowledge-teacher", "memory-keeper", "market-analyst", "social-guard")
    from app.skills import loader

    run(loader.startup_sync())
    assert _upload(auth_client, manifest()).status_code == 200
    assert _upload(auth_client, manifest(**DIFFERENT)).status_code == 200
    guide = (ROOT / "skills" / "SKILL_AUTHORING.md").read_text(encoding="utf-8")
    example = re.search(r"^```markdown\n(.*?)^```\s*$", guide, re.M | re.S).group(1)  # the guide's own example
    files = {"file": ("scam-second-opinion.md", example.encode(), "text/markdown")}
    r = auth_client.post("/api/skills/upload", files=files, headers=api_headers(auth_client))
    assert r.status_code == 200, r.text


def test_a_higher_version_of_the_same_skill_is_an_update_not_a_duplicate(auth_client, skills_dir, clamav):
    assert _upload(auth_client, manifest()).status_code == 200
    r = _upload(auth_client, manifest(version="1.1.0"))
    assert r.status_code == 200 and r.json()["skill"]["version"] == "1.1.0"


def test_import_follows_the_same_rule(auth_client, skills_dir, clamav):
    assert _upload(auth_client, manifest()).status_code == 200
    (skills_dir / "custom" / "quick-overview.md").write_bytes(skill_bytes(manifest(**REWORDED)))
    r = auth_client.post("/api/skills/import", json={"filename": "quick-overview.md"}, headers=api_headers(auth_client))
    assert r.status_code == 422 and _twin(r)["duplicate_of"] == "topic-brief"


# ------------------------------------------------------------------------------------------------ created by the AI
def test_an_ai_draft_like_a_builtin_is_refused_by_name(skills_dir, clamav):
    from app.skills import loader

    copy_builtin(skills_dir, "price-tracker")
    run(loader.startup_sync())
    draft = _copy_of("price-tracker", name="deal-watch", title="Deal watch")
    out = run(loader.propose_skill(skill_md(draft, BASE_BODY)))
    assert not out["ok"] and out["duplicate_of"] == "price-tracker"
    assert BUILTINS["price-tracker"]["title"] in out["error"]


def test_an_ai_draft_like_a_custom_skill_is_proposed_as_its_update(auth_client, skills_dir, clamav, fake_llm):
    from app.skills import registry

    assert _upload(auth_client, manifest()).status_code == 200
    from app.skills import loader

    out = run(loader.propose_skill(skill_md(manifest(**REWORDED))))
    assert out["ok"] and out["updates"] == "topic-brief" and out["name"] == "topic-brief"
    pending = auth_client.get("/api/approvals?status=pending", headers=api_headers(auth_client)).json()["items"]
    approval = next(a for a in pending if a["id"] == out["approval_id"])
    assert approval["title"].startswith("Update your skill") and "v1.0.0 with v1.0.1" in approval["summary"]
    assert registry.get_loaded("topic-brief").version == "1.0.0"  # nothing changes before the approval
    r = auth_client.post(f"/api/approvals/{approval['id']}", json={"approve": True}, headers=api_headers(auth_client))
    assert r.json()["status"] == "executed", r.text
    assert registry.loaded_names() == ["topic-brief"] and registry.get_loaded("topic-brief").version == "1.0.1"


def test_the_builder_stops_at_a_duplicate_instead_of_drafting_again(skills_dir, clamav, fake_llm):
    from app.services import task_patterns
    from app.skills import loader

    copy_builtin(skills_dir, "price-tracker")
    run(loader.startup_sync())
    m = BUILTINS["price-tracker"]
    fake_llm.json_reply = {
        "name": "deal-watch", "title": "Deal watch", "summary": m["summary"], "description": m["description"],
        "keywords": m["triggers"]["keywords"], "intents": m["triggers"]["intents"],
        "inputs": [{"name": "topic", "type": "string", "description": "What to look up", "required": True}],
        "steps": [{"id": "s1", "title": "Look it up", "tool": "knowledge.search",
                   "args": {"query": "{{input.topic}}"}}],
        "examples": [{"prompt": e["prompt"], "expected": "It is tracked", "inputs": {"topic": "phone"}}
                     for e in m["examples"]]}
    out = run(task_patterns.draft_from_request("make a skill that tracks prices of products for me"))
    assert not out["ok"] and out["duplicate_of"] == "price-tracker"
    assert len(fake_llm.calls) == 1  # no second draft, no README for a skill that will not exist
