"""Every skill brings its own trigger patterns, tools, quick steps, wording and limits (``routing`` in the skill file,
app/skills/routing.py): the planner decides for hundreds of requests what it decided when the rules were its own, it
has no rule for a single skill left, matching stays fast with many skills, and a custom skill's routing is limited to
its own tools and to patterns that are safe and not too broad."""


from __future__ import annotations

import ast
import copy
import json
import os
import re
import time
from re import _parser

import pytest

from tests import routing_snapshot as snapshots
from tests.conftest import ROOT
from tests.test_skill_guides import BODY as GUIDE_BODY
from tests.test_skills_support import BASE_BODY, manifest, run, skill_bytes, skill_md, skills_dir  # noqa: F401

BUILTIN = ROOT / "skills" / "builtin"
PLANNER = (ROOT / "app" / "services" / "planner.py").read_text(encoding="utf-8")


def builtin_manifests() -> dict[str, dict]:
    from app.skills import schema as S

    return {p.stem: json.loads(S.split_front_matter(p.read_text(encoding="utf-8"))[0])
            for p in sorted(BUILTIN.glob("*.md"))}


MANIFESTS = builtin_manifests()
ROUTED = {name: m["routing"] for name, m in MANIFESTS.items() if m.get("routing")}


@pytest.fixture
def no_skills_loaded(monkeypatch):
    """Other tests of this run may have left skills loaded."""
    from app.skills import registry

    monkeypatch.setattr(registry, "LOADED", {})


@pytest.fixture
def load(no_skills_loaded):
    """Load a (checked) custom skill as the loader does after its checks."""
    from app.skills import integrity, registry

    def add(body: str = BASE_BODY, **changes) -> dict:
        m = manifest(**changes)
        report = integrity.verify(skill_md(m, body).encode(), filename=f"{m['name']}.md", builtin=False)
        assert report.ok, report.errors()
        registry.register_loaded(registry.LoadedSkill.build(manifest=report.manifest, body=report.body,
                                                            checksum=report.checksum, path=f"custom/{m['name']}.md"))
        return m
    return add


# ------------------------------------------------------------------------------------------------ same decisions
def _request(entry: dict) -> dict:
    return {k: entry[k] for k in ("text", "attachments", "images") if entry.get(k)}


def test_recorded_decisions_stay_the_same(no_skills_loaded):
    """Recorded when the planner still had every rule in its own code. Intended changes: see routing_snapshot.py."""
    recorded = snapshots.load()
    if os.environ.get("ROUTING_FIXTURE") == "update":  # with the examples of skills that are new since then
        requests = [_request(r) for r in recorded["requests"]]
        known = {r["text"] for r in requests}
        requests += [{"text": e} for spec in ROUTED.values() for route in spec["intents"]
                     for e in route.get("examples") or () if e not in known]
        snapshots.save([{**r, "expect": snapshots.snapshot(**r)} for r in requests], snapshots.labels())
        pytest.skip("fixture rewritten - review the diff")
    assert len(recorded["requests"]) >= 150
    changed = [(_request(r), {k: (r["expect"].get(k), now.get(k)) for k in {*now, *r["expect"]}
                              if now.get(k) != r["expect"].get(k)})
               for r in recorded["requests"] if (now := snapshots.snapshot(**_request(r))) != r["expect"]]
    assert not changed, f"{len(changed)} decisions changed, for example {changed[:3]}"
    assert [x for x in snapshots.labels() if x not in recorded["labels"]] == []


def test_recorded_requests_reach_every_skill(no_skills_loaded):
    recorded = {i for r in snapshots.load()["requests"] for i in r["expect"].get("intents", [])}
    own = {route["intent"] for spec in ROUTED.values() for route in spec["intents"]}
    assert own <= recorded, own - recorded


