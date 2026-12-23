"""docs/SKILL_CURATION_GUIDE.md, AGENTS.md and CLAUDE.md say what the code does: every manifest field, limit, label,
section, rule and report line in the guide is compared with app/skills; its worked example (skill + README) passes the
real checks; the skill builder's prompts quote its key rules; people and coding agents are pointed to it."""

from __future__ import annotations

import json
import re

import pytest

from tests.test_skills_support import ROOT, ensure_db, run

GUIDE = ROOT / "docs" / "SKILL_CURATION_GUIDE.md"
TEXT = GUIDE.read_text(encoding="utf-8")
FENCES = re.findall(r"^```markdown\n(.*?)^```\s*$", TEXT, re.M | re.S)


def _section(title: str) -> str:
    from app.skills import readme

    return readme.section(TEXT, title)


def _row(label: str) -> str:
    return next(line for line in TEXT.splitlines() if line.startswith("|") and label in line.split("|")[1])


# ------------------------------------------------------------------------------------------------ the format
def test_every_manifest_field_is_documented():
    from app.skills import schema as S

    props = S.SKILL_SCHEMA["properties"]
    for name in props:
        assert f"`{name}`" in _section("The skill file"), name
    for group in ("safety", "limits", "compatibility", "triggers"):
        for name in props[group]["properties"]:
            assert f"`{name}`" in _row(f"`{group}`"), f"{group}.{name}"
    for name in S.SKILL_SCHEMA["$defs"]["step"]["properties"]:
        assert f"`{name}`" in _section("The skill file"), f"step.{name}"


def test_the_numbers_are_those_of_the_schema():
    from app.core.limits import DEFAULTS
    from app.skills import schema as S

    p = S.SKILL_SCHEMA["properties"]
    for name in ("title", "summary", "description", "author", "disclaimer"):
        assert f"{p[name]['minLength']}-{p[name]['maxLength']} characters" in _row(f"`{name}`"), name
    trig = p["triggers"]["properties"]
    assert f"{trig['keywords']['minItems']}-{trig['keywords']['maxItems']} phrases" in _row("`triggers`")
    assert f"0-{trig['patterns']['maxItems']} regular" in _row("`triggers`")
    assert f"0-{trig['intents']['maxItems']} labels" in _row("`triggers`")
    for name, spec in p["limits"]["properties"].items():
        assert f"`{name}` ({spec['minimum']}-{spec['maximum']}" in _row("`limits`"), name
    assert f"{p['tools']['minItems']}-{p['tools']['maxItems']} tool" in _row("`tools`")
    assert f"{p['procedure']['minItems']}-{p['procedure']['maxItems']} steps" in _row("`procedure`")
    assert f"{p['examples']['minItems']}-{p['examples']['maxItems']} objects" in _row("`examples`")
    low, high = re.match(r"\^\[a-z\]\[a-z0-9-\]\{(\d+),(\d+)\}\$", S.NAME_PATTERN).groups()
    assert f"{int(low) + 1}-{int(high) + 1} lowercase" in _row("`name`")
    assert f"at most {DEFAULTS['skill_file_kb']} KB (`LIMIT_SKILL_FILE_KB`)" in TEXT
    assert f"at most {DEFAULTS['skill_readme_kb']} KB (`LIMIT_SKILL_README_KB`)" in TEXT
    assert f"At most {DEFAULTS['custom_skills']} custom skills (`LIMIT_CUSTOM_SKILLS`)" in TEXT


def test_every_label_the_schema_allows_is_listed():
    from app.skills import schema as S

    def listed(text: str) -> set[str]:
        return set(re.findall(r"[a-z_]+", text))

    assert set(S.CATEGORIES) <= listed(_row("`category`"))
    intents = re.search(r"Intent labels: (.*?)\.\n", TEXT, re.S).group(1)
    assert [i.strip() for i in intents.replace("\n", " ").split(",")] == list(S.INTENTS)
    assert set(S.FEATURES) | set(S.PLATFORMS) <= listed(_row("`compatibility`"))
    assert set(S.RISKS) | set(S.NETWORK) <= listed(_row("`safety`"))
    steps = TEXT[TEXT.index("### Steps"):TEXT.index("### Body")]
    assert {*S.ON_FAIL, *S.CONDITION_OPS, *S.CONTEXT_KEYS, *S.FILTERS} <= listed(steps)
    for section in S.REQUIRED_SECTIONS:
        assert f"`## {section}`" in TEXT


