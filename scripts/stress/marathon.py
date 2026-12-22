"""Hours-long tasks inside the AI soak test: does the AI hold up with the context? (the user's request)

* :class:`ChatMarathon` - one chat that lives for the whole run. Every few minutes it gets the next step of the same
  project (planning an invented café). Facts are planted in the first message, one is changed half-way, and later steps
  ask for them again - after hours and many messages, when the app has summarised the start of the chat. The last step
  asks for every decision.
* :class:`CodeMarathon` - one large job for the coding agent in the last part of the run (the ordinary exercises pause
  while Qwen has the GPU): build a small command-line app with tests and fix it until they pass.

Everything it creates is named ``soak-test ...`` and removed afterwards; results go to marathon.json and summary.md."""

from __future__ import annotations

import json
import re
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from soak_cases import MARK, Reply

FACTS = {"name": r"juniper", "city": r"\bporto\b", "opening date": r"14(?:th)?\s+(?:of\s+)?march|march\s+14",
         "seats": r"\b28\b", "signature drink": r"cardamom\s+cold\s+brew", "colour": r"sage"}
BUDGET_OLD, BUDGET_NEW = r"42[,. ]?000", r"45[,. ]?500"
RECALL_ALL = [(name, rx) for name, rx in FACTS.items()] + [("budget (the updated one)", BUDGET_NEW)]
#: (prompt, facts the answer must hold); "new" = the updated budget, "budget" = the first one
STEPS: list[tuple[str, list[str]]] = [
    ("Let's plan a small café together in this chat over the next hours, one step at a time. Decisions so far: name "
     "Café Juniper, city Porto, opening date 14 March 2027, total budget $42,000, 28 seats, signature drink cardamom "
     "cold brew, brand colour sage green. Confirm them briefly and suggest what to plan first.", ["name"]),
    ("Draft the menu: 8 drinks and 6 snacks, including our signature drink.", ["signature drink"]),
    ("Split our total budget into 6 categories with amounts that add up to it.", ["budget"]),
    ("Write a one-paragraph brand story for the café.", ["name"]),
    ("Plan the weekly staff rota for our number of seats.", []),
    ("What's our opening date, and what should be ready a month before it?", ["opening date"]),
    ("Suggest three slogans that mention our signature drink.", ["signature drink"]),
    ("Change of plan: the total budget is now $45,500. Update the split.", ["new"]),
    ("List the five biggest risks of this project and how to reduce each one.", []),
    ("Write the launch-day checklist.", []),
    ("Remind me: which brand colour and how many seats did we decide on?", ["colour", "seats"]),
    ("Draft the launch post for social media, with the date and the city.", ["opening date", "city"]),
    ("Make a list of supplier categories with what to ask each one.", []),
    ("What is our total budget now?", ["new"]),
    ("Write five questions and answers for our customers' FAQ.", []),
    ("Plan a three-month social media calendar after the opening.", []),
    ("What exactly is our signature drink, and what did we name the café?", ["signature drink", "name"]),
    ("Suggest an opening week special that fits our menu and budget.", []),
    ("Which city is it in again, and when do we open?", ["city", "opening date"]),
    ("Write the hiring ad for our first two baristas.", ["name"]),
]
FINAL = ("Summarise every decision we made in this chat: name, city, opening date, total budget, number of seats, "
         "signature drink and brand colour.")
CODE_TASK = (
    "Build a command-line inventory manager in Python using only the standard library and SQLite. Commands: add, "
    "remove, update, list, search, report (totals per category), export to CSV and import from CSV, each with clear "
    "help and input validation. Write unit tests with pytest for every command, including edge cases (unknown item, "
    "negative quantity, duplicate name, empty CSV). Add a README with examples. Work in steps: design the data model, "
    "implement, run the tests, and keep fixing until all tests pass.")


def facts_missing(text: str, facts: list[str]) -> list[str]:
    """Which planted facts the answer should hold but does not (also: still the old budget after the change)."""
    missing = []
    for fact in facts:
        if fact == "new":
            if not re.search(BUDGET_NEW, text):
                missing.append("the updated budget $45,500")
            elif re.search(BUDGET_OLD, text) and not re.search(r"(?i)previous|old|was|original|from", text):
                missing.append("uses the old budget $42,000")
        elif fact == "budget":
            if not re.search(BUDGET_OLD, text):
                missing.append("the budget $42,000")
        elif not re.search(FACTS[fact], text, re.I):
            missing.append(fact)
    return missing