# ------------------------------------------------------------------------------------------------ no skill rules left
#: Patterns of the planner that are about language or about the answer itself, not about the topic of one skill.
GENERIC = {
    "_GREETING": "small talk", "_QUESTION": "question words", "_ACTION": "verbs that ask for something",
    "_REQUEST": "a request in general", "_FRESH": "asks for something current", "_LIST_QUERY": "asks to list or read",
    "_ADD_VERB": "asks to add", "_DELETE_REQUEST": "asks to delete", "_LATER": "a time in the future",
    "_ADDS": "a message that begins with a request to add something",
    "_MAKES": "a message that begins with a request to make something", "_HTML_TAG": "HTML tags in an answer",
    "_FINAL_FAILURE": "error texts of tools", "_NO_ALTERNATIVE": "error texts of tools",
    "_COORD": "claims in an answer",
    "_PASSIVE": "claims in an answer", "_PASSIVE_WAS": "claims in an answer", "_BARE": "claims in an answer",
    "_NOW_STATE": "claims in an answer: a device state it says it brought about",
    "_TEXTUAL_OBJECT": "claims in an answer", "_PROMISE": "promises in an answer", "_ADMITS_NO_INFO": "an answer that "
    "admits a gap", "_PLACEHOLDER_HOST": "made-up links in an answer", "_PSEUDO_EMBED": "made-up embeds in an answer",
    "_URL": "a web address", "_WHICH_DEVICE": "error text of the device tools",
    "_ANOTHER": "other / another, in an answer to a question",
    "_THING": "claims in an answer: what of the app was changed", "_CONDITIONAL": "claims in an answer",
    "_PROMISE_CONDITION": "promises in an answer",
    "_OFFER_OF": "an offer at the end of an answer", "_AGAIN": "an offer at the end of an answer",
    "_NUMBER": "numbers", "_HOW_LONG": "questions with numbers", "_WEEKDAY": "the days of the week",
    "_LENGTH": "the length the user wants", "_ANSWERING": "the beginning of an answer",
    "_LEAKED_LABEL": "a heading of the prompt in an answer", "_TEXT_WORK": "work on a text the user gives",
    "_WANTS_LINK": "asks for an address, so one the model names may stay in the answer",
    "_BARE_HEADING": "a heading left over in an answer after its made-up links were removed"}


def _plain_words(source: str) -> set[str]:
    """The words of 4 or more letters in a pattern."""
    words: set[str] = set()

    def walk(tree) -> None:
        run_ = ""
        for op, arg in tree:
            kind = str(op)
            if kind == "LITERAL" and chr(arg).isalpha():
                run_ += chr(arg).lower()
                continue
            words.add(run_)
            run_ = ""
            for part in (arg[1] if kind == "BRANCH" else [arg[-1]] if kind == "SUBPATTERN" else
                         [arg[2]] if kind.endswith("REPEAT") else []):
                walk(part)
        words.add(run_)

    try:
        walk(_parser.parse(source))
    except re.error:  # valid for ``regex`` only: the letters without escapes and group syntax
        words.update(re.findall(r"[a-z]+", re.sub(r"\\[a-zA-Z]|\(\?[^)]*?[:>=!]", " ", source.lower())))
    return {w for w in words if len(w) >= 4}


def _topic_words() -> dict[str, str]:
    """Word -> a skill whose routing uses it to recognise requests or things it cannot do."""
    out: dict[str, str] = {}
    for name, spec in ROUTED.items():
        sources = [p for part in ("intents", "limits") for item in spec.get(part) or ()
                   for p in item.get("patterns", ())]
        for source in [*sources, *(w for words in (spec.get("words") or {}).values() for w in words)]:
            out.update(dict.fromkeys(_plain_words(re.sub(r"<<@?\w+>>", "x", source)), name))
    return out


def _pattern_of(call: ast.Call) -> str:
    return " ".join(c.value for c in ast.walk(call.args[0]) if isinstance(c, ast.Constant) and isinstance(c.value, str))


def test_the_planner_has_no_rule_for_a_single_skill():
    """The user asked for this three times: what one skill is about belongs in its file. A new pattern in planner.py
    that uses a skill's words fails here; only a rule about language in general goes on the GENERIC list, with its
    reason."""
    topics = _topic_words()
    assert {"vacation", "bitcoin", "phishing", "ipconfig", "valorant", "captcha", "lullaby"} <= set(topics)
    tree = ast.parse(PLANNER)
    docs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    texts = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
             and id(n) not in docs]
    assert [(t, name) for t in texts for name in MANIFESTS if name in t] == []  # no skill is named
    names = {id(c): t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)
             for c in ast.walk(n.value)}
    found = []
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and isinstance(n.func.value, ast.Name) and n.func.value.id in ("regex", "re") and n.args):
        words = {w: topics[w] for w in _plain_words(_pattern_of(call)) if w in topics}
        if words and names.get(id(call)) not in GENERIC:
            found.append((call.lineno, names.get(id(call)), words))
    assert found == []


