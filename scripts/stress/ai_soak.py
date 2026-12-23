r"""Long real-AI chat test ("soak") against a running Elvin Ace: it keeps asking sensible questions and requests for
hours, checks every answer, retries failures, corrects mistakes the way a user would and checks later - in a NEW
chat - that the AI learned from the correction.

    .venv\Scripts\python.exe scripts\stress\ai_soak.py --hours 4
    .venv\Scripts\python.exe scripts\stress\ai_soak.py --report data\results\ai_soak\<run>   (rebuild the summary)

What one case does (scripts/stress/soak_cases.py has the ~80 cases):
  1. New chat in the "AI soak test" project, ask (a paraphrase per cycle), check the answer and what the AI really
     did (tools that ran, items it created, approval cards).
  2. Failed? Regenerate it (``--retries`` times). Still failed and the case has a correction? Send it ("That's
     wrong: ...") and verify the app stored a lesson. Teaching cases always send theirs ("From now on, ...") and
     verify the standing instruction.
  3. ``--reprobe-after`` later: ask again in a NEW chat. A pass there means the AI learned from the correction.

Safety: every approval card is declined (nothing is sent, deleted, posted or powered). Items the test creates carry
"soak-test" and are removed after each case. At the end the test's house rules, facts and moods are removed from
memory. Lessons from the AI's real mistakes are kept (``--forget-lessons`` removes them too). The chats stay in the
project for review. The login comes from .env and is never printed. Stop early: create the file STOP in the run folder.

Results: data/results/ai_soak/<run>/results.jsonl (one line per turn), summary.json and summary.md.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import random
import re
import sys
import threading
import time
import traceback
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

HERE = Path(__file__).resolve().parent
BASE_DIR = HERE.parent.parent
sys.path.insert(0, str(HERE))

from soak_cases import CONTACT, MARK, Case, Reply, Turn, catalogue, lacks, sane  # noqa: E402 - path set above

CSRF_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')
CSRF_META = re.compile(r'<meta name="csrf-token" content="([^"]+)"')
FINAL = ("done", "error", "stopped")
HEAVY_EVERY_S = {"image": 3600, "music": 5400, "code": 420}  # at most one heavy case of a kind per interval
PROJECT_CHATS_MAX = 90  # the app allows 100 chats per project: a new project before that
KEEP_FAILED_CHATS = 60  # chats of failed cases kept for review; passed ones are deleted (500 chats in total)
ERROR_STREAK_PAUSE, ERROR_STREAK_STOP = 10, 30
USER_AGENT = "ElvinAceSoak/1"
TEACH_FROM = 0.5  # share of the run after which the standing instructions are taught (re-asked 20 minutes later)
#: Upcoming to-dos / reminders tacked onto an unrelated answer ("Canberra. Just as a reminder, you have a to-do")
no_agenda = lacks(r"\b(?:just as a reminder|you have (?:a|an|\d+) (?:to-?do|reminder|task)s?|(?:to-?do|reminder)s? "
                  r"(?:is |are )?due (?:today|tomorrow))\b", why="mentions the user's to-dos/reminders unasked")


def read_login(env_file: Path) -> tuple[str, str]:
    """ADMIN_USERNAME / ADMIN_PASSWORD from the env file (never printed)."""
    from dotenv import dotenv_values

    values = dotenv_values(env_file) if env_file.is_file() else {}
    return (values.get("ADMIN_USERNAME") or "admin").strip(), values.get("ADMIN_PASSWORD") or ""


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ============================================================================================== HTTP client
class Api:
    """One signed-in browser session (each worker has its own). Survives server restarts: requests wait for
    /healthz and sign in again."""

    def __init__(self, host: str, user: str, password: str) -> None:
        self.host, self.user, self.password = host.rstrip("/"), user, password
        self.s = requests.Session()
        self.s.headers["User-Agent"] = USER_AGENT
        self.csrf = ""

    def login(self) -> None:
        page = self.s.get(f"{self.host}/auth/login", timeout=30)
        token = CSRF_FIELD.search(page.text)
        r = self.s.post(f"{self.host}/auth/login", data={"username": self.user, "password": self.password,
                                                         "csrf_token": token.group(1) if token else ""},
                        allow_redirects=False, timeout=30)
        if r.status_code != 303:
            raise SystemExit(f"login failed (HTTP {r.status_code}) - check ADMIN_USERNAME / ADMIN_PASSWORD")
        legal = self.s.get(f"{self.host}/legal", headers={"accept": "text/html"}, timeout=30)
        if "I understand and accept" in legal.text:
            tok = CSRF_FIELD.search(legal.text)
            self.s.post(f"{self.host}/legal/accept", data={"csrf_token": tok.group(1) if tok else ""},
                        allow_redirects=False, timeout=30)
        page = self.s.get(f"{self.host}/chat", headers={"accept": "text/html"}, timeout=30)
        meta = CSRF_META.search(page.text)
        self.csrf = meta.group(1) if meta else ""

    def logout(self) -> None:
        """Sign out when the run ends: a finished run must not stay in the user's Devices list (the app keeps 10
        sessions and signs out the least recently active one when an 11th signs in)."""
        with contextlib.suppress(requests.RequestException):
            self.s.post(f"{self.host}/auth/logout", headers={"X-CSRF-Token": self.csrf, "Origin": self.host},
                        allow_redirects=False, timeout=30)

    def wait_up(self, max_s: float = 900) -> None:
        """The server is restarting (or gone): wait for /healthz, then sign in again."""
        end = time.monotonic() + max_s
        while time.monotonic() < end:
            try:
                if self.s.get(f"{self.host}/healthz", timeout=5).status_code == 200:
                    self.login()
                    return
            except requests.RequestException:
                pass
            time.sleep(5)
        raise RuntimeError("the server did not come back within 15 minutes")

    def req(self, method: str, path: str, *, ok: tuple[int, ...] = (200,), timeout: float = 60,
            **kwargs: Any) -> requests.Response | None:
        last: requests.Response | None = None
        for attempt in range(4):
            headers = {"Accept": "application/json"}
            if method not in ("GET", "HEAD"):
                headers.update({"X-CSRF-Token": self.csrf, "X-Idempotency-Key": uuid.uuid4().hex,
                                "Origin": self.host})
            try:
                r = self.s.request(method, f"{self.host}{path}", headers=headers, timeout=timeout,
                                   allow_redirects=False, **kwargs)
            except requests.RequestException:
                self.wait_up()
                continue
            last = r
            if r.status_code in ok:
                return r
            if r.status_code in (401, 303) or (r.status_code == 403 and "csrf" in r.text.lower()):
                self.login()
                continue
            if r.status_code == 429 or r.status_code >= 500:  # 429: the app's own limit says when to come back
                time.sleep(max(4.0 * (attempt + 1), min(60.0, float(r.headers.get("Retry-After") or 0))))
                continue
            return r
        return last

    def json(self, method: str, path: str, **kwargs: Any) -> Any:
        r = self.req(method, path, **kwargs)
        try:
            return r.json() if r is not None and r.status_code == 200 else None
        except ValueError:
            return None

    # ------------------------------------------------------------------ lookups used by the checks
    def items(self, kind: str, needle: str = "") -> list[dict[str, Any]]:
        q = needle or MARK
        if kind == "todo":
            data = self.json("GET", "/api/todos", params={"done": "all", "q": q, "limit": 50})
        elif kind == "note":
            data = self.json("GET", "/api/notes", params={"q": q, "limit": 50})
        elif kind == "contact":
            data = self.json("GET", "/api/contacts", params={"q": q, "limit": 50})
        elif kind == "reminder":
            data = self.json("GET", "/api/reminders", params={"status": "all", "limit": 100})
        elif kind == "office":
            data = self.json("GET", "/api/office/files", params={"limit": 100})
        elif kind == "table":
            data = self.json("GET", "/api/tables", params={"limit": 100})
        else:
            return []
        items = [i for i in ((data or {}).get("items") or []) if isinstance(i, dict)]
        text = needle.lower()
        return [i for i in items if text in json.dumps(i, ensure_ascii=False).lower()]

    def find_item(self, kind: str, needle: str) -> dict[str, Any] | None:
        found = self.items(kind, needle)
        return found[0] if found else None


# ============================================================================================== the run
@dataclass
class Task:
    kind: str  # case | reprobe
    case: Case
    cycle: int
    due: float = 0.0
    origin: dict[str, Any] | None = None


class Soak:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.cases = [c for c in catalogue() if (not args.only or c.cat in args.only or c.id in args.only)
                      and (c.live_safe or args.include_unsafe)]
        self.started = time.time()
        self.deadline = self.started + args.hours * 3600
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        self.out = Path(args.out) / stamp
        self.out.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.results = (self.out / "results.jsonl").open("a", encoding="utf-8")
        self.cycle = -1
        self.queue: list[Task] = []
        self.reprobes: list[Task] = []
        self.taught: set[str] = set()
        self.heavy_last: dict[str, float] = {}
        self.chat_ids: set[int] = set()
        self.draft_ids: set[int] = set()  # e-mails the AI wrote in this run (they need not hold the marker)
        self.project_id: int | None = None
        self.projects: list[int] = []  # the projects this run made: the empty ones are removed at the end
        self.project_chats = 0  # chats created in the current project (the app allows 100 per project)
        self.kept: list[int] = []  # chats of failed cases, kept for review (KEEP_FAILED_CHATS at most)
        self.error_streak = 0
        self.learning: dict[str, dict[str, Any]] = {}
        self.turns = 0
        self.in_use: Counter[str] = Counter()  # kinds of things running cases clean up afterwards (todo, note ...)
        self.paused = False  # the coding marathon has the GPU: ordinary exercises wait (scripts/stress/marathon.py)

    # ------------------------------------------------------------------ bookkeeping
    def log(self, record: dict[str, Any]) -> None:
        record = {"t": now_iso(), **record}
        with self.lock:
            self.results.write(json.dumps(record, ensure_ascii=False) + "\n")
            self.results.flush()
            self.turns += record.get("kind") in ("ask", "retry", "correction", "reprobe")
        mark = "PASS" if record.get("pass") else ("FAIL" if record.get("pass") is False else "....")
        why = f" - {record['failures'][0]}" if record.get("failures") else ""
        secs = f" {record['seconds']:.0f}s" if isinstance(record.get("seconds"), (int, float)) else ""
        print(f"{datetime.now():%H:%M:%S} {mark} {record.get('kind', ''):10s} {record.get('case', ''):20s}{secs}{why}",
              flush=True)

    def stopping(self) -> bool:
        return time.time() >= self.deadline or (self.out / "STOP").exists()

    def next_task(self) -> Task | None:
        """The next exercise. Two that clean up the same kind of thing never run side by side: the first one to finish
        took the other's to-do away, and the AI "could not find it" (2026-12-20)."""
        with self.lock:
            task = self._pick(lambda t: not any(self.in_use[k] for k in t.case.cleanup))
            if task is not None:
                self.in_use.update(task.case.cleanup)
            return task

    def release(self, task: Task) -> None:
        with self.lock:
            self.in_use.subtract(task.case.cleanup)

    def _pick(self, free: Callable[[Task], bool]) -> Task | None:
        now = time.time()
        due = sorted((t for t in self.reprobes if t.due <= now and free(t)), key=lambda t: t.due)
        if due:
            self.reprobes.remove(due[0])
            return due[0]
        elapsed = (now - self.started) / max(1.0, self.deadline - self.started)
        for case in self.cases:  # standing instructions: they colour every answer until they are re-asked
            if case.teach and case.id not in self.taught and elapsed >= TEACH_FROM:
                self.taught.add(case.id)
                return Task("case", case, max(self.cycle, 0))
        for _ in range(2):
            for i, task in enumerate(self.queue):
                if not free(task) or (task.case.heavy and now - self.heavy_last.get(task.case.heavy, 0) <
                                      HEAVY_EVERY_S[task.case.heavy]):
                    continue
                if task.case.heavy:
                    self.heavy_last[task.case.heavy] = now
                return self.queue.pop(i)
            if any(not free(t) for t in self.queue):
                return None  # only what has to wait for the other worker: no new round yet
            self.cycle += 1
            batch = [Task("case", c, self.cycle) for c in self.cases
                     if not c.teach and self.cycle >= c.min_cycle]
            random.Random(self.cycle).shuffle(batch)
            self.queue.extend(batch)
        return None

    # ------------------------------------------------------------------ chat primitives
    def new_project(self, api: Api) -> None:
        project = api.json("POST", "/api/projects", json={
            "name": f"AI soak test {datetime.now():%Y-%m-%d %H:%M:%S}",
            "description": "Chats of the real-AI soak test (scripts/stress/ai_soak.py). Safe to delete."})
        self.project_id = int(project["id"]) if project and "id" in project else None
        if self.project_id is not None:
            self.projects.append(self.project_id)
        self.project_chats = 0

    def chats_in_project(self, api: Api) -> int | None:
        """How many chats the current project really holds: the chats of passed cases are deleted as the run goes."""
        got = api.json("GET", "/api/projects") or {}
        rows = got.get("items", got) if isinstance(got, dict) else got
        found = next((p for p in rows or [] if isinstance(p, dict) and p.get("id") == self.project_id), None)
        return int(found["chats"]) if found and str(found.get("chats", "")).isdigit() else None

    def new_chat(self, api: Api, label: str) -> int:
        with self.lock:
            if self.project_chats >= PROJECT_CHATS_MAX:  # the app allows 100 chats per project
                # A new project only when this one is really full: one for every 90 chats left 49 nearly empty
                # projects behind, until no project could be made any more (limit 50; training, 2026-12-23)
                held = self.chats_in_project(api) if self.project_id is not None else None
                if held is not None and held < PROJECT_CHATS_MAX:
                    self.project_chats = held
                else:
                    self.new_project(api)
            self.project_chats += 1
            project_id = self.project_id
        r = api.req("POST", "/api/chats", json={"title": f"[soak] {label}"[:200], "project_id": project_id,
                                                "effort": self.args.effort})
        if r is None or r.status_code != 200:
            detail = (r.text[:200] if r is not None else "no answer")
            raise RuntimeError(f"could not create a chat (HTTP {r.status_code if r is not None else '-'}: {detail})")
        chat_id = int(r.json()["id"])
        with self.lock:
            self.chat_ids.add(chat_id)
        return chat_id

    def done_with(self, api: Api, chat_ids: list[int], passed: bool) -> None:
        """A passed case's chats are deleted at once (the app allows 500 chats in total, the user's included); a
        failed case's chats are kept for review, at most KEEP_FAILED_CHATS (the oldest go first)."""
        drop = list(chat_ids)
        if not passed:
            with self.lock:
                self.kept.extend(chat_ids)
                drop = self.kept[:-KEEP_FAILED_CHATS] if len(self.kept) > KEEP_FAILED_CHATS else []
                self.kept = self.kept[-KEEP_FAILED_CHATS:]
        for chat_id in drop:
            api.req("DELETE", f"/api/chats/{chat_id}", ok=(200, 404))

    def wait_reply(self, api: Api, chat_id: int, message_id: int, job_id: str | None, timeout: float) -> Reply:
        started = time.monotonic()
        cancelled = False
        while True:
            data = api.json("GET", f"/api/chats/{chat_id}/messages", params={"limit": 40}) or {}
            msg = next((m for m in data.get("items") or [] if isinstance(m, dict) and m.get("id") == message_id),
                       None)
            if msg is not None and msg.get("status") in FINAL:
                status = "timeout" if cancelled else str(msg.get("status"))
                meta = msg.get("meta") or {}
                self.draft_ids.update(int(i["id"]) for i in meta.get("items") or []
                                      if isinstance(i, dict) and i.get("kind") == "e-mail draft" and i.get("id"))
                return Reply(chat_id, message_id, str(msg.get("content") or ""), status, meta,
                             time.monotonic() - started)
            if msg is None and data:  # the message is gone (regenerated / deleted elsewhere)
                return Reply(chat_id, message_id, "", "missing", {}, time.monotonic() - started)
            if not cancelled and time.monotonic() - started > timeout:
                cancelled = True
                if job_id:
                    api.req("POST", f"/api/jobs/{job_id}/cancel", json={})
                timeout += 90  # give the cancel time to settle the message
            if cancelled and time.monotonic() - started > timeout:
                return Reply(chat_id, message_id, "", "timeout", {}, time.monotonic() - started)
            time.sleep(1.5)

    def ask(self, api: Api, chat_id: int, text: str, effort: str, timeout: float) -> Reply:
        r = None
        for attempt in range(6):  # 429 = the app's per-user rate limit: wait and send again (it is not the AI)
            r = api.req("POST", f"/api/chats/{chat_id}/messages", json={"content": text, "effort": effort},
                        timeout=90, ok=(200, 429))
            if r is None or r.status_code != 429:
                break
            time.sleep(min(60, float(r.headers.get("Retry-After") or 10) * (attempt + 1)))
        if r is None or r.status_code != 200:
            return Reply(chat_id, 0, "", f"send failed (HTTP {r.status_code if r is not None else '-'})", {}, 0.0)
        data = r.json()
        return self.wait_reply(api, chat_id, int(data["assistant_message"]["id"]), data.get("job_id"), timeout)

    def regenerate(self, api: Api, reply: Reply, timeout: float) -> Reply:
        r = api.req("POST", f"/api/chats/{reply.chat_id}/messages/{reply.message_id}/regenerate",
                    json={"expected_below": 0}, timeout=90)
        if r is None or r.status_code != 200:
            return Reply(reply.chat_id, 0, "", f"regenerate failed (HTTP {r.status_code if r is not None else '-'})",
                         {}, 0.0)
        data = r.json()
        return self.wait_reply(api, reply.chat_id, int(data["assistant_message"]["id"]), data.get("job_id"),
                               timeout)

    def decline_cards(self, api: Api, reply: Reply) -> list[str]:
        kinds = []
        for card in reply.cards:
            if card.get("status") in (None, "pending"):
                api.req("POST", f"/api/approvals/{int(card['approval_id'])}", json={"approve": False},
                        ok=(200, 404, 409))
            kinds.append(str(card.get("kind") or card.get("tool") or "?"))
        return kinds

    @staticmethod
    def evaluate(api: Api, reply: Reply, checks: list[Any], cat: str = "") -> list[str]:
        if reply.status != "done":
            return [f"reply status {reply.status}"]
        out = []
        extra = [] if cat in ("productivity", "context", "devices", "learning") else [no_agenda]
        for check in [sane, *extra, *checks]:
            try:
                why = check(reply, api)
            except Exception as exc:  # noqa: BLE001 - a broken check is a test bug, reported as such
                why = f"check error: {type(exc).__name__}: {exc}"
            if why:
                out.append(why)
        return out

    def record(self, kind: str, task: Task, turn: int, prompt: str, reply: Reply, failures: list[str],
               **extra: Any) -> dict[str, Any]:
        rec = {"kind": kind, "case": task.case.id, "cat": task.case.cat, "cycle": task.cycle, "turn": turn,
               "prompt": prompt[:300], "chat_id": reply.chat_id, "message_id": reply.message_id,
               "status": reply.status, "seconds": round(reply.seconds, 1), "pass": not failures,
               "failures": failures[:4], "tools": reply.tools[:8], "planned": reply.plan_tools[:8],
               "provider": reply.provider, "answer": reply.text[:400], **extra}
        self.log(rec)
        return rec

    # ------------------------------------------------------------------ one case
    def timeout_for(self, case: Case) -> float:
        return self.args.turn_timeout * (1.5 if case.heavy in ("code", "image", "music") else 1.0)

    def run_case(self, api: Api, task: Task) -> None:
        case, cycle = task.case, task.cycle
        timeout = self.timeout_for(case)
        chat_id = self.new_chat(api, case.id)
        chats = [chat_id]
        failed_turns: list[dict[str, Any]] = []
        for index, turn in enumerate(case.turns):
            if index and turn.new_chat:
                chat_id = self.new_chat(api, f"{case.id} (follow-up)")
                chats.append(chat_id)
            prompt = turn.text(cycle)
            reply = self.ask(api, chat_id, prompt, turn.effort or self.args.effort, timeout)
            failures = self.evaluate(api, reply, turn.checks, case.cat)
            retries = 0
            while failures and retries < self.args.retries and reply.message_id and not self.stopping():
                retries += 1
                self.record("ask" if retries == 1 else "retry", task, index, prompt, reply, failures,
                            retry=retries - 1, approvals=self.decline_cards(api, reply))
                reply = self.regenerate(api, reply, timeout)
                failures = self.evaluate(api, reply, turn.checks, case.cat)
            rec = self.record("ask" if not retries else "retry", task, index, prompt, reply, failures,
                              retry=retries, approvals=self.decline_cards(api, reply),
                              passed_after_retry=bool(retries and not failures))
            if failures:
                failed_turns.append(rec)
                if reply.status != "done":  # a transport error / timeout is not the AI's mistake: no correction
                    rec["transport"] = True
        mistakes = [f for f in failed_turns if not f.get("transport")]
        if (case.teach or (mistakes and case.correction)) and not self.stopping():
            self.correct(api, task, chat_id, mistakes)
        self.cleanup_case(api, case)
        self.done_with(api, chats, passed=not failed_turns and not case.teach)

    def correct(self, api: Api, task: Task, chat_id: int, failed: list[dict[str, Any]]) -> None:
        """Answer the way a user would ("That's wrong: ..."), check the app learned it, and re-ask later."""
        case = task.case
        assert case.correction
        reply = self.ask(api, chat_id, case.correction, self.args.effort, self.timeout_for(case))
        time.sleep(2.0)
        learned = self.find_learning(api, chat_id)
        lesson = learned[0] if learned else None
        rec = self.record("correction", task, len(case.turns), case.correction, reply,
                          [] if lesson else ["the app stored no lesson / instruction for this correction"],
                          lesson_id=lesson.get("id") if lesson else None,
                          lesson_kinds=[m.get("kind") for m in learned],
                          mistake=failed[0]["failures"][0] if failed else None,
                          approvals=self.decline_cards(api, reply))
        with self.lock:
            entry = self.learning.setdefault(case.id, {"case": case.id, "cat": case.cat, "teach": case.teach,
                                                       "keep": case.keep_lesson, "corrections": 0, "reprobes": []})
            entry["corrections"] += 1
            entry.setdefault("mistake", rec.get("mistake"))
            entry["lesson_stored"] = bool(lesson) or entry.get("lesson_stored", False)
            entry.setdefault("lesson_ids", []).extend(m.get("id") for m in learned)
            self.reprobes.append(Task("reprobe", case, task.cycle + 1, time.time() + self.args.reprobe_after,
                                      origin={"chat_id": chat_id}))

    def find_learning(self, api: Api, chat_id: int) -> list[dict[str, Any]]:
        """The lessons (kind error, where user_correction) and standing instructions this chat produced."""
        for _ in range(4):
            found = []
            for kind in ("error", "preference"):
                data = api.json("GET", "/api/memories", params={"kind": kind, "limit": 15}) or {}
                for m in data.get("items") or []:
                    meta = m.get("meta") or {}
                    if m.get("source_chat_id") == chat_id and (meta.get("where") == "user_correction"
                                                                or meta.get("standing")):
                        found.append(m)
            if found:
                return found
            time.sleep(2.0)
        return []

    def run_reprobe(self, api: Api, task: Task) -> None:
        case = task.case
        chat_id = self.new_chat(api, f"{case.id} (re-ask)")
        chats = [chat_id]
        if case.reprobe:
            prompt = case.reprobe[task.cycle % len(case.reprobe)]
            checks = case.reprobe_checks or case.turns[0].checks
            reply = self.ask(api, chat_id, prompt, self.args.effort, self.timeout_for(case))
            failures = self.evaluate(api, reply, checks, case.cat)
            self.decline_cards(api, reply)
        else:  # ask the whole case again, in a new chat
            failures, prompt, reply = [], "", None
            for index, turn in enumerate(case.turns):
                if index and turn.new_chat:
                    chat_id = self.new_chat(api, f"{case.id} (re-ask, follow-up)")
                    chats.append(chat_id)
                prompt = turn.text(task.cycle)
                reply = self.ask(api, chat_id, prompt, turn.effort or self.args.effort, self.timeout_for(case))
                failures += self.evaluate(api, reply, turn.checks, case.cat)
                self.decline_cards(api, reply)
            assert reply is not None
        self.record("reprobe", task, 0, prompt, reply, failures, learned=not failures)
        with self.lock:
            entry = self.learning.setdefault(case.id, {"case": case.id, "cat": case.cat, "reprobes": []})
            entry["reprobes"].append({"pass": not failures, "failure": failures[0] if failures else None,
                                      "minutes_after": round(self.args.reprobe_after / 60)})
            again = bool(failures and case.correction and len(entry["reprobes"]) < 2)
        if again and not self.stopping():  # still wrong: correct it again in this chat, one more chance later
            self.correct(api, task, chat_id, [{"failures": failures}])
        elif case.teach:  # checked: "always call me Captain" must not colour the answers of the rest of the run
            for lesson_id in self.learning.get(case.id, {}).get("lesson_ids") or []:
                if lesson_id:
                    api.req("DELETE", f"/api/memories/{int(lesson_id)}", ok=(200, 404))
        self.cleanup_case(api, case)
        self.done_with(api, chats, passed=not failures)

    # ------------------------------------------------------------------ cleanup
    def cleanup_case(self, api: Api, case: Case) -> None:
        for kind in case.cleanup:
            self.sweep(api, kind)
        if case.cat in ("insights", "office"):  # before the chat goes: a plan without its chat cannot be told apart
            self.sweep_made(api)

    def sweep(self, api: Api, kind: str) -> int:
        removed = 0
        if kind in ("todo", "note", "reminder", "office", "table"):
            needle = MARK
            path = {"todo": "/api/todos/{}", "note": "/api/notes/{}", "reminder": "/api/reminders/{}",
                    "office": "/api/office/files/{}", "table": "/api/tables/{}"}[kind]
            for item in api.items(kind, needle):
                if api.req("DELETE", path.format(int(item["id"])), ok=(200, 204, 404)) is not None:
                    removed += 1
        elif kind == "contact":
            for item in api.items("contact", CONTACT):
                if api.req("DELETE", f"/api/contacts/{int(item['id'])}", ok=(200, 204, 404)) is not None:
                    removed += 1
        return removed

    def sweep_made(self, api: Api) -> dict[str, int]:
        """Trip plans and charts the AI made in this run's own chats ("Plan a 3-day trip to Lisbon"): every run left a
        dozen of them on the Planner and Charts pages. Only those whose chat belongs to this run."""
        removed = {}
        for name, path in (("plan", "/api/plans"), ("chart", "/api/viz")):
            found: list[int] = []
            offset: int | None = 0
            while offset is not None:
                page = api.json("GET", path, params={"offset": offset, "limit": 50}) or {}
                found += [int(i["id"]) for i in page.get("items") or [] if i.get("chat_id") in self.chat_ids]
                offset = page.get("next_offset")
            removed[name] = sum(api.req("DELETE", f"{path}/{i}", ok=(200, 204, 404)) is not None for i in found)
        return removed

    def dismiss_patterns(self, api: Api) -> int:
        """The soak repeats every prompt, so the app counts them as tasks the user repeats and offers to turn them
        into skills (the Skills page lists them). Dismiss - the Skills page's button - the ones this run's prompts
        started; a pattern the user started before the run is left alone."""
        def norm(text: str) -> str:
            return " ".join(text.split()).lower()

        prompts = {norm(turn.text(i)) for c in self.cases for turn in c.turns for i in range(3)}
        prompts |= {norm(x) for c in self.cases for x in [c.correction or "", *(c.reprobe or [])] if x}
        since = datetime.fromtimestamp(self.started, UTC).isoformat()
        patterns: list[dict[str, Any]] = []
        offset: int | None = 0
        while offset is not None:  # collect first: dismissing while paging by offset could skip items
            page = api.json("GET", "/api/skills/patterns", params={"all": "true", "offset": offset, "limit": 50}) or {}
            patterns += [p for p in page.get("items") or [] if isinstance(p, dict)]
            offset = page.get("next_offset")
        dismissed = 0
        for p in patterns:
            if (p.get("status") in ("tracking", "suggested") and str(p.get("created_at") or "") >= since
                    and norm(str(p.get("example") or "")) in prompts):
                ok = api.req("POST", f"/api/skills/patterns/{int(p['id'])}/dismiss", ok=(200, 404))
                dismissed += ok is not None
        return dismissed

    def final_cleanup(self, api: Api) -> dict[str, Any]:
        """Decline what is still pending, remove every soak item, and the memories the test chats produced -
        except lessons from real mistakes (unless --forget-lessons)."""
        report: dict[str, Any] = {"declined": 0, "items": {}, "memories_removed": Counter(), "lessons_kept": []}
        data = api.json("GET", "/api/approvals", params={"status": "pending", "limit": 100}) or {}
        for appr in data.get("items") or []:
            if appr.get("chat_id") in self.chat_ids:
                api.req("POST", f"/api/approvals/{int(appr['id'])}", json={"approve": False}, ok=(200, 404, 409))
                report["declined"] += 1
        for kind in ("todo", "note", "reminder", "contact", "office", "table"):
            report["items"][kind] = self.sweep(api, kind)
        report["items"].update(self.sweep_made(api))
        # A to-do the AI wrongly made out of a question ("What's on my to-do list?") carries no marker: it has the
        # question as its title.
        prompts = {turn.text(i).strip().lower() for c in self.cases for turn in c.turns for i in range(3)}
        stray = 0
        for item in (api.json("GET", "/api/todos", params={"done": "all", "limit": 100}) or {}).get("items") or []:
            if str(item.get("title") or "").strip().lower() in prompts:
                stray += api.req("DELETE", f"/api/todos/{int(item['id'])}", ok=(200, 204, 404)) is not None
        report["items"]["todo_from_prompt"] = stray
        report["items"]["task_pattern"] = self.dismiss_patterns(api)
        drafts = 0  # e-mails are never sent (the approval is declined), but the AI may leave a draft
        for item in (api.json("GET", "/api/mail/messages", params={"folder": "drafts", "limit": 50}) or {}).get(
                "items") or []:
            if MARK in json.dumps(item, ensure_ascii=False).lower() or int(item["id"]) in self.draft_ids:
                drafts += api.req("DELETE", f"/api/mail/messages/{int(item['id'])}", ok=(200, 204, 404)) is not None
        report["items"]["mail_draft"] = drafts
        keep_cases = {c.id for c in self.cases if c.keep_lesson}
        lesson_cases = {lid: cid for cid, e in self.learning.items() for lid in e.get("lesson_ids") or [] if lid}
        memories: list[dict[str, Any]] = []
        offset: int | None = 0
        while offset is not None:  # collect first: deleting while paging by offset would skip items
            page = api.json("GET", "/api/memories", params={"status": "all", "offset": offset, "limit": 100}) or {}
            memories += [m for m in page.get("items") or [] if isinstance(m, dict)]
            offset = page.get("next_offset")
        for m in memories:
            content = str(m.get("content") or "")
            if m.get("source_chat_id") not in self.chat_ids and MARK not in content.lower():
                continue
            # A lesson from a real mistake (or a standing rule taught by such a correction) stays: that is the AI
            # having learned. The test's house rules, facts and moods go.
            if lesson_cases.get(m["id"]) in keep_cases and not self.args.forget_lessons:
                report["lessons_kept"].append({"id": m["id"], "kind": m.get("kind"), "content": content[:300]})
                continue
            if api.req("DELETE", f"/api/memories/{int(m['id'])}", ok=(200, 404)) is not None:
                report["memories_removed"][m.get("kind") or "?"] += 1
        report["memories_removed"] = dict(report["memories_removed"])
        report["items"]["project"] = self.remove_empty_projects(api)
        return report

    def remove_empty_projects(self, api: Api) -> int:
        """The projects this run made and emptied; one with kept chats of failed cases stays for review."""
        got = api.json("GET", "/api/projects") or {}
        rows = got.get("items", got) if isinstance(got, dict) else got
        empty = [int(p["id"]) for p in rows or [] if isinstance(p, dict) and p.get("id") in self.projects
                 and str(p.get("chats", "")) == "0"]
        removed = 0
        for project_id in empty:
            r = api.req("POST", f"/api/projects/{project_id}/delete",
                        json={"delete_files": True, "password": api.password}, ok=(200, 204, 404))
            removed += r is not None and r.status_code in (200, 204)
        return removed

    # ------------------------------------------------------------------ main loop
    def worker(self, wid: int, user: str, password: str) -> None:
        # One sign-in for the whole run: every login is a "New sign-in" security notification for the user (the
        # first runs left ~150 of them), so the workers share the main session's cookies and CSRF token.
        api = Api(self.args.host, user, password)
        api.s.cookies.update(self.session.s.cookies)
        api.csrf = self.session.csrf
        while not self.stopping():
            if self.paused:
                time.sleep(10)
                continue
            task = self.next_task()
            if task is None:
                time.sleep(5)
                continue
            try:
                if task.kind == "reprobe":
                    self.run_reprobe(api, task)
                else:
                    self.run_case(api, task)
                self.error_streak = 0
            except Exception as exc:  # noqa: BLE001 - one broken case must not end a 4-hour run
                self.log({"kind": "error", "case": task.case.id, "worker": wid, "pass": False,
                          "failures": [f"{type(exc).__name__}: {exc}"], "trace": traceback.format_exc()[-1500:]})
                with self.lock:
                    self.error_streak += 1
                    streak = self.error_streak
                if streak >= ERROR_STREAK_STOP:  # the last run spun for 3 hours on "could not create a chat"
                    print(f"STOPPING: {streak} errors in a row - last: {exc}", flush=True)
                    (self.out / "STOP").write_text(f"{streak} errors in a row: {exc}\n", encoding="utf-8")
                time.sleep(60 if streak >= ERROR_STREAK_PAUSE else 5)
            finally:
                self.release(task)

    def run(self) -> None:
        user, password = read_login(Path(self.args.env_file))
        api = Api(self.args.host, user, password)
        api.login()
        self.session = api
        self.new_project(api)
        (self.out / "run.json").write_text(json.dumps({
            "started": now_iso(), "hours": self.args.hours, "concurrency": self.args.concurrency,
            "project_id": self.project_id, "cases": len(self.cases), "host": self.args.host}, indent=1),
            encoding="utf-8")
        print(f"AI soak test: {len(self.cases)} cases, {self.args.concurrency} workers, {self.args.hours} h; "
              f"results in {self.out}", flush=True)
        from marathon import ChatMarathon, CodeMarathon, write

        chat_marathon = code_marathon = None
        coding_at = self.deadline - self.args.code_marathon_min * 60
        if not self.args.no_marathon and self.args.hours >= 1:
            chat_marathon = ChatMarathon(self, max(600.0, self.deadline - self.started - 900))
            chat_marathon.thread.start()

        def coding() -> None:
            nonlocal code_marathon
            while time.time() < coding_at and not self.stopping():
                time.sleep(10)
            if not self.stopping():
                code_marathon = CodeMarathon(self, self.args.code_marathon_min * 60 - 300)
                code_marathon.run(api)

        coder = threading.Thread(target=coding, name="code-marathon", daemon=True)
        if not self.args.no_marathon and self.args.code_marathon_min > 0 and self.args.hours * 60 > \
                self.args.code_marathon_min + 30:
            coder.start()
        with ThreadPoolExecutor(self.args.concurrency) as pool:
            futures = [pool.submit(self.worker, wid, user, password) for wid in range(self.args.concurrency)]
            for wid, fut in enumerate(futures):
                try:
                    fut.result()
                except BaseException as exc:  # noqa: BLE001 - report and keep the other workers' results
                    self.log({"kind": "error", "case": "-", "worker": wid, "pass": False,
                              "failures": [f"worker stopped: {type(exc).__name__}: {exc}"]})
        print("time is up - cleaning up", flush=True)
        for marathon in (chat_marathon.thread if chat_marathon else None, coder if coder.is_alive() else None):
            if marathon is not None and marathon.is_alive():
                marathon.join(timeout=900)
        cleanup = self.final_cleanup(api)
        (self.out / "cleanup.json").write_text(json.dumps(cleanup, indent=1, ensure_ascii=False), encoding="utf-8")
        (self.out / "learning.json").write_text(json.dumps(self.learning, indent=1, ensure_ascii=False),
                                                encoding="utf-8")
        write_summary(self.out)
        if chat_marathon or code_marathon:
            write(self.out, chat_marathon, code_marathon)
        api.logout()