def test_the_approval_rules_match_the_code():
    from app.services.approvals import PASSWORD_KINDS
    from app.skills.integrity import risky_tool
    from app.skills.tools import CALL_RULES, TOOLS

    rules = _section("Tools, approval and private data")
    named = re.search(r"such as (`.*?`) and (`.*?`)\. For every", rules, re.S)
    for tool in re.findall(r"`([^`]+)`", named.group(0)):
        assert tool in CALL_RULES and risky_tool(tool) and not risky_tool(tool, builtin=True), tool
    assert {t for t in TOOLS if t in PASSWORD_KINDS} == {"device.power"} and "(`device.power`)" in rules


# ------------------------------------------------------------------------------------------------ the worked example
def test_the_worked_example_and_its_readme_pass_every_check():
    import app.main  # noqa: F401 - registers every tool
    from app.skills import duplicates, integrity, readme
    from app.skills import schema as S

    skill, document = FENCES
    report = integrity.verify(skill.encode(), filename="morning-news-digest.md", builtin=False)
    assert report.ok and not report.warnings(), report.to_dict()["errors"] + report.to_dict()["warnings"]
    assert readme.problems(document, report.manifest) == []
    assert document.startswith(f"# {report.manifest['title']}\n")
    installed = [json.loads(S.split_front_matter(p.read_text(encoding="utf-8"))[0])
                 for p in readme.skill_files(ROOT / "skills" / "builtin")]
    assert duplicates.find(report.manifest, installed) is None
    from app.skills.registry import LoadedSkill

    loaded = LoadedSkill.build(manifest=report.manifest, body="", checksum="", path="")
    assert all(loaded.trigger_score(p)[0] > 0 for p in readme.example_prompts(document))


def test_the_example_with_another_ai_model_passes_the_checks_as_written():
    import app.main  # noqa: F401 - registers every tool
    from app.skills import integrity
    from tests.test_skills_support import BASE_BODY, manifest, skill_bytes

    example = _section("Use another AI model in a skill")
    steps = json.loads(re.search(r"^```json\n(.*?)^```$", example, re.M | re.S).group(1))
    m = manifest(tools=["models.ask", "answer.compose"], procedure=steps)
    m["inputs"]["properties"] = {"question": {"type": "string", "description": "The question", "maxLength": 500}}
    m["inputs"]["required"] = ["question"]
    m["examples"][0]["inputs"] = {"question": "Is a heat pump worth it?"}
    m["safety"]["network"] = "internet"
    report = integrity.verify(skill_bytes(m, BASE_BODY), filename="topic-brief.md", builtin=False)
    assert report.ok, report.to_dict()["errors"]


def test_the_rules_for_instructions_match_the_code():
    from app.core.limits import DEFAULTS
    from app.skills import schema as S
    from app.skills.integrity import MIN_INSTRUCTIONS

    assert f"`## {S.INSTRUCTIONS_SECTION}`" in TEXT
    assert f"({MIN_INSTRUCTIONS} to {DEFAULTS['skill_instructions_chars']:,} characters, " \
           "`LIMIT_SKILL_INSTRUCTIONS_CHARS`)" in TEXT.replace("\n", " ")
    for name in re.findall(r"`([a-z]+-[a-z]+)`", _section("Skills that guide the answer")):
        assert (ROOT / "skills" / "builtin" / f"{name}.md").is_file(), name


def test_the_readme_rules_are_those_of_the_checker():
    from app.skills import readme

    rules = _section("The README")
    assert [s for s in readme.SECTIONS if f"`{s}`" not in rules.replace("\n  ", " ")] == []
    assert f"{readme.MIN_PROMPTS} to {readme.MAX_PROMPTS} example prompts" in rules


