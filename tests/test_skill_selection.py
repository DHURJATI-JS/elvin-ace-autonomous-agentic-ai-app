"""Choosing the right skill with hundreds installed: the meaning decides, trigger words are the fallback when the
embedder is down, a broad intent shared by dozens of skills never pushes the right one away, the model's prompt never
holds more than a few of them, and it stays fast."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_skills_support.py

from __future__ import annotations

import time

import pytest

from tests.test_skills_support import BASE_BODY, manifest, run, skill_md, skills_dir  # noqa: F401  (fixture)

#: Invented subjects: 12 x 20 skills that differ only in what they are about, all with the same broad intent.
SUBJECTS = ("bread", "cheese", "pottery", "sailing", "chess", "gardening", "astronomy", "knitting", "cycling",
            "fishing", "origami", "beekeeping")
TASKS = ("planner", "tutor", "glossary", "checklist", "diary", "quiz", "budget", "calendar", "shopping list", "history",
         "safety guide", "beginner course", "photo album", "club rules", "letter", "repair guide", "timeline",
         "interview", "recipe book", "equipment list")


def _variant(subject: str, task: str) -> dict:
    name = f"{subject}-{task}".replace(" ", "-")
    return manifest(name=name, title=f"{subject.capitalize()} {task}",
                    summary=f"Makes a {task} about {subject} from what the knowledge base knows.",
                    description=f"The {subject} {task} looks up {subject} in the knowledge base and writes a {task} "
                                f"for people who like {subject}.",
                    triggers={"keywords": [f"{subject} {task}"], "patterns": [], "intents": ["web"]},
                    examples=[{"prompt": f"Make a {subject} {task}", "expected": f"A {task}",
                               "inputs": {"topic": subject}}])


@pytest.fixture
def many(skills_dir) -> int:
    """240 similar skills, registered and loaded the way an install leaves them (with their embeddings)."""
    from app.db.session import get_sessionmaker
    from app.models.skills import Skill
    from app.services import vectors
    from app.skills import integrity, loader, registry

    async def add() -> int:
        manifests = [_variant(s, t) for s in SUBJECTS for t in TASKS]
        vecs = await vectors.embed_documents([loader.embed_text(m) for m in manifests], [m["name"] for m in manifests])
        async with get_sessionmaker()() as db:
            for m, vec in zip(manifests, vecs, strict=True):
                data = skill_md(m, BASE_BODY).encode()
                (skills_dir / "custom" / f"{m['name']}.md").write_bytes(data)
                db.add(Skill(name=m["name"], version="1.0.0", title=m["title"], category="knowledge", builtin=False,
                             path=f"custom/{m['name']}.md", checksum=integrity.sha256(data), status="loaded",
                             enabled=True, manifest=m, checks=[], embedding=vec))
                registry.register_loaded(registry.LoadedSkill.build(manifest=m, body=BASE_BODY, checksum="",
                                                                    path=f"custom/{m['name']}.md"))
            await db.commit()
        return len(manifests)

    return run(add())


def _best(text: str, intents: set[str] | None = None, k: int = 3) -> list[str]:
    from app.services import planner

    return [s.name for s, _, _ in run(planner.retrieve_skills(text, intents or set(), k))]


def test_the_right_skill_is_found_among_hundreds_of_similar_ones(many):
    assert many == 240
    wrong = []
    for subject in SUBJECTS:
        for task in ("quiz", "shopping list", "repair guide"):
            found = _best(f"I would like a {task} on the subject of {subject}", {"web"})
            if not found or found[0] != f"{subject}-{task}".replace(" ", "-"):
                wrong.append((subject, task, found))
    assert not wrong, wrong


def test_without_the_embedder_words_and_triggers_still_find_it(many, monkeypatch):
    from app.services import vectors

    async def down(*_args, **_kwargs):
        return None

    monkeypatch.setattr(vectors, "embed_query", down)
    for text, name in (("make me a chess quiz", "chess-quiz"), ("fishing safety guide", "fishing-safety-guide"),
                       ("a timeline about astronomy please", "astronomy-timeline")):
        assert _best(text, {"web"})[0] == name


def test_a_shared_intent_does_not_outrank_the_meaning(skills_dir, monkeypatch):
    """The skill that fits has no trigger in the request; five others share the detected intent with it in common."""
    from app.skills import registry, selection

    names = ["right-one", *(f"other-{i}" for i in range(5))]
    for name in names:
        m = manifest(name=name, title=name, triggers={"keywords": [f"zz {name}"], "patterns": [],
                                                      "intents": [] if name == "right-one" else ["web"]})
        registry.register_loaded(registry.LoadedSkill.build(manifest=m, body=BASE_BODY, checksum="", path=""))

    class Row:
        def __init__(self, name: str) -> None:
            self.name = name

    async def search(*_args, **_kwargs):
        return [(Row("right-one"), 0.71), *((Row(n), 0.55) for n in names[1:])]

    async def all_names():
        return set(names)

    monkeypatch.setattr(selection, "bounded_search", search)
    monkeypatch.setattr("app.skills.loader.loaded_names_db", all_names)
    assert run(selection.retrieve("something about it", {"web"}))[0][0].name == "right-one"


def test_the_model_sees_a_few_skills_never_all_of_them(many):
    from types import SimpleNamespace

    from app.services import planner

    intent = planner.detect_intents("search the web and make a beekeeping quiz")
    plan = planner.PlanRun(SimpleNamespace(user_id=1), 1, 1, "search the web and make a beekeeping quiz", "medium", 3,
                           intent, [])
    plan.candidates = run(planner.retrieve_skills(plan.user_text, intent.names, k=3))
    prompt = plan.plan_messages()[0]["content"]
    names = [f"{s}-{t}".replace(" ", "-") for s in SUBJECTS for t in TASKS]
    named = [n for n in names if f"- {n}:" in prompt]
    assert "beekeeping-quiz" in named and len(named) <= 3 and len(prompt) <= 9000


def test_trigger_matching_stays_fast_with_hundreds_of_skills(many):
    from app.skills import registry

    text = "Please search the web for a good sourdough recipe and make a bread checklist from what you find there"
    registry.trigger_matches(text, {"web"})
    started = time.perf_counter()
    for _ in range(10):
        best = registry.trigger_matches(text, {"web"})
    assert best[0][0].name == "bread-checklist"
    assert (time.perf_counter() - started) / 10 < 0.1  # a few milliseconds; it runs for every chat message