# ============================================================================================== summary
def write_summary(out: Path) -> dict[str, Any]:
    rows = [json.loads(line) for line in (out / "results.jsonl").read_text(encoding="utf-8").splitlines() if line]
    learning = json.loads((out / "learning.json").read_text(encoding="utf-8")) if (out / "learning.json").is_file() \
        else {}
    cleanup = json.loads((out / "cleanup.json").read_text(encoding="utf-8")) if (out / "cleanup.json").is_file() \
        else {}
    finals = [r for r in rows if r.get("kind") in ("ask", "retry") and "passed_after_retry" in r]
    first_try = [r for r in rows if r.get("kind") == "ask" and r.get("retry", 0) == 0]
    by_cat: dict[str, Counter] = defaultdict(Counter)
    for r in finals:
        by_cat[r["cat"]]["turns"] += 1
        by_cat[r["cat"]]["pass"] += bool(r["pass"])
        by_cat[r["cat"]]["after_retry"] += bool(r.get("passed_after_retry"))
    fail_reasons = Counter(f"{r['case']}: {r['failures'][0]}" for r in finals if not r["pass"] and r.get("failures"))
    secs = sorted(r["seconds"] for r in rows if isinstance(r.get("seconds"), (int, float)) and r.get("seconds"))
    reprobes = [r for r in rows if r.get("kind") == "reprobe"]
    corrections = [r for r in rows if r.get("kind") == "correction"]
    errors = [r for r in rows if r.get("kind") == "error"]
    summary = {
        "turns": len([r for r in rows if r.get("kind") in ("ask", "retry", "correction", "reprobe")]),
        "cases_run": len(finals),
        "first_try_pass_rate": round(sum(r["pass"] for r in first_try) / max(1, len(first_try)), 3),
        "final_pass_rate": round(sum(r["pass"] for r in finals) / max(1, len(finals)), 3),
        "passed_after_retry": sum(bool(r.get("passed_after_retry")) for r in finals),
        "corrections": len(corrections),
        "lessons_stored": sum(bool(r.get("lesson_id")) for r in corrections),
        "reprobes": len(reprobes), "reprobes_passed": sum(bool(r["pass"]) for r in reprobes),
        "runner_errors": len(errors),
        "latency_s": {"p50": _pct(secs, 50), "p90": _pct(secs, 90), "max": secs[-1] if secs else None},
        "by_category": {k: dict(v) for k, v in sorted(by_cat.items())},
        "top_failures": fail_reasons.most_common(25),
        "learning": learning, "cleanup": cleanup,
        "statuses": dict(Counter(r.get("status") for r in finals)),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
    lines = [f"# AI soak test - {out.name}", "",
             f"* Turns: {summary['turns']} · cases run: {summary['cases_run']}",
             f"* Pass rate: first try {summary['first_try_pass_rate']:.0%}, after retries "
             f"{summary['final_pass_rate']:.0%} ({summary['passed_after_retry']} passed only after Regenerate)",
             f"* Corrections sent: {summary['corrections']}, lessons/instructions stored: {summary['lessons_stored']}",
             f"* Re-asked later in a new chat: {summary['reprobes']}, answered correctly then: "
             f"{summary['reprobes_passed']}",
             f"* Reply time: p50 {summary['latency_s']['p50']} s, p90 {summary['latency_s']['p90']} s, max "
             f"{summary['latency_s']['max']} s", "", "| Category | Turns | Passed | Passed after retry |",
             "|---|---|---|---|"]
    for cat, c in summary["by_category"].items():
        lines.append(f"| {cat} | {c.get('turns', 0)} | {c.get('pass', 0)} | {c.get('after_retry', 0)} |")
    lines += ["", "## Learning from mistakes", "", "| Case | Mistake | Lesson stored | Re-asked later |",
              "|---|---|---|---|"]
    for e in learning.values():
        re_ = ", ".join("pass" if p["pass"] else f"fail ({(p.get('failure') or '')[:60]})" for p in e.get("reprobes")
                        or []) or "not yet"
        lines.append(f"| {e['case']} | {(e.get('mistake') or 'taught a standing instruction')[:70]} | "
                     f"{'yes' if e.get('lesson_stored') else 'no'} | {re_} |")
    lines += ["", "## Most frequent failures", ""] + [f"* {n}× {k}" for k, n in summary["top_failures"]]
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


def _pct(values: list[float], p: int) -> float | None:
    if not values:
        return None
    return round(values[min(len(values) - 1, int(len(values) * p / 100))], 1)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="http://127.0.0.1:8777")
    ap.add_argument("--hours", type=float, default=4.0)
    ap.add_argument("--concurrency", type=int, default=2)
    ap.add_argument("--effort", default="medium", choices=("low", "medium", "high", "max"))
    ap.add_argument("--retries", type=int, default=2, help="Regenerate a failed answer up to N times")
    ap.add_argument("--reprobe-after", type=float, default=1200, help="seconds before a corrected case is re-asked")
    ap.add_argument("--turn-timeout", type=float, default=480)
    ap.add_argument("--env-file", default=str(BASE_DIR / ".env"))
    ap.add_argument("--out", default=str(BASE_DIR / "data" / "results" / "ai_soak"))
    ap.add_argument("--only", nargs="*", default=[], help="categories or case ids")
    ap.add_argument("--forget-lessons", action="store_true", help="also remove lessons from real mistakes")
    ap.add_argument("--include-unsafe", action="store_true",
                    help="also run the cases that raise real approval dialogs or act on a paired desktop (throwaway "
                         "instances only)")
    ap.add_argument("--no-marathon", action="store_true", help="skip the hours-long chat and coding tasks")
    ap.add_argument("--code-marathon-min", type=float, default=90.0,
                    help="minutes at the end of the run for one large coding-agent task (0 = none)")
    ap.add_argument("--report", help="rebuild summary.md / summary.json of a run folder and exit")
    ap.add_argument("--list", action="store_true", help="print the cases and exit")
    args = ap.parse_args(argv)
    if args.report:
        summary = write_summary(Path(args.report))
        print(json.dumps({k: v for k, v in summary.items() if k not in ("learning", "top_failures")}, indent=1))
        return 0
    if args.list:
        for c in catalogue():
            print(f"{c.cat:12s} {c.id:20s} {c.turns[0].text(0)[:90]}")
        return 0
    Soak(args).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["Api", "Soak", "Task", "Turn", "main", "write_summary"]
