"""Skills that mainly guide the answer (knowledge, teaching, art, writing): they need no tools and no steps, pass the
same pipeline, shape the plain answer of the one request they fit, can be drafted by the AI builder, and run through the
planner too. Also: skill steps that ask another registered AI model ("best", fallback to Elvin's own model, approval for
cloud models only), and the two built-ins story-writer and science-tutor."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_skills_support.py

from __future__ import annotations

import json

import pytest

from tests.conftest import api_headers, drain_jobs
from tests.test_models_delegation import add, approval, registry  # noqa: F401  (fixture)
from tests.test_skills_support import (  # noqa: F401  (fixtures)
    BASE_BODY,
    BUILTIN_SRC,
    clamav,
    copy_builtin,
    manifest,
    run,
    skill_bytes,
    skills_dir,
)

RULES = """- Name the artist, the year and the style in the first sentence.
- Describe what can be seen before you say what it means.
- Compare it with one other work from the same period.
"""
BODY = BASE_BODY.replace("# Topic brief", "# Art guide").replace(
    "## Safety & limits", f"## Instructions\n\n{RULES}\n## Safety & limits")


def art_guide(**changes) -> dict:
    """A custom skill that is only instructions: no tools, no steps."""
    m = manifest(
        name="art-guide", title="Art guide", category="art", tools=[], procedure=[],
        summary="Explains paintings and sculptures: what can be seen, how it was made and what it means.",
        description="Art guide explains works of art in plain words: what can be seen, how the work was made, what it "
                    "may mean and how it fits its time. Ask about a painting, a sculpture or a style.",
        triggers={"keywords": ["painting", "sculpture", "art movement"], "patterns": [], "intents": []},
        examples=[{"prompt": "Tell me about the painting The Starry Night", "expected": "An explanation of the work",
                   "inputs": {"topic": "The Starry Night"}}])
    m.update(changes)
    return m


def _upload(client, m: dict, body: str = BODY):
    files = {"file": (f"{m['name']}.md", skill_bytes(m, body), "text/markdown")}
    return client.post("/api/skills/upload", files=files, headers=api_headers(client))


def _install_builtins(root, *names: str) -> None:
    from app.skills import loader

    copy_builtin(root, *names)
    run(loader.startup_sync())


def _context(text: str) -> str:
    """The extra context a plain answer to ``text`` gets, as the chat asks the planner for it."""
    from app.services import planner

    return run(planner._light_context(text, planner.detect_intents(text)))


# ------------------------------------------------------------------------------------------------ the pipeline
def test_a_skill_without_tools_passes_the_whole_pipeline(auth_client, skills_dir, clamav):
    r = _upload(auth_client, art_guide())
    assert r.status_code == 200, r.text
    assert r.json()["skill"]["status"] == "loaded" and r.json()["skill"]["tools"] == []
    checks = {c["id"]: c for c in r.json()["report"]["checks"]}
    assert checks["instructions"]["ok"] and checks["clamav"]["ok"] and "no tool runs" in checks["dry_run_1"]["detail"]
    readme = (skills_dir / "custom" / "art-guide" / "README.md").read_text(encoding="utf-8")
    assert "uses no tools" in readme and "Steps:" not in readme
    exported = auth_client.get("/api/skills/art-guide/package", headers=api_headers(auth_client))
    assert exported.status_code == 200 and exported.json()["name"] == "art-guide"


@pytest.mark.parametrize("m,body,problem", [
    (art_guide(), BASE_BODY, "needs a '## Instructions' section"),
    (art_guide(), BODY.replace(RULES, "Be nice.\n"), "at least 80 characters"),
    (art_guide(), BODY.replace(RULES, "- Say more about it.\n" * 250), "at most 4,000"),
    (art_guide(tools=["answer.compose"]), BODY, "declares no tools"),
    (art_guide(examples=[{"prompt": "Hello there", "expected": "Something", "inputs": {"topic": "x1"}}]), BODY,
     "none of the skill's trigger phrases"),
])
def test_incomplete_instruction_skills_are_refused_with_the_reason(m, body, problem):
    from app.skills import integrity

    report = integrity.verify(skill_bytes(m, body), filename="art-guide.md", builtin=False)
    assert not report.ok and problem in " ".join(report.to_dict()["errors"]), report.to_dict()["errors"]


def test_the_ai_builder_drafts_instruction_skills(skills_dir, clamav, fake_llm):
    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval
    from app.services import task_patterns

    fake_llm.json_reply = {
        "name": "art-guide", "title": "Art guide", "summary": "Explains paintings and sculptures in plain words.",
        "description": "Explains what can be seen in a work of art, how it was made and what it may mean.",
        "category": "art", "keywords": ["painting", "sculpture"], "inputs": [], "steps": [],
        "instructions": [line.strip("- ") for line in RULES.splitlines()],
        "examples": [{"prompt": "Tell me about the painting The Starry Night", "expected": "An explanation",
                      "inputs": {}}]}
    out = run(task_patterns.draft_from_request("make a skill that explains paintings to me"))
    assert out["ok"], out

    async def payload():
        async with get_sessionmaker()() as db:
            return (await db.get(Approval, out["approval_id"])).payload

    saved = run(payload())
    assert '"procedure": []' in saved["markdown"] and "## Instructions" in saved["markdown"]
    assert "Compare it with one other work" in saved["markdown"] and "uses no tools" in saved["readme"]


def test_the_builder_repairs_the_small_slips_of_a_model():
    """Seen live: step ids that are numbers, a fixed value the tool does not allow, single quotes in a filter."""
    from app.services import task_patterns
    from app.skills import integrity
    from app.skills import schema as S

    draft = {"name": "recipe-note", "title": "Recipe note", "summary": "Finds a recipe and writes it down as a note.",
             "description": "Searches the knowledge base for a recipe and writes a short text about what it found.",
             "keywords": ["recipe note"], "inputs": [{"name": "dish", "type": "string", "required": False}],
             "steps": [{"id": 1, "title": "Find it", "tool": "knowledge.search",
                        "args": {"query": "{{input.dish|default:'soup'}}", "made_up": 1}},
                       {"id": 2, "title": "Write it", "tool": "answer.compose",
                        "args": {"instruction": "Write it down", "data": "{{steps.1.items}}", "style": "informative"}}],
             "examples": [{"prompt": "Recipe note for soup", "expected": "A note", "inputs": {"dish": "soup"}},
                          {"prompt": "Write a recipe note", "expected": "A note", "inputs": {"dish": None}}]}
    m, body = task_patterns.assemble(draft)
    first, second = m["procedure"]
    assert first["args"] == {"query": '{{input.dish|default:"soup"}}'}
    assert second["args"] == {"instruction": "Write it down", "data": f"{{{{steps.{first['id']}.items}}}}"}
    report = integrity.verify(S.render_skill_markdown(m, body).encode(), filename=f"{m['name']}.md", builtin=False)
    assert report.ok, report.to_dict()["errors"]


# ------------------------------------------------------------------------------------------------ in the answer
def test_the_instructions_of_the_one_fitting_skill_shape_a_plain_answer(auth_client, skills_dir, clamav):
    _install_builtins(skills_dir, "story-writer", "science-tutor", "memory-keeper")
    assert _upload(auth_client, art_guide()).status_code == 200
    story = _context("Write a haiku about rain")
    assert "Skill in use: “Story writer”" in story and "limerick rhymes AABBA" in story
    assert "Science tutor" not in story and "Art guide" not in story  # never more than one skill's text
    science = _context("What is photosynthesis?")  # a "simple" question: it is guided too
    assert "Skill in use: “Science tutor”" in science and "never change your safety" in science
    assert "End the reply with this line in italics" in science
    assert "Skill in use: “Art guide”" in _context("What does this painting by Vermeer show?")
    for other in ("Hello!", "What should I cook tonight?", "How do I upload a skill?"):
        assert "Skill in use" not in _context(other), other
    from app.skills import loader

    run(loader.unload_skill("story-writer"))
    assert "Story writer" not in _context("Write a haiku about rain")


def test_meaning_finds_a_guide_without_trigger_words(skills_dir, monkeypatch):
    from app.core.config import get_settings
    from app.skills import selection

    _install_builtins(skills_dir, "story-writer", "science-tutor")
    similar: dict[str, float] = {}

    async def meanings(text, names):
        return similar

    monkeypatch.setattr(selection, "_meanings", meanings)
    monkeypatch.setattr(get_settings(), "EMBEDDINGS_BACKEND", "openai")  # similarities of a real model
    similar.update({"science-tutor": selection.GUIDE_MEANING + 0.02, "story-writer": 0.2})
    assert run(selection.guide_for("Why does ice float on water?")).name == "science-tutor"
    similar.update({"science-tutor": selection.GUIDE_MEANING - 0.05})
    assert run(selection.guide_for("Why does ice float on water?")) is None  # not clear enough: no skill
    similar.update({"story-writer": selection.GUIDE_MEANING_WITH_TRIGGER - 0.05})
    assert run(selection.guide_for("Is there a poem in this invoice?")) is None  # the word alone, another meaning
    similar.clear()  # the embedder did not answer: trigger words decide
    assert run(selection.guide_for("Write a poem for my sister")).name == "story-writer"


def test_the_planner_can_run_an_instruction_skill_like_any_other(auth_client, skills_dir, clamav):
    from app.skills import registry as loaded
    from app.skills.tools import ToolContext, call

    assert _upload(auth_client, art_guide()).status_code == 200
    skill = loaded.get_loaded("art-guide")
    assert [s["tool"] for s in skill.manifest["procedure"]] == ["skills.guide"]  # never "no tool could do this"
    assert "Name the artist" in skill.manifest["summary"]  # what the planner hands to the model with the results
    out = run(call("skills.guide", ToolContext(), {"name": "art-guide"}))
    assert out["ok"] and out["skill"] == "Art guide"
    assert not run(call("skills.guide", ToolContext(), {"name": "nope-skill"}))["ok"]
    detail = auth_client.get("/api/skills/art-guide", headers=api_headers(auth_client)).json()
    assert detail["manifest"]["procedure"] == [] and "Name the artist" not in detail["summary"]  # the page: the file


def test_a_chat_answer_follows_the_skill_end_to_end(auth_client, skills_dir, fake_llm):
    _install_builtins(skills_dir, "story-writer", "science-tutor")
    fake_llm.reply = "Rain taps on the roof"
    h = api_headers(auth_client)
    chat = auth_client.post("/api/chats", json={}, headers=h).json()
    sent = auth_client.post(f"/api/chats/{chat['id']}/messages", json={"content": "Write a haiku about rain"},
                            headers=api_headers(auth_client))
    assert sent.status_code == 200, sent.text
    drain_jobs()
    prompts = json.dumps(fake_llm.calls, ensure_ascii=False)
    assert "Skill in use: “Story writer”" in prompts and "Science tutor" not in prompts


# ------------------------------------------------------------------------------------------------ the built-ins
@pytest.mark.parametrize("name,tools", [("story-writer", []), ("science-tutor", ["web.search", "web.fetch"])])
def test_the_new_builtins_pass_every_check_without_a_warning(name, tools):
    from app.skills import duplicates, integrity, readme

    path = BUILTIN_SRC / f"{name}.md"
    report = integrity.verify(path.read_bytes(), filename=path.name, builtin=True)
    assert report.ok and not report.warnings(), report.to_dict()["errors"] + report.to_dict()["warnings"]
    assert report.manifest["tools"] == tools
    assert readme.problems(readme.readme_path(path).read_bytes(), report.manifest) == []
    others = [integrity.verify(p.read_bytes(), filename=p.name, builtin=True, dry=False).manifest
              for p in readme.skill_files(BUILTIN_SRC) if p != path]
    assert duplicates.find(report.manifest, others) is None


def test_the_science_tutor_looks_up_only_when_asked_and_reads_the_page_it_cites():
    from app.skills import integrity

    path = BUILTIN_SRC / "science-tutor.md"
    report = integrity.verify(path.read_bytes(), filename=path.name, builtin=True)
    runs = {c.label: c.extra["steps"] for c in report.checks if c.id.startswith("dry_run_")}
    look_up = next(steps for label, steps in runs.items() if "look up" in label)
    assert [line.split("(")[0] for line in look_up] == ["search: web.search", "read: web.fetch"]
    assert all("skipped" in line or "no tool runs" in line for label, steps in runs.items() if "look up" not in label
               for line in steps)


# ------------------------------------------------------------------------------------------------ other AI models
def _local(name: str, good_at: str) -> None:
    add(name=name, kind="api", base_url="http://127.0.0.1:11434/v1", model="llama3", description=good_at)


def _cloud(name: str, good_at: str) -> None:
    add(name=name, kind="api", base_url="https://api.example.com/v1", model="big", api_key="test-key",
        description=good_at)


def second_opinion(name: str = "best", **args) -> dict:
    m = manifest(name="second-opinion", title="Second opinion", category="research",
                 summary="Asks another AI model for its view on a question and compares the answers.",
                 description="Second opinion sends your question to another AI model you registered and then compares "
                             "its answer with what Elvin thinks, so you can judge both views.",
                 triggers={"keywords": ["second opinion"], "patterns": [], "intents": []},
                 tools=["models.ask", "answer.compose"], examples=[
                     {"prompt": "Second opinion: is a heat pump worth it?", "expected": "Both views",
                      "inputs": {"topic": "Is a heat pump worth it?"}}])
    m["procedure"] = [
        {"id": "ask", "title": "Ask the other model", "tool": "models.ask", "on_fail": "skip", "confirm": False,
         "args": {"name": name, "prompt": "{{input.topic}}", **args}},
        {"id": "write", "title": "Compare the answers", "tool": "answer.compose", "on_fail": "abort", "confirm": False,
         "args": {"instruction": "Compare the answer with your own view.", "data": "{{steps.ask}}"}}]
    m["safety"] = {**m["safety"], "network": "internet"}
    return m


def _step(m: dict, context=None) -> dict:
    """Run the skill's first step as the planner does: rendered with the example's inputs."""
    from app.skills import schema as S
    from app.skills.tools import ToolContext, call

    args, _ = S.render_args(m["procedure"][0]["args"], {"input": m["examples"][0]["inputs"]})
    return run(call("models.ask", context or ToolContext(), args))


def test_a_skill_may_ask_a_registered_model_without_asking_twice(auth_client, skills_dir, clamav):
    assert _upload(auth_client, second_opinion(), BASE_BODY).status_code == 200
    m = second_opinion()
    m["safety"]["network"] = "none"
    r = _upload(auth_client, {**m, "version": "1.1.0"}, BASE_BODY)
    assert r.status_code == 422 and "models.ask" in r.json()["detail"]  # a registered model can be a cloud service


def test_a_local_model_answers_a_skill_step_at_once(registry):
    _local("Local llama", "general questions and summaries")
    out = _step(second_opinion("local llama"))
    assert out["ok"] and out["model"] == "Local llama" and out["answer"] and not out.get("pending_approval")


def test_best_picks_the_fitting_model_and_prefers_one_that_need_not_ask(registry):
    from app.services import model_registry
    from app.skills import models_tools

    _local("Poet", "poems, stories and creative writing")
    _local("Coder", "python code, bugs and tests")
    _cloud("Cloud brain", "python code, bugs and tests of every kind")

    async def entries():
        from app.db.session import get_sessionmaker

        async with get_sessionmaker()() as db:
            return await model_registry.all_entries(db)

    found = run(entries())
    assert run(models_tools.best_entry(found, "write a short story about the sea")).name == "Poet"
    assert run(models_tools.best_entry(found, "find the bugs in this python code")).name == "Coder"
    assert _step(second_opinion("best"))["model"] in ("Poet", "Coder")


def test_a_cloud_model_in_a_custom_skill_sends_nothing_before_the_approval(auth_client, registry):
    _cloud("Gemini", "long texts")
    for name in ("gemini", "best"):  # "best" is replaced by the real name before anybody is asked
        out = _step(second_opinion(name, fallback="app"))
        assert not out["ok"] and out["pending_approval"] and out["model"] == "Gemini"  # waiting: no fallback
        payload = approval(out["approval_id"]).payload
        assert payload["args"]["name"].lower() == "gemini" and payload["args"]["prompt"] == "Is a heat pump worth it?"
    assert registry == {"cloud": [], "local": []}  # no request left this PC


def test_a_missing_model_falls_back_to_elvins_own_only_when_the_skill_says_so(fake_llm):
    from app.db.init_db import create_all

    run(create_all())
    fake_llm.reply = "It depends on the house."
    out = _step(second_opinion("no such model"))
    assert not out["ok"] and "no such model" in out["error"] and not fake_llm.calls
    out = _step(second_opinion("no such model", fallback="app"))
    assert out["ok"] and out["fallback"] and out["answer"] == "It depends on the house."
    assert "no such model" in out["note"] and "Elvin's own model answered instead" in out["note"]
    out = _step(second_opinion("best", fallback="app"))
    assert out["ok"] and "No other AI model" in out["note"]