class ChatMarathon:
    """Steps spread evenly over ``span_s``, then the final recall."""

    def __init__(self, soak: Any, span_s: float) -> None:
        self.soak, self.span_s = soak, span_s
        self.rows: list[dict[str, Any]] = []
        self.thread = threading.Thread(target=self._guarded, name="chat-marathon", daemon=True)

    def _guarded(self) -> None:
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001 - the marathon must never end the run
            self.rows.append({"step": "crashed", "pass": False, "failures": [f"{type(exc).__name__}: {exc}"],
                              "trace": traceback.format_exc()[-800:]})
            self.soak.log({"kind": "marathon", "case": "cafe_project", "pass": False,
                           "failures": [f"crashed: {type(exc).__name__}"], "step": "crashed"})

    def _run(self) -> None:
        from ai_soak import Api

        # the shared sign-in, and the means to renew it: the app keeps 10 sessions, so newer ones signed this one out
        # between two steps. Without a password it could not come back, and the conversation ended after an hour
        # (2026-12-20)
        main = self.soak.session
        api = Api(self.soak.args.host, main.user, main.password)
        api.s.cookies.update(main.s.cookies)
        api.csrf = main.csrf
        chat_id = self.soak.new_chat(api, "marathon: café project")
        start = time.monotonic()
        steps = [*STEPS, (FINAL, ["all"])]
        for i, (prompt, facts) in enumerate(steps):
            due = start + self.span_s * i / (len(steps) - 1)
            while time.monotonic() < due and not self.soak.stopping():
                time.sleep(5)
            while self.soak.paused and not self.soak.stopping():  # the coding marathon has the GPU
                time.sleep(5)
            last = i == len(steps) - 1
            if self.soak.stopping() and not last:
                i = len(steps) - 1
                prompt, facts = steps[-1]
            reply: Reply = self.soak.ask(api, chat_id, prompt, self.soak.args.effort, 600)
            wanted = [name for name, _rx in RECALL_ALL[:-1]] + ["new"] if "all" in facts else facts
            missing = facts_missing(reply.text, wanted) if reply.status == "done" else [f"status {reply.status}"]
            row = {"step": i + 1, "hours": round((time.monotonic() - start) / 3600, 2), "prompt": prompt[:100],
                   "pass": not missing, "failures": missing, "seconds": reply.seconds, "answer": reply.text[:600]}
            self.rows.append(row)
            self.soak.log({"kind": "marathon", "case": "cafe_project", "pass": not missing, "failures": missing,
                           "step": i + 1})
            if last or (self.soak.stopping() and i == len(steps) - 1):
                break
        self.soak.chat_ids.add(chat_id)  # removed with the soak's other chats unless something failed

    def summary(self) -> str:
        done = [r for r in self.rows if isinstance(r.get("step"), int)]
        ok = sum(1 for r in done if r["pass"])
        lines = [f"- One chat over {max((r['hours'] for r in done), default=0)} h: {ok} of {len(done)} steps kept the "
                 "facts."]
        lines += [f"  - step {r['step']} ({r['hours']} h): {', '.join(r['failures'])}" for r in done if not r["pass"]]
        return "\n".join(lines)


class CodeMarathon:
    """A long coding job for the coding agent, then its project is removed."""

    def __init__(self, soak: Any, budget_s: float) -> None:
        self.soak, self.budget_s = soak, budget_s
        self.result: dict[str, Any] = {"pass": False, "note": "not run"}

    def run(self, api: Any) -> None:
        self.soak.paused = True  # Qwen needs the whole GPU; ordinary exercises would only time out
        started = time.monotonic()
        project = None
        try:
            project = api.json("POST", "/api/projects", json={
                "name": f"{MARK} inventory", "description": "AI soak test: long coding task", "color": "#7c5cff",
                "icon": "code"})
            if not project:
                self.result = {"pass": False, "note": "could not create the project"}
                return
            task = api.json("POST", f"/api/code/projects/{project['id']}/tasks", json={
                "prompt": CODE_TASK, "effort": "high"})
            if not task or not task.get("id"):
                self.result = {"pass": False, "note": f"could not start the task: {str(task)[:200]}"}
                return
            approvals = 0
            while time.monotonic() - started < self.budget_s and not self.soak.stopping():
                time.sleep(30)
                state = api.json("GET", f"/api/code/tasks/{task['id']}") or {}
                if state.get("status") == "awaiting" and approvals < 10:  # its own new project: apply the changes
                    approvals += 1
                    api.req("POST", f"/api/code/tasks/{task['id']}/decide", json={"approve": True}, ok=(200, 409))
                elif state.get("status") in ("done", "failed", "error", "stopped", "cancelled"):
                    break
            else:
                state = api.json("GET", f"/api/code/tasks/{task['id']}") or {}
            events = api.json("GET", f"/api/code/tasks/{task['id']}/events", params={"limit": 500}) or {}
            text = json.dumps(events, ensure_ascii=False)
            tree = api.json("GET", f"/api/code/projects/{project['id']}/tree") or {}
            files = re.findall(r'"path":\s*"([^"]+)"', json.dumps(tree))
            passed = re.findall(r"(\d+) passed(?:, (\d+) failed)?", text)
            last = passed[-1] if passed else None
            ok = state.get("status") == "done" and last is not None and not last[1]
            tests = f"{last[0]} passed, {last[1] or 0} failed" if last else "no test run seen"
            self.result = {"pass": ok, "status": state.get("status"), "files": files[:40], "tests": tests,
                           "minutes": round((time.monotonic() - started) / 60), "approvals": approvals}
        except Exception as exc:  # noqa: BLE001 - a failed job is a result, not the end of the run
            self.result = {"pass": False, "note": f"{type(exc).__name__}: {exc}",
                           "trace": traceback.format_exc()[-800:]}
        finally:
            if project:
                api.req("POST", f"/api/projects/{project['id']}/delete", json={"delete_files": True,
                                                                               "password": api.password},
                        ok=(200, 204, 404))
            self.soak.paused = False

    def summary(self) -> str:
        r = self.result
        outcome = "passed" if r.get("pass") else "did not pass"
        what = r.get("status") or r.get("note")
        files = len(r.get("files") or [])
        return f"- Coding marathon: {outcome} - {what}, {r.get('minutes', 0)} min, {files} files, {r.get('tests', '')}"


def write(out: Path, chat: ChatMarathon | None, code: CodeMarathon | None) -> None:
    data = {"chat": chat.rows if chat else [], "code": code.result if code else {}}
    (out / "marathon.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    summary = out / "summary.md"
    text = summary.read_text(encoding="utf-8") if summary.is_file() else ""
    parts = [x.summary() for x in (chat, code) if x]
    summary.write_text(text.rstrip() + "\n\n## Hours-long tasks\n\n" + "\n".join(parts) + "\n", encoding="utf-8")
