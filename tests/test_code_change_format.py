# ruff: noqa: F811 - pytest fixtures imported from tests/test_code_support.py
"""The coding model writes plain file blocks, and a change survives a cut-off answer.

One unescaped quote in a JSON object of whole files threw away 27 minutes of writing, a step was ended after 30 minutes,
and its task then stayed "fixing" for ever (training, 2026-12-20)."""

from __future__ import annotations

from typing import Any

from app.services.code import change_format as cf
from tests.conftest import drain_jobs
from tests.test_code_agent import BUGGY, FIXED, _approve, _events, _start, _task
from tests.test_code_support import (  # noqa: F401 - fixtures
    _restore_legal_acceptance,
    code_client,
    code_llm,
    fake_sandbox,
    gate_go,
    make_project,
    run,
)

QUOTES = 'NAME = "it\'s \\"here\\""\nROWS = [row[0] for row in table]\nPATTERN = r"\\d+\\s"\n'


def test_files_are_taken_exactly_as_written():
    part = cf.parse(f'Here is the change:\n<file path="src/a.py">\n{QUOTES}</file>\n\n<file path="b.txt">\none line\n'
                    '</file>\n<delete path="old.py"/>\n<run>python -m pytest -q</run>\n<done/>\n')
    assert part.files == {"src/a.py": QUOTES, "b.txt": "one line\n"}
    assert part.deletes == ["old.py"] and part.commands == ["python -m pytest -q"] and part.done and not part.open_path


def test_small_slips_of_the_form_are_understood():
    fenced = cf.parse("<file path='a.py'>\n```python\nX = 1\n```\n</file>\n<done />")
    assert fenced.files == {"a.py": "X = 1\n"} and fenced.done
    tight = cf.parse('<file path="a.py">X = 1</file>\n<file path="b.py">\ndef f():\n    return 1</file>\n<done></done>')
    assert tight.files == {"a.py": "X = 1\n", "b.py": "def f():\n    return 1\n"} and tight.done
    readme = cf.parse('<file path="README.md">\nUse it:\n\n```\npython a.py\n```\n</file>\n<done/>')
    assert readme.files["README.md"] == "Use it:\n\n```\npython a.py\n```\n"  # a fence inside a file is its content
    old = cf.parse('{"files": [{"path": "a.py", "content": "X = 1\\n"}], "commands": ["pytest"], "done": true}')
    assert old.json and old.files == {"a.py": "X = 1\n"} and old.commands == ["pytest"] and old.done
    assert cf.parse("I would change the function add().").empty()


def _ask(answers: list[str]) -> tuple[dict[str, Any], list[tuple[dict[str, str], str]]]:
    asked: list[tuple[dict[str, str], str]] = []

    async def request(files: dict[str, str], more: str) -> tuple[str, str | None]:
        asked.append((dict(files), more))
        return answers[len(asked) - 1], "fake"

    change, provider = run(cf.ask(request))
    assert provider == "fake"
    return change, asked


LINES = [f"line_{i} = {i}" for i in range(40)]


def test_an_answer_that_was_cut_off_goes_on_where_it_stopped():
    whole = '<file path="a.py">\nX = 1\n</file>\n<file path="big.py">\n' + "\n".join(LINES)
    cut = whole[: whole.index("line_20") + 4]  # in the middle of a line
    rest = "\n".join(LINES[18:]) + "\n</file>\n<run>pytest -q</run>\n<done/>"  # it repeats two lines it had written
    change, asked = _ask([cut, rest])
    assert change["done"] and change["commands"] == ["pytest -q"]
    assert {f["path"]: f["content"] for f in change["files"]} == {"a.py": "X = 1\n", "big.py": "\n".join(LINES) + "\n"}
    files, more = asked[1]
    assert files == {"a.py": "X = 1\n"} and "cut off inside big.py" in more and "line_19 = 19" in more
    assert "line_20" not in more  # half a line is written again


def test_a_file_that_is_begun_again_replaces_its_first_half():
    change, _ = _ask(['<file path="a.py">\nX = 1\nY = 2\nZ', '<file path="a.py">\nX = 9\n</file>\n<done/>'])
    assert change["files"] == [{"path": "a.py", "content": "X = 9\n"}] and change["done"]


def test_a_change_without_an_end_is_asked_for_it_and_never_taken_as_complete():
    change, asked = _ask(['<file path="a.py">\nX = 1\n</file>', "<done/>"])
    assert change["done"] and len(change["files"]) == 1 and "end with <done/>" in asked[1][1]
    unfinished, asked = _ask(['<file path="a.py">\nX = 1\n</file>', "I am done."])
    assert not unfinished["done"] and len(asked) == 2  # the agent rejects it: all or nothing