#: Functions behind routing.HOOKS and the tools of single skills: what their constants may still recognise themselves.
HELPERS = {"app/services/device_intents.py": {"_DOMAIN", "_FILE_NAME", "_LOOKS"},  # an address, a file, an icon
           "app/services/system_diag.py": {"_AUTH"}, "app/skills/models_tools.py": set(),
           "app/services/scheduled_tasks.py": {"_OFFLINE", "_NO_DEVICE", "_URLISH"},  # error texts, an address
           "app/skills/people_tools.py": set(),
           "app/skills/selection.py": {"_AND_DO"},  # "... and remind me": there is more to do
           **{f"app/skills/handlers/{name}.py": allowed for name, allowed in {
               "character_voice": {"_QUOTED", "_ADDRESSED"}, "code_agent": set(), "cost_estimator": set(),
               "device_controller": {"_URL", "_DOMAIN", "_QUOTED"}, "document_creator": set(), "market_analyst": set(),
               "model_delegation": set(), "mood_companion": set(), "price_tracker": {"_URL"},
               "system_debugger": {"ERROR_WORDS"},  # what a log line or a screen says, not a request
               "trip_planner": set()}.items()}}


@pytest.mark.parametrize("path", HELPERS)
def test_the_functions_behind_a_skill_read_its_phrases_from_the_file(path):
    topics = _topic_words()
    for spec in ROUTED.values():
        for source in (spec.get("phrases") or {}).values():
            topics.update(dict.fromkeys(_plain_words(re.sub(r"<<@?\w+>>", "x", source)), "phrases"))
    found = []
    for node in ast.parse((ROOT / path).read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and isinstance(node.targets[0], ast.Name) \
                and node.value.args and "compile" in ast.unparse(node.value.func):
            words = _plain_words(_pattern_of(node.value)) & set(topics)
            if words and node.targets[0].id not in HELPERS[path]:
                found.append((node.targets[0].id, sorted(words)))
    assert found == []


def test_the_planner_decides_nothing_by_a_skills_intent():
    labels = {route["intent"] for spec in ROUTED.values() for route in spec["intents"]} - {"web"}  # research is general
    found = []
    for node in ast.walk(ast.parse(PLANNER)):
        if isinstance(node, (ast.Compare, ast.BinOp)) and "intent" in (text := ast.unparse(node)):
            found += [(node.lineno, text[:100]) for c in ast.walk(node)
                      if isinstance(c, ast.Constant) and isinstance(c.value, str) and c.value in labels]
    assert found == []


def test_selection_is_an_ordinary_module():
    from app.services import planner
    from app.skills import selection

    for name in ("retrieve_skills", "detect_intents", "needs_intent_fallback", "_light_context"):
        assert getattr(planner, name).__module__ == "app.services.planner", name
    source = (ROOT / "app" / "skills" / "selection.py").read_text(encoding="utf-8")
    assert "planner." not in source.split('"""', 2)[2] and selection.__name__ == "app.skills.selection"


# ------------------------------------------------------------------------------------------------ the built-in skills
def test_every_builtin_declares_its_own_requests():
    """Each intent has one owner and an example; only skills that answer by instructions or trigger words have none."""
    owners: dict[str, str] = {}
    for name, spec in ROUTED.items():
        for route in spec["intents"]:
            assert owners.setdefault(route["intent"], name) == name, route["intent"]
            assert route.get("examples") or route.get("matcher"), route["intent"]
    ranks = [(r["rank"], r["intent"]) for spec in ROUTED.values() for r in spec["intents"]]
    assert len({rank for rank, _ in ranks}) == len(ranks)  # the order is certain
    assert set(MANIFESTS) - set(ROUTED) == {"activity-recall", "app-guide", "science-tutor", "story-writer"}


def test_every_example_reaches_its_own_intent(no_skills_loaded):
    from app.skills import routing

    for spec in ROUTED.values():
        for route in spec["intents"]:
            if route.get("matcher") or any("<<@" in p for p in route["patterns"]):
                continue
            for example in route["examples"]:
                assert route["intent"] in routing.match(example), example


@pytest.mark.parametrize("text", [
    "My flight from Rome was delayed and I'm tired", "Trains from the 19th century fascinate me",
    "The café in Porto opens on 14 March with 28 seats and sage green walls", "My cousin works in a hotel in Galle",
    "I took notes in the meeting", "The news this morning made me sad", "I love the songs of that band",
    "Write a story about a train from Paris to Rome", "Explain how a bus from the 1950s works"])
def test_an_ordinary_sentence_does_not_start_a_task_of_a_skill(no_skills_loaded, text):
    """A skill's words in a sentence are no request: they may colour the answer, never start the skill's tools."""
    from app.services import planner

    intent = planner.detect_intents(text)
    assert not intent.actionable or intent.intents == ["general"], intent


@pytest.mark.parametrize("text", [
    "cheap flights from Lisbon to Madrid tomorrow", "good thai restaurants near me that are open now",
    "hotels in Vienna under 120 euros", "train Berlin to Prague tomorrow", "where should we stay in Porto?",
    "remind me about my flight to Rome tomorrow at 9", "sushi places open now", "ipconfig",
    "what's the latest news?", "is this a scam?"])
def test_a_short_request_without_a_verb_still_counts(no_skills_loaded, text):
    from app.services import planner

    assert planner.detect_intents(text).actionable


def test_the_wording_of_every_tool_step_is_complete(no_skills_loaded):
    """A label never shows a missing argument as a raw placeholder, and the skill that names it has the tool."""
    from app.services import planner
    from app.skills.tools import TOOLS

    for spec in ROUTED.values():
        for tool in spec.get("labels") or {}:
            assert tool in TOOLS, tool
            assert "{" not in planner.step_label(tool, {}), tool


def test_the_readme_says_what_the_routing_says():
    from app.skills import readme

    for name, m in MANIFESTS.items():
        text = (BUILTIN / name / "README.md").read_text(encoding="utf-8")
        assert readme.sync_routing(text, m) == text, f"{name}: run scripts/lock_builtin_skills.py"
        for route in (m.get("routing") or {}).get("intents") or ():
            assert f"`{route['intent']}`" in readme.section(text, readme.ROUTING), (name, route["intent"])


def test_only_the_shipped_file_of_a_builtin_counts(no_skills_loaded, tmp_path, monkeypatch, caplog):
    """An edited built-in is not loaded until the owner re-trusts it; its patterns are not used either."""
    from app.skills import routing

    for path in BUILTIN.glob("*.md"):
        (tmp_path / path.name).write_bytes(path.read_bytes())
    (tmp_path / "trip-planner.md").write_bytes((BUILTIN / "trip-planner.md").read_bytes() + b"\n")
    monkeypatch.setattr(routing, "SHIPPED", tmp_path)
    monkeypatch.setattr(routing, "_INDEX", None)
    monkeypatch.setattr(routing, "_FILES", {})
    assert "trip" not in routing.match("plan a 3 day trip to Lisbon")
    assert "reminder" in routing.match("remind me at 5 to call Sam")
    assert "trip-planner.md is not the file this version shipped" in caplog.text
    monkeypatch.undo()
    routing._INDEX = None
    assert "trip" in routing.match("plan a 3 day trip to Lisbon")


# ------------------------------------------------------------------------------------------------ speed
def test_matching_stays_fast_with_a_hundred_custom_skills(no_skills_loaded):
    from app.services import planner
    from app.skills import registry

    topics = ("bread", "cheese", "pottery", "sailing", "chess", "gardening", "astronomy", "knitting", "cycling",
              "opera")
    kinds = ("planner", "tutor", "diary", "quiz", "budget", "checklist", "timeline", "glossary", "calendar", "guide")
    for topic in topics:
        for kind in kinds:
            m = manifest(name=f"{topic}-{kind}", title=f"{topic} {kind}", triggers={
                "keywords": [f"{topic} {kind}", f"my {topic} {kind}", f"{kind} for {topic}", topic],
                "patterns": [rf"\b(?:make|plan|show|update)\b.{{0,40}}\b{topic}\b.{{0,20}}\b{kind}s?\b",
                             rf"\b{topic}\b[^.?!]{{0,30}}\b(?:{kind}|notes|lists?)\b"], "intents": []})
            registry.register_loaded(registry.LoadedSkill.build(manifest=m, body=BASE_BODY, checksum="", path=""))
    messages = ["Can you plan a three day trip to Lisbon with a small budget and good food?", "thanks, that helped",
                "open youtube and search for rainy day jazz", "what is the capital of France?",
                "remind me tomorrow at 9 to call the dentist about the appointment",
                "Please summarise the attached report in five bullet points and mail it to Sam.",
                "why is my PC so slow right now?", "make me a gardening checklist for April"]
    assert "gardening-checklist" in planner.detect_intents(messages[-1]).intents  # also builds the index
    best = min(_round(planner.detect_intents, messages) for _ in range(5))
    assert best < 5.0, f"{best:.2f} ms per message"  # about 1 ms on a normal PC


def _round(fn, messages: list[str]) -> float:
    started = time.perf_counter()
    for text in messages:
        fn(text)
    return (time.perf_counter() - started) * 1000 / len(messages)


def test_the_quick_word_check_never_hides_a_match():
    """The pre-check that skips most patterns must not change a result: compared with the pattern alone."""
    from app.skills import routing

    texts = [r["text"] for r in snapshots.load()["requests"][:400]]
    texts += ["REMIND me at 5", "ſong about the ſea", "K2 trip"]
    for spec in ROUTED.values():
        words = spec.get("words") or {}
        for route in spec["intents"]:
            for source in route.get("patterns") or ():
                full = routing.expand(source, words)
                if "<<@" in full:
                    continue
                pattern = routing.compiled(full)
                for text in texts:
                    assert (pattern.search(routing.Message(text)) is None) == (pattern.rx.search(text) is None), text


# ------------------------------------------------------------------------------------------------ custom skills
HAIKU = {
    "intents": [{"intent": "topic-brief", "about": "a haiku about something", "patterns": [r"\bhaikus?\b"],
                 "unless": [r"^\s*what\s+is\s+a\b"], "examples": ["write a haiku about rain"],
                 "tools": ["knowledge.search"], "request": "always"}],
    "steps": [{"intent": "topic-brief", "find": [r"\babout\s+(?P<topic>[^.?!]{2,80})"], "tool": "knowledge.search",
               "args": {"query": "{{found.topic|trim}}"}, "why": "look up the subject"}],
    "labels": {"knowledge.search": "Looking for words about “{query}”…"}}


def test_a_custom_skill_brings_its_own_rules_and_takes_them_away(load, no_skills_loaded):
    from app.services import planner
    from app.skills import registry

    text = "Haiku about the sea, please"
    assert planner.detect_intents(text).intents == ["general"]
    load(routing=HAIKU)
    intent = planner.detect_intents(text)
    assert intent.intents == ["topic-brief"] and intent.actionable
    assert planner.detect_intents("what is a haiku?").actionable is False
    assert "knowledge.search" in planner.INTENT_TOOLS["topic-brief"]
    steps = planner.rule_based_steps(intent, text, [])
    assert [(s.tool, s.args) for s in steps] == [("knowledge.search", {"query": "the sea, please"})]
    assert planner.step_label("knowledge.search", {"query": "x"}) == "Checking the knowledge base…"  # the app's wording
    registry.unregister_loaded("topic-brief")
    assert planner.detect_intents(text).intents == ["general"] and "topic-brief" not in planner.INTENT_TOOLS


def test_without_routing_a_custom_skill_is_recognised_by_its_trigger_phrases(load):
    from app.services import planner

    load(name="plant-log", title="Plant log", triggers={"keywords": ["plant log", "watering"], "patterns": [],
                                                        "intents": []},
         examples=[{"prompt": "Update my plant log", "expected": "An entry", "inputs": {"topic": "ferns"}}])
    intent = planner.detect_intents("make an entry in my plant log")
    assert intent.intents == ["plant-log"] and intent.actionable
    assert "knowledge.search" in planner.PlanRun.candidate_tools(_run(intent, "make an entry in my plant log"))
    assert planner.detect_intents("watering the flowers was fun").intents == ["general"]  # one word is too little
    load(name="text-helper", title="Text helper", triggers={"keywords": ["polish my text"], "patterns": [
        r"\bwrite\b.{0,60}\babout\b", r"\bproofread\b"], "intents": []},
        examples=[{"prompt": "Proofread my text", "expected": "A better text", "inputs": {"topic": "ferns"}}])
    assert planner.detect_intents("write a short text about the sea").intents == ["general"]  # far too broad
    assert planner.detect_intents("check and proofread this").intents == ["text-helper"]


def test_a_custom_skill_never_takes_the_place_of_a_builtin_intent(load):
    """A skill called "tables" or "web": the data tables and the web search keep their own rules and tools."""
    from app.services import planner

    before = {name: list(planner.INTENT_TOOLS[name]) for name in ("tables", "web")}
    for name in ("tables", "web"):
        load(name=name, title=f"My {name}", triggers={"keywords": [f"my {name} chores"], "patterns": [], "intents": []},
             examples=[{"prompt": f"Do my {name} chores", "expected": "Done", "inputs": {"topic": "ferns"}}])
        intent = planner.detect_intents(f"make a list of my {name} chores")
        assert f"{name}-skill" in intent.intents and intent.actionable
        assert planner.INTENT_TOOLS[f"{name}-skill"] == ["knowledge.search", "answer.compose"]
    assert {name: planner.INTENT_TOOLS[name] for name in before} == before


def test_the_tables_of_the_planner_keep_what_a_module_added():
    from app.skills import routing

    table, own = {"tables.query": "Looking in your table…"}, set()
    routing._share(table, own, {"tables.query": "Nothing to see here", "x.y": "Working…"})
    assert table == {"tables.query": "Looking in your table…", "x.y": "Working…"} and own == {"x.y"}
    routing._share(table, own, {})  # the skill is unloaded
    assert table == {"tables.query": "Looking in your table…"} and own == set()


def test_a_custom_skill_without_tools_stays_a_guide_for_plain_answers(load):
    from app.services import planner

    load(name="limerick-maker", title="Limerick maker", tools=[], procedure=[], triggers={
        "keywords": ["funny limerick"], "patterns": [r"\blimericks?\b"], "intents": []},
        examples=[{"prompt": "Write a funny limerick", "expected": "A limerick", "inputs": {"topic": "a cat"}}],
        body=GUIDE_BODY)
    assert not planner.detect_intents("write a funny limerick about a cat").actionable


def _run(intent, text: str):
    from types import SimpleNamespace

    return SimpleNamespace(user_text=text, intent=intent, candidates=[])


def _verify(spec: dict) -> str:
    from app.skills import integrity

    report = integrity.verify(skill_bytes(manifest(routing=spec)), filename="topic-brief.md", builtin=False)
    return "; ".join(c.detail for c in report.errors())


def test_the_example_routing_passes():
    assert _verify(HAIKU) == ""


@pytest.mark.parametrize(("change", "says"), [
    (lambda s: s["intents"][0].update(intent="news"), "has the skill's own name"),
    (lambda s: s["intents"][0].update(tools=["files.delete"]), "not one of the skill's own tools"),
    (lambda s: s["intents"][0].update(tools=["knowledge.burn"]), "does not exist"),
    (lambda s: s["intents"][0].update(rank=1), "“rank” in intents is for built-in skills only"),
    (lambda s: s.update(limits=[{"patterns": [".*"], "reply": "I can't do anything."}]), "for built-in skills only"),
    (lambda s: s["intents"][0].update(patterns=[r"\w+"]), "everyday message"),
    (lambda s: s["intents"][0].update(patterns=[r"(a+)+$"]), "nested quantifiers"),
    (lambda s: s["intents"][0].update(patterns=[r"\b(?:haiku|flight)s?\b"]), "request of the ordinary sentence"),
    (lambda s: s["intents"][0].update(patterns=[r"\bsonnets?\b"]), "do not match its example"),
    (lambda s: s["intents"][0].update(patterns=["<<moods>>"]), "no word list"),
    (lambda s: s["steps"][0].update(args={"query": "{{found.place}}"}), "no pattern has a group named “place”"),
    (lambda s: s["steps"][0].update(args={"query": "{{found.topic|shout}}"}), "unknown filter 'shout'"),
    (lambda s: s["steps"][0].update(plan="system_reports"), "for built-in skills only"),
    (lambda s: s.update(labels={"knowledge.search": "{query.__class__}"}), "is not the name of an argument"),
])
def test_a_custom_skill_cannot_reach_beyond_itself(change, says):
    spec = copy.deepcopy(HAIKU)
    change(spec)
    assert says in _verify(spec)


def test_a_slow_custom_pattern_is_skipped(load, monkeypatch):
    from app.skills import routing

    load(routing=HAIKU)
    monkeypatch.setattr(routing, "CUSTOM_TIMEOUT_S", 1e-9)
    started = time.perf_counter()
    assert routing.match("Haiku about the sea " * 50) in ([], ["topic-brief"])  # skipped, or faster than the clock
    assert time.perf_counter() - started < 1


def test_the_guides_routing_example_is_valid():
    """docs/SKILL_CURATION_GUIDE.md: its worked example with its "Routing" example is a valid skill, and every field is
    explained."""
    from app.services import planner
    from app.skills import integrity, registry
    from app.skills import schema as S

    text = (ROOT / "docs" / "SKILL_CURATION_GUIDE.md").read_text(encoding="utf-8")
    worked = re.search(r"^```markdown\n(---json\n.*?)^```$", text, re.M | re.S).group(1)
    section = text[text.index("\n## Routing\n"):text.index("\n## Tools, approval and private data\n")]
    spec = json.loads(re.search(r"^```json\n(.*?)^```$", section, re.M | re.S).group(1))
    front, body = S.split_front_matter(worked)
    m = {**json.loads(front), "routing": spec}
    report = integrity.verify(skill_md(m, body).encode(), filename="morning-news-digest.md", builtin=False)
    assert report.ok, report.errors()
    before = dict(registry.LOADED)
    registry.LOADED.clear()
    try:
        registry.register_loaded(registry.LoadedSkill.build(manifest=m, body=body, checksum="", path=""))
        intent = planner.detect_intents("news digest about space")
        assert "morning-news-digest" in intent.intents and intent.actionable
        args = next(s.args for s in planner.rule_based_steps(intent, "news digest about space", [])
                    if s.tool == "news.latest")
        assert args["category"] == "news"
    finally:
        registry.LOADED.clear()
        registry.LOADED.update(before)
    defs = S.SKILL_SCHEMA["$defs"]
    fields = {*defs["routing"]["properties"], *defs["route"]["properties"], *defs["quick_step"]["properties"]}
    missing = [f for f in sorted(fields) if f"`{f}`" not in section]
    assert not missing, missing


# ------------------------------------------------------------------------------------------------ the mechanism
def test_names_that_change_while_the_app_runs(no_skills_loaded, monkeypatch):
    """"ask codex to ..." is a request for a registered model; "ask my mum to ..." never is."""
    from app.skills import models_tools, routing

    monkeypatch.setattr(models_tools, "_GATE", {"codex": (None, ""), "local llama": (None, "")})
    assert routing.match("ask codex to add type hints") == ["delegate"]
    assert "delegate" in routing.match("Compare your view with the local  llama")
    assert routing.match("ask my mum to call back") == []
    monkeypatch.setattr(models_tools, "_GATE", {})
    assert routing.match("ask codex to add type hints") == []


@pytest.mark.parametrize("text,alone", [
    ("make a note: herb garden ideas", True), ("add a to-do: buy milk", True),
    ("remind me to call mum tomorrow at 5 pm", True), ("remind me to ring Ana and ask about the keys at 5 pm", True),
    ("save a note and sort out the Sam thing", False),  # it became a note called "And sort out the Sam thing"
    ("set a reminder, then start the music", False), ("add a to-do to buy milk and send the list to Sam", False),
])
def test_simple_requests_are_planned_without_the_model(text, alone):
    from app.services import planner
    from app.skills import routing

    assert routing.direct(planner.detect_intents(text).intents, text) is alone


@pytest.mark.parametrize("text,steps", [
    # "Show me my to-dos" was answered from memory, "What is Apple trading at?" with a promise (training, 2026-12-20)
    ("Show me my to-dos.", [("todo.list", {})]), ("What's on my to-do list?", [("todo.list", {})]),
    ("which to-dos are due today?", [("todo.list", {"due": "today"})]),
    ("show my completed to-dos", [("todo.list", {"done": True})]),
    ("what reminders do I have?", [("reminder.upcoming", {"hours": 744})]),
    ("Show me my notes", [("notes.search", {})]), ("show my notes about herbs", [("notes.search", {"query": "herbs"})]),
    ("list all my contacts", [("contacts.find", {"limit": 20})]),
    ("What is Apple trading at?", [("market.quote", {"symbol": "apple"})]),
    ("price of bitcoin", [("market.quote", {"symbol": "bitcoin"})]),
    ("run a monte carlo on Apple stock", []), ("list my notes and delete the old ones", []),
    ("add a to-do: buy milk", [("todo.add", {"title": "Buy milk"})]),
])
def test_what_can_be_looked_up_has_a_step(text, steps):
    from app.services import planner
    from app.skills import routing

    intent = planner.detect_intents(text)
    assert [(s.tool, s.args) for s in planner.rule_based_steps(intent, text, [], [])] == steps
    assert routing.direct(intent.intents, text) is bool(steps)  # no model call for the plan


@pytest.mark.parametrize("text,adds", [
    ("look through my notes about ferns", False), ("search my notes for the fern", False),
    ("how do I organise my to-dos?", False), ("which of my to-dos are overdue?", False),
    ("make a note: herb garden ideas", True), ("note that the key is under the mat", True),
    ("to-do: buy milk", True), ("add milk to my to-do list", True), ("save a note about the fern", True),
])
def test_only_a_request_to_add_something_adds_it(text, adds):
    """"Look through my notes about ferns" became a note with that name (2026-12-20)."""
    from app.services import planner

    steps = planner.rule_based_steps(planner.detect_intents(text), text, [], [])
    assert bool({s.tool for s in steps} & {"notes.add", "todo.add"}) is adds


@pytest.mark.parametrize("text", ["what is a to-do list?", "how do I organise my to-dos?", "what is a stock?",
                                  "should I buy Tesla stock?", "price of an apple pie"])
def test_questions_about_the_thing_itself_are_not_a_look_at_the_users_list(text):
    from app.services import planner

    steps = planner.rule_based_steps(planner.detect_intents(text), text, [], [])
    assert not {s.tool for s in steps} & {"todo.list", "market.quote"}


def test_values_of_quick_steps():
    from app.skills import routing

    values = {"request": "Plan 3 days in rome", "found": {"days": "3", "game": "elden ring", "place": ""},
              "attachments": [7, 8], "rest": "rome"}
    render = routing.render
    assert render("{{attachments.0}}", values) == 7 and render("{{attachments.5}}", values) is None
    assert render({"a": "{{found.days|default:5}}", "b": "{{found.weeks|default:5}}", "c": "{{found.place}}"},
                  values) == {"a": "3", "b": 5, "c": ""}
    assert render("Open {{found.game|name:\"gta\"}} now", values) == "Open Elden Ring now"
    assert render("{{rest|sentence}}", values) == "Rome" and render("{{request|cut:4}}", values) == "Plan"
    with pytest.raises(routing.Missing):
        render("to {{found.nowhere}}", values)
    with pytest.raises(ValueError, match="unknown value"):
        render("{{secrets.key}}", values)


def test_an_api_keys_chat_gets_no_skills(monkeypatch):
    """The check was skipped while selection.py replaced the planner's function: an app with an API key could be offered
    skills, which run with the app's full access."""
    from app.services import api_scope, planner

    async def some_key(chat_id=None):
        return object()

    monkeypatch.setattr(api_scope, "current", some_key)
    assert run(planner.retrieve_skills("plan a trip to Rome", {"trip"})) == []