def test_every_report_line_in_the_mistakes_table_exists():
    from app.skills import readme
    from app.skills.integrity import verify
    from tests.test_skills_support import skill_bytes

    labels = {c.label for c in verify(skill_bytes(), filename="topic-brief.md", builtin=False).checks}
    labels |= {readme.CHECK_LABEL, "Not a second skill of the same kind", "Name, version and count rules",
               "Files match the package manifest (skill.json)", "ClamAV virus scan",
               "Routing: patterns, tools and quick steps fit together"}
    source = "".join((ROOT / "app" / "skills" / f).read_text(encoding="utf-8") for f in ("loader.py", "package.py"))
    for label in ("Not a second skill of the same kind", "Name, version and count rules", "ClamAV virus scan",
                  "Files match the package manifest (skill.json)"):
        assert label in source, label
    checks = (ROOT / "app" / "skills" / "integrity.py").read_text(encoding="utf-8")
    assert "Routing: patterns, tools and quick steps fit together" in checks  # only for a skill with ``routing``
    rows = re.findall(r"^\| `([^`]+)` \|", _section("Common mistakes"), re.M)
    assert len(rows) >= 12
    for row in rows:
        known = row.split(" …")[0].split(":")[0]
        assert any(label.startswith(known) for label in labels), row


def test_the_package_description_matches_what_an_export_holds():
    from app.skills import package

    name = "web-navigator"
    folder = ROOT / "skills" / "builtin"
    pkg = package.build((folder / f"{name}.md").read_bytes(), (folder / name / "README.md").read_text(encoding="utf-8"))
    text = _section("Publish a skill on its own")
    for filename in pkg.files:
        assert f"| `{filename.replace(name, '<name>')}` |" in text, filename
    doc = json.loads(pkg.files["skill.json"])
    assert {"name", "version", "description", "requires", "sha256"} <= set(doc)
    assert set(doc["requires"]) == {"min_app_version", "platforms", "features", "tools"}


def test_the_files_and_commands_named_in_the_guides_exist():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    for source in (TEXT, agents):
        for target in re.findall(r"(?:app|scripts|tests|docs|skills)[/\\][\w./\\-]+\.(?:py|md|json)", source):
            if "<" not in target and "custom" not in target and "my-skill" not in target:
                assert (ROOT / target.replace("\\", "/")).is_file(), target


# ------------------------------------------------------------------------------------------------ who reads it
def test_the_skill_builder_prompts_quote_the_key_rules(fake_llm):
    from app.services import task_patterns
    from app.skills import readme

    ensure_db()
    rules = readme.guide_rules()
    written = [line for line in _section("Key rules").splitlines() if line.startswith("- ")]
    assert rules.splitlines() == written and len(written) >= 8  # nothing is cut off, nothing is added
    fake_llm.json_reply = None
    run(task_patterns.draft_from_request("make a skill that greets me every morning"))
    assert rules in fake_llm.calls[0][0]["content"]
    draft = task_patterns.deterministic_draft("echo the facts", [{"id": "s1", "tool": "answer.compose", "args": {}}])
    run(task_patterns._ai_wording(draft))
    assert rules in fake_llm.calls[-1][0]["content"]


def test_a_missing_guide_never_breaks_the_builder(monkeypatch, tmp_path):
    from app.services import task_patterns
    from app.skills import readme

    monkeypatch.setattr(readme, "GUIDE", tmp_path / "nope.md")
    assert readme.guide_rules() == "" and task_patterns._rules_prompt() == ""


def test_coding_agents_and_people_are_pointed_to_the_guide():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "follow `docs/SKILL_CURATION_GUIDE.md`" in agents and "always ship a `README.md`" in agents
    for rule in ("8777", ".env", "lock_builtin_skills.py", "check_publish_safe.py", "ruff check", "pytest"):
        assert rule in agents, rule
    assert len(agents.splitlines()) <= 80  # agents read it on every run: keep it short
    assert (ROOT / "CLAUDE.md").read_text(encoding="utf-8").strip() == "@AGENTS.md"
    guide_md = (ROOT / "docs" / "GUIDE.md").read_text(encoding="utf-8")  # the user guide (README: the short tour)
    section = guide_md[guide_md.index("### How do I add, load or write a skill?"):]
    assert "(docs/SKILL_CURATION_GUIDE.md)" in section[:1300]


@pytest.mark.parametrize("anchor", ["publish-a-skill-on-its-own", "built-in-skills", "custom-skills", "key-rules"])
def test_the_guide_is_on_the_docs_page_with_working_anchors(anchor):
    from app.services import docs_index

    doc = next(d for d in docs_index.discover(ROOT) if d.slug == "skill-curation")
    assert doc.path == "docs/SKILL_CURATION_GUIDE.md" and doc.group == "Guides"
    assert anchor in {h.anchor for h in docs_index.headings(doc.text)}