def test_a_cut_change_is_proposed_whole(code_client, make_project, code_llm, fake_sandbox, gate_go):
    p = make_project("Cut", {"app.py": BUGGY})
    begun = f'<file path="app.py">\n{FIXED}</file>\n<file path="notes.py">\n' + "\n".join(LINES[:30]) + "\nli"
    code_llm.changes = [begun, "\n".join(LINES[30:]) + "\n</file>\n<run>python -m pytest -q</run>\n<done/>"]
    task = _start(code_client, p["id"])
    drain_jobs()
    shown = _task(code_client, task["id"])
    assert shown["status"] == "awaiting", shown
    _approve(code_client, shown["approval_id"])
    drain_jobs()
    assert (p["base"] / "app.py").read_text() == FIXED
    assert (p["base"] / "notes.py").read_text() == "\n".join(LINES) + "\n"


def test_only_the_file_that_does_not_parse_is_written_again(code_client, make_project, code_llm, fake_sandbox, gate_go):
    p = make_project("Repair", {"app.py": BUGGY})
    code_llm.changes = [f'<file path="app.py">\n{FIXED}</file>\n<file path="b.py">\ndef broken(:\n</file>\n'
                        "<run>pytest -q</run>\n<done/>", '<file path="b.py">\nB = 2\n</file>\n<done/>']
    task = _start(code_client, p["id"])
    drain_jobs()
    shown = _task(code_client, task["id"])
    assert shown["status"] == "awaiting" and "repair" in [e["kind"] for e in _events(code_client, task["id"])]
    last = [c for c in code_llm.calls if "coding half" in c["system"]][-1]["messages"]
    assert "app.py (written by you in this change)" in last[1]["content"] and "do not parse" in last[-1]["content"]
    _approve(code_client, shown["approval_id"])
    drain_jobs()
    assert (p["base"] / "app.py").read_text() == FIXED and (p["base"] / "b.py").read_text() == "B = 2\n"


def test_a_step_that_ran_out_of_time_ends_its_task(code_client, make_project, code_llm, fake_sandbox, gate_go):
    from app.models.jobs import Job
    from app.services.code import agent
    from app.services.code import limits as L

    assert L.STEP_TIMEOUT_S >= 3600  # a change can take an hour on the processor
    p = make_project("Slow", {"app.py": BUGGY})
    code_llm.changes = [{"files": [{"path": "app.py", "content": FIXED}], "done": True}]
    task = _start(code_client, p["id"])  # its job never runs in this test

    def ended(status: str, message: str) -> str:
        run(agent._step_ended(Job(id="x", kind="code.task.step", payload={"task_id": task["id"]}), status, message))
        return _task(code_client, task["id"])["status"]

    assert ended("cancelled", "stopped") == "queued" and ended("dead", "Elvin Ace was restarted") == "queued"
    assert ended("failed", "The coding step failed (it took too long) - try again.") == "failed"
    assert "took too long" in str(_task(code_client, task["id"])["summary"]) or _events(code_client, task["id"])


def test_the_model_sees_whole_files_and_knows_when_it_does_not(tmp_path):
    from app.services.code import agent

    text = "\n".join(f"value_{i} = {i}" for i in range(900)) + "\n"  # 15 KB: 6 KB of it were shown
    (tmp_path / "big.py").write_text(text, encoding="utf-8", newline="\n")
    plan = {"files": [{"path": "big.py"}]}
    cut: set[str] = set()
    assert text in agent.gather_context(tmp_path, prompt="", plan=plan, budget=24_000, cut=cut) and not cut
    shown = agent.gather_context(tmp_path, prompt="", plan=plan, budget=9000, cut=cut)
    assert cut == {"big.py"} and "leave this file as it is" in shown


def test_a_file_keeps_its_line_ends(tmp_path):
    from app.services.code import agent

    (tmp_path / "dos.py").write_bytes(b"A = 1\r\nB = 2\r\n")
    (tmp_path / "unix.py").write_bytes(b"A = 1\nB = 2\n")
    files = [{"path": p, "content": "A = 1\nB = 3\n"} for p in ("dos.py", "unix.py", "new.py")]
    agent.keep_line_ends(tmp_path, files)
    assert [f["content"] for f in files] == ["A = 1\r\nB = 3\r\n", "A = 1\nB = 3\n", "A = 1\nB = 3\n"]
    assert "\r" not in agent.gather_context(tmp_path, prompt="dos.py", plan={})
