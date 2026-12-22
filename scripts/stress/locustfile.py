"""Locust scenarios for Elvin Ace: every built-in feature, one named task group each (run through
scripts/stress/run_stress.py, which prints the feature coverage table and stores the run for /results).

Every request is named ``[<feature>] METHOD path`` (stress_coverage.py groups them per feature). Each feature task
reads, then makes one safe write that it cleans up again: everything the test creates is named ``stress-...``,
tracked, deleted inline, and swept again when the test stops (a user stopped mid-task leaves nothing behind).

What the test never does: send an e-mail or social message, decide an approval, power off / block / unblock a
device, run a global reset, touch data it did not create, or purge the recycle bin (files and office documents the
test deleted stay in the bin - permanent deletion needs the owner's approval - so it reuses its own binned items
instead of piling up new ones). GPU-heavy generation (FLUX, ACE-Step) runs only with ``--with-media``
(tag ``media``), language-model work only without ``--no-ai`` (tag ``ai``).

Endpoints other work may still be adding (``/help`` + ``/api/help/search``, the public ``/stress`` summary and
``/legal``, chat regenerate, the "This PC" local agent) are detected at start-up and skipped cleanly (with the
reason in the coverage table) when this build does not have them.

Login happens ONCE at test start and the session is shared by all simulated users: the app caps active logins at 10
and rate-limits logins per account. 409 (duplicate guard) and 429 (queue full / rate limit) are the designed
back-pressure: counted as correct answers (and per feature in the coverage table), not as failures.

Environment (set by run_stress.py, never printed): ELVIN_STRESS_USER, ELVIN_STRESS_PASSWORD, ELVIN_STRESS_AI (1/0),
ELVIN_STRESS_MEDIA (1/0), ELVIN_STRESS_API_KEY (temporary /v1 key), ELVIN_STRESS_COVERAGE_FILE (where the per-feature
numbers + skip reasons are written at the end), ELVIN_STRESS_USERS.
"""

from __future__ import annotations

import base64
import functools
import json
import logging
import os
import random
import re
import struct
import sys
import time
import uuid
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import gevent
import requests
from gevent.lock import BoundedSemaphore
from locust import HttpUser, between, events, tag, task
from locust.exception import InterruptTaskSet, RescheduleTask, RescheduleTaskImmediately, StopUser

try:
    from stress_coverage import AI_ITEMS, MEDIA_ITEMS, feature_of
except ImportError:  # imported from another working directory: the module sits next to this file
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from stress_coverage import AI_ITEMS, MEDIA_ITEMS, feature_of

log = logging.getLogger("elvin-stress")
CSRF_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')
CSRF_META = re.compile(r'<meta name="csrf-token" content="([^"]+)"')
AI_ENABLED = os.environ.get("ELVIN_STRESS_AI", "1").strip().lower() not in ("0", "false", "no")
MEDIA_ENABLED = os.environ.get("ELVIN_STRESS_MEDIA", "0").strip().lower() in ("1", "true", "yes")
COVERAGE_FILE = os.environ.get("ELVIN_STRESS_COVERAGE_FILE", "")
USERS = int(os.environ.get("ELVIN_STRESS_USERS", "0") or 0)
USER_AGENT = "ElvinAceStress/2 (Locust)"
PREFIX = "stress-"
EXPECTED_BACKPRESSURE = (409, 429)
JOB_FINAL = ("succeeded", "failed", "cancelled", "dead")
REPLY_FINAL = ("done", "error", "stopped")
RUN_FINAL_NOT = ("queued", "running", "pending", "starting")
EXAMPLE_URL = "https://example.com"
SEARCH_WORDS = ["music", "work", "tired", "github", "trip", "mom", "deadline", "coffee", "project", "sleep"]
TERMINAL_COMMANDS = ["help", "status", "queue", "jobs", "uptime", "skills", "whoami", "history 5", "features",
                     "date", "gpu", "models", "devices"]
TOPICS = ["the ocean", "a calm evening", "coffee", "trains", "the moon", "autumn leaves", "a good book"]
LOCAL_AGENT_PATHS = ("/api/devices/local", "/api/devices/local-agent", "/api/devices/this-pc",
                     "/api/devices/local/status", "/api/devices/local-agent/status", "/api/devices/this-pc/status")
OFFICE_KINDS = {"doc": "docx", "sheet": "xlsx", "slides": "pptx"}
#: Recycle-bin items earlier runs of this test left (exact name patterns of what it creates): reused first, so the
#: bin holds at most the per-run caps of stress items however often the test runs.
BIN_PATTERNS = {
    "file": re.compile(r"^stress-file-[0-9a-f]{10}\.txt$"),
    "csv": re.compile(r"^stress-sheet-[0-9a-f]{10}\.csv$"),
    "drawing": re.compile(r"^stress-drawing-[0-9a-f]{10}\.png$"),
    "office:doc": re.compile(r"^stress-doc-[0-9a-f]{10}\.edoc$"),
    "office:sheet": re.compile(r"^stress-sheet-[0-9a-f]{10}\.esheet$"),
    "office:slides": re.compile(r"^stress-slides-[0-9a-f]{10}\.eslides$"),
}
#: Per-run caps. Everything is deleted again, but deleted files / office documents stay in the recycle bin until the
#: owner empties it, so the test reuses its own binned items once it made this many; AI and sandbox work is heavy.
MAX_FILES = max(1, int(os.environ.get("ELVIN_STRESS_MAX_FILES", "6") or 6))
MAX_OFFICE_PER_KIND = 2
MAX_TRIPS = 2
MAX_ESTIMATES = 1
MAX_CODE_RUNS = 1
CHAT_REPLY_TIMEOUT_S = 240.0
JOB_TIMEOUT_S = 240.0


# ====================================================================================== shared run state
class RunState:
    """Module-level state shared by every simulated user (gevent: no locks needed around plain dict/set ops)."""

    def __init__(self) -> None:
        self.cookies: dict[str, str] = {}
        self.csrf = ""
        self.host = ""
        self.password = ""
        self.api_key = os.environ.get("ELVIN_STRESS_API_KEY", "")
        self.started = 0.0
        self.error = ""
        self.routes: dict[str, Any] = {}
        self.skips: dict[str, dict[str, str]] = defaultdict(dict)
        self.notes: dict[str, list[str]] = defaultdict(list)
        self.backpressure: Counter[str] = Counter()
        self.live: dict[str, set[int | str]] = defaultdict(set)   # created, not cleaned up yet
        self.ours: dict[str, set[int | str]] = defaultdict(set)   # everything this run created
        self.binned: dict[str, list[int]] = defaultdict(list)     # the test's own items in the recycle bin
        self.made: Counter[str] = Counter()
        self.jobs: dict[str, str] = {}                            # job id -> feature (artifacts cleaned at the end)
        self.flags: set[str] = set()
        self.notices: list[int] = []
        self.history_before: set[int] = set()
        self.symbol = ""
        self.csv_id: int | None = None
        self.cleanup: dict[str, Any] = {}
        self.sem = {"browser": BoundedSemaphore(1), "voice": BoundedSemaphore(1), "csv": BoundedSemaphore(1)}
        self.unrun: dict[type, list[str]] = {}  # per user class: enabled tasks that have not run yet in this run

    def first_pass(self, user_class: type, current: str, *, pick: bool = True) -> str | None:
        """Coverage first: until every enabled task of ``user_class`` ran once, each task pick also runs one task
        that has not run yet (weights alone could miss a feature in a short or small run). Marks ``current`` as run
        and returns the task to run first (``pick``), if any."""
        pending = self.unrun.get(user_class)
        if pending is None:
            names = list(dict.fromkeys(getattr(t, "__name__", "") for t in getattr(user_class, "tasks", [])))
            random.shuffle(names)
            pending = self.unrun[user_class] = [n for n in names if n]
        if current in pending:
            pending.remove(current)
        return pending.pop() if pick and pending else None

    def skip(self, feature: str, item: str, reason: str) -> None:
        self.skips[feature].setdefault(item, " ".join(str(reason).split())[:300])

    def note(self, feature: str, text: str) -> None:
        text = " ".join(str(text).split())[:300]
        if text not in self.notes[feature]:
            self.notes[feature].append(text)

    def track(self, kind: str, ident: Any) -> None:
        if ident is not None:
            self.live[kind].add(ident)
            self.ours[kind].add(ident)

    def theirs(self, kind: str, items: list[Any], name_key: str = "") -> list[dict[str, Any]]:
        """List items that are not this test's own (those may be deleted by another simulated user any moment):
        not tracked, not named stress-..., and created before the run started (AI-made items get AI titles)."""
        return [i for i in items if isinstance(i, dict) and isinstance(i.get("id"), int)
                and i["id"] not in self.ours[kind] and not str(i.get(name_key) or "").startswith(PREFIX)
                and not self._made_during_run(i.get("created_at"))]

    def _made_during_run(self, stamp: Any) -> bool:
        try:
            return bool(stamp) and datetime.fromisoformat(str(stamp)).timestamp() >= self.started - 2
        except ValueError:
            return False

    def done(self, kind: str, ident: Any) -> None:
        self.live[kind].discard(ident)

    def to_bin(self, kind: str, ident: int) -> None:
        self.done(kind, ident)
        if ident not in self.binned[kind]:
            self.binned[kind].append(ident)

    def take_binned(self, kind: str) -> int | None:
        return self.binned[kind].pop() if self.binned[kind] else None

    def reserve(self, kind: str, limit: int) -> bool:
        """Take one of ``limit`` creation slots for ``kind`` in this run."""
        if self.made[kind] >= limit:
            return False
        self.made[kind] += 1
        return True

    def once(self, flag: str) -> bool:
        if flag in self.flags:
            return False
        self.flags.add(flag)
        return True


STATE = RunState()


# ====================================================================================== small helpers
def _uid() -> str:
    return uuid.uuid4().hex[:10]


def _name(kind: str) -> str:
    return f"{PREFIX}{kind}-{_uid()}"


def _json(r: Any) -> Any:
    if r is None:
        return {}
    try:
        return r.json()
    except ValueError:
        return {}


def _detail(r: Any) -> str:
    if r is None:
        return "no response"
    if not r.status_code and getattr(r, "error", None):
        return f"{type(r.error).__name__}: {str(r.error)[:160]}"
    body = _json(r)
    if isinstance(body, dict) and isinstance(body.get("detail"), str):
        return body["detail"][:240]
    return (r.text or "")[:240].replace("\n", " ")


def _png(width: int = 64, height: int = 40) -> bytes:
    """A tiny valid PNG: a black rectangle outline on white (a 'drawing' for the estimator)."""
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            edge = (x in (8, width - 9) and 8 <= y <= height - 9) or (y in (8, height - 9) and 8 <= x <= width - 9)
            row += b"\x00\x00\x00" if edge else b"\xff\xff\xff"
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"".join(rows))) + \
        chunk(b"IEND", b"")


def _cipher_blob() -> str:
    """A vault entry the way the browser stores one: ``{"v":1,"iv","ct"}`` with random bytes (never plaintext)."""
    iv = base64.b64encode(os.urandom(12)).decode()
    ct = base64.b64encode(os.urandom(64)).decode()
    return json.dumps({"v": 1, "iv": iv, "ct": ct}, separators=(",", ":"))


def _csv_bytes() -> bytes:
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    lines = ["month,sales,cost,visitors"]
    for i, month in enumerate(months):
        lines.append(f"{month},{120 + i * 9 + random.randint(0, 15)},{80 + i * 4},{900 + i * 37}")
    return ("\n".join(lines) + "\n").encode()


def _flow(environment: Any, feature: str, label: str, ms: float, error: str | None = None) -> None:
    """A measured step that is not one HTTP request (time to the first streamed token, a whole job...)."""
    environment.events.request.fire(request_type="FLOW", name=f"[{feature}] {label}", response_time=ms,
                                    response_length=0, exception=RuntimeError(error) if error else None,
                                    context={})


def guarded(feature: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """An unexpected error in one feature task is recorded as a failure of that feature; the user goes on. Also
    schedules the coverage-first pass (:meth:`RunState.first_pass`)."""
    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def inner(self: Any, *args: Any, _chained: bool = False, **kwargs: Any) -> Any:
            missing = STATE.first_pass(type(self), fn.__name__, pick=not _chained)
            if missing and missing != fn.__name__:
                getattr(self, missing)(_chained=True)
            try:
                return fn(self, *args, **kwargs)
            except (StopUser, RescheduleTask, RescheduleTaskImmediately, InterruptTaskSet):
                raise
            except Exception as exc:  # noqa: BLE001 - one broken step must not stop the simulated user
                _flow(self.environment, feature, f"task {fn.__name__}", 0, f"{type(exc).__name__}: {exc}"[:300])
                return None
        return inner
    return wrap


# ====================================================================================== start: login + detection
def _session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def _unsafe_headers(host: str) -> dict[str, str]:
    return {"Accept": "application/json", "X-CSRF-Token": STATE.csrf, "X-Idempotency-Key": uuid.uuid4().hex,
            "Origin": host}


def _status(s: requests.Session | None, host: str, path: str, accept: str = "application/json") -> int:
    try:
        sess = s or _session()
        return sess.get(f"{host}{path}", headers={"Accept": accept}, allow_redirects=False, timeout=30).status_code
    except requests.RequestException:
        return 0


def _get_json(s: requests.Session, host: str, path: str) -> Any:
    try:
        r = s.get(f"{host}{path}", headers={"Accept": "application/json"}, allow_redirects=False, timeout=30)
        return r.json() if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None


def _detect(s: requests.Session, host: str) -> None:
    """Which optional endpoints this build has, and what the instance offers (skip reasons for the rest)."""
    routes = STATE.routes
    # GET on a POST-only route answers 405 when the route exists, 404 when it does not.
    routes["regenerate"] = _status(s, host, "/api/chats/0/messages/0/regenerate") == 405
    if not routes["regenerate"]:
        STATE.skip("chat", "regenerate", "no regenerate endpoint in this build")
    routes["help_page"] = _status(s, host, "/help", "text/html") == 200
    routes["help_search"] = _status(s, host, "/api/help/search?q=elvin") == 200
    if not routes["help_page"]:
        STATE.skip("help", "/help page", "not in this build (404)")
    if not routes["help_search"]:
        STATE.skip("help", "/api/help/search", "not in this build (404)")
    routes["help_public"] = _status(None, host, "/help", "text/html") == 200
    code = _status(None, host, "/stress", "text/html")
    routes["stress_public"] = code == 200
    if code != 200:
        why = "not in this build (404)" if code == 404 else f"not public (HTTP {code})"
        STATE.skip("public", "/stress summary", why)
    code = _status(None, host, "/legal", "text/html")
    routes["legal_public"] = code == 200
    if code != 200:
        STATE.skip("public", "/legal", "needs a login in this build" if code in (303, 401) else f"HTTP {code}")
    routes["local_agent"] = next((p for p in LOCAL_AGENT_PATHS if _status(s, host, p) == 200), "")
    if not routes["local_agent"]:
        STATE.skip("devices", "local agent status", "no local-agent endpoint in this build")
    meta = _get_json(s, host, "/api/vault/meta") or {}
    routes["vault"] = bool(meta.get("exists"))
    if not routes["vault"]:
        STATE.skip("vault", "create + delete an item", "no vault yet (creating one needs the owner's master password)")
    status = _get_json(s, host, "/api/browser/status") or {}
    routes["browser"] = bool(status.get("enabled", True))
    if not routes["browser"]:
        STATE.skip("browser", "open / scan / read / close", f"browser disabled: {status.get('reason') or '?'}")
    sandbox = (_get_json(s, host, "/api/code/status") or {}).get("sandbox") or {}
    routes["sandbox"] = bool(sandbox.get("available"))
    if not routes["sandbox"]:
        STATE.skip("code", "sandbox run", f"sandbox unavailable: {sandbox.get('reason') or '?'}")
    watch = (_get_json(s, host, "/api/market/watchlist") or {}).get("items") or []
    STATE.symbol = next((str(w.get("symbol")) for w in watch if isinstance(w, dict) and w.get("symbol")), "")
    if not STATE.symbol:
        STATE.skip("insights", "Monte Carlo", "the market watchlist is empty")
    # Browser history is capped at 5000 entries: near the cap a visit would prune the owner's oldest entries.
    history = _get_json(s, host, "/api/browser/history?offset=4900&limit=1") or {}
    if history.get("items"):
        routes["browser"] = False
        STATE.skip("browser", "open / scan / read / close", "browser history is near its 5000-entry cap: a visit "
                                                             "would prune your oldest entries")
    before = _get_json(s, host, "/api/browser/history?q=example.com&limit=200") or {}
    STATE.history_before = {int(h["id"]) for h in before.get("items") or [] if isinstance(h, dict) and "id" in h}
    if not AI_ENABLED:
        for feature, item in AI_ITEMS.items():
            STATE.skip(feature, item, "AI endpoints off (--no-ai)")
    if not MEDIA_ENABLED:
        for feature, item in MEDIA_ITEMS.items():
            STATE.skip(feature, item, "GPU generation off (run with --with-media)")
    if not STATE.api_key:
        STATE.skip("openai", "/v1 calls", "no temporary API key (run_stress.py --no-db)")
    STATE.note("skills", "read only: deleting or importing a skill needs an approval with the password")


def _load_bin(s: requests.Session, host: str) -> None:
    """This test's own items earlier runs left in the recycle bin: reused (restored) before anything new is made, and
    they count against the per-run caps."""
    offset: int | None = 0
    for _ in range(20):
        page = _get_json(s, host, f"/api/files/recycle?limit=100&offset={offset}") or {}
        for item in page.get("items") or []:
            if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                continue
            kind = next((k for k, rx in BIN_PATTERNS.items() if rx.match(str(item.get("name") or ""))), None)
            if kind and item["id"] not in STATE.binned[kind]:
                STATE.binned[kind].append(item["id"])
                STATE.made[kind] += 1
        offset = page.get("next_offset")
        if offset is None:
            break


def _own_notices(s: requests.Session, host: str, since: float) -> None:
    """The sign-in notice our own login created (the only notification the test marks as read)."""
    page = _get_json(s, host, "/api/notifications?limit=10") or {}
    for n in page.get("items") or []:
        if not isinstance(n, dict) or n.get("title") != "New sign-in":
            continue
        if not str(n.get("body") or "").startswith("Browser on Device"):
            continue
        try:
            created = datetime.fromisoformat(str(n.get("created_at"))).timestamp()
        except (TypeError, ValueError):
            continue
        if created >= since - 5:
            STATE.notices.append(int(n["id"]))
            break


@events.test_start.add_listener
def _login_once(environment: Any, **_: Any) -> None:
    host = (environment.host or "").rstrip("/")
    user = os.environ.get("ELVIN_STRESS_USER", "")
    password = os.environ.get("ELVIN_STRESS_PASSWORD", "")
    STATE.host, STATE.password = host, password

    def abort(message: str) -> None:
        STATE.error = message
        log.error(message)
        environment.process_exit_code = 2
        if environment.runner:
            environment.runner.quit()

    if not host or not user or not password:
        abort("ELVIN_STRESS_USER / ELVIN_STRESS_PASSWORD / --host are required")
        return
    s = _session()
    STATE.started = time.time()
    try:
        page = s.get(f"{host}/auth/login", timeout=30)
        token = CSRF_FIELD.search(page.text)
        r = s.post(f"{host}/auth/login", data={"username": user, "password": password,
                                               "csrf_token": token.group(1) if token else ""},
                   allow_redirects=False, timeout=30)
    except requests.RequestException as exc:
        abort(f"Elvin Ace is not reachable at {host} ({type(exc).__name__})")
        return
    if r.status_code != 303:
        abort(f"login failed (HTTP {r.status_code}) - check the admin login in the env file")
        return
    legal = s.get(f"{host}/legal", headers={"accept": "text/html"}, timeout=30)
    if "I understand and accept" in legal.text:
        tok = CSRF_FIELD.search(legal.text)
        s.post(f"{host}/legal/accept", data={"csrf_token": tok.group(1) if tok else ""}, allow_redirects=False,
               timeout=30)
    page = s.get(f"{host}/chat", headers={"accept": "text/html"}, timeout=30)
    meta = CSRF_META.search(page.text)
    STATE.cookies = s.cookies.get_dict()
    STATE.csrf = meta.group(1) if meta else ""
    _detect(s, host)
    _load_bin(s, host)
    _own_notices(s, host, STATE.started)
    found = sorted(k for k, v in STATE.routes.items() if v)
    log.warning("logged in once; AI %s, media %s; optional features present: %s", "on" if AI_ENABLED else "off",
                "on" if MEDIA_ENABLED else "off", ", ".join(found) or "none")


# ====================================================================================== end: cleanup + coverage
CLEANUP: dict[str, tuple[str, str]] = {
    "chat": ("DELETE", "/api/chats/{id}"), "memory": ("DELETE", "/api/memories/{id}"),
    "knowledge": ("DELETE", "/api/knowledge/{id}"), "note": ("DELETE", "/api/notes/{id}"),
    "todo": ("DELETE", "/api/todos/{id}"), "contact": ("DELETE", "/api/contacts/{id}"),
    "character": ("DELETE", "/api/characters/{id}"), "vault": ("DELETE", "/api/vault/items/{id}"),
    "viz": ("DELETE", "/api/viz/{id}"), "plan": ("DELETE", "/api/plans/{id}"),
    "draft": ("DELETE", "/api/mail/messages/{id}"), "tab": ("DELETE", "/api/browser/tabs/{id}"),
    "media": ("DELETE", "/api/media/items/{id}"), "office": ("DELETE", "/api/office/files/{id}"),
    "file": ("DELETE", "/api/files/{id}"), "project": ("POST", "/api/projects/{id}/delete"),
}
#: Order matters: chats before projects, media items before their files, plans before charts.
CLEANUP_ORDER = ("tab", "chat", "plan", "viz", "media", "memory", "knowledge", "note", "todo", "contact",
                 "character", "vault", "draft", "office", "file", "project")
KIND_FEATURE = {"chat": "chat", "memory": "memory", "knowledge": "knowledge", "note": "productivity",
                "todo": "productivity", "contact": "productivity", "character": "characters", "vault": "vault",
                "viz": "charts", "plan": "planner", "draft": "mail", "tab": "browser", "media": "media",
                "office": "office", "file": "files", "project": "projects"}


def _artifacts(result: Any) -> list[tuple[str, int]]:
    """Objects a finished job created (deleted at the end): charts, plans, media items + files, learned items."""
    if not isinstance(result, dict):
        return []
    out: list[tuple[str, int]] = []
    for key, kind in (("viz_id", "viz"), ("plan_id", "plan"), ("estimate_id", "plan"),
                      ("learned_pending", "knowledge")):
        if isinstance(result.get(key), int):
            out.append((kind, result[key]))
    out += [("media", int(i)) for i in result.get("media_ids") or [] if isinstance(i, int)]
    out += [("file", int(i)) for i in result.get("file_ids") or [] if isinstance(i, int)]
    return out


def _sweep(environment: Any) -> None:
    """Delete everything this run created that is still there (users stopped mid-task, unfinished jobs)."""
    host = STATE.host
    s = _session()
    s.cookies.update(STATE.cookies)
    report: dict[str, Any] = {"deleted": Counter(), "failed": Counter(), "jobs_cancelled": 0}

    def send(method: str, path: str, body: Any = None) -> int:
        try:
            return s.request(method, f"{host}{path}", json=body, headers=_unsafe_headers(host), timeout=60).status_code
        except requests.RequestException:
            return 0

    deadline = time.monotonic() + 90
    for job_id in list(STATE.jobs):
        data = _get_json(s, host, f"/api/jobs/{job_id}") or {}
        while data.get("status") not in JOB_FINAL and time.monotonic() < deadline:
            gevent.sleep(2)
            data = _get_json(s, host, f"/api/jobs/{job_id}") or {}
        if data.get("status") not in JOB_FINAL:
            send("POST", f"/api/jobs/{job_id}/cancel")
            report["jobs_cancelled"] += 1
            gevent.sleep(3)
            data = _get_json(s, host, f"/api/jobs/{job_id}") or {}
        for kind, ident in _artifacts(data.get("result")):
            STATE.track(kind, ident)
        STATE.jobs.pop(job_id, None)
    for kind in CLEANUP_ORDER:
        method, template = CLEANUP[kind]
        for ident in list(STATE.live.get(kind, ())):
            body = {"delete_files": True, "password": STATE.password} if kind == "project" else None
            code = send(method, template.format(id=ident), body)
            if kind == "project" and code in (403, 429):
                code = send(method, template.format(id=ident), {"delete_files": False})
            if code in (200, 404):  # 404: already gone
                report["deleted"][kind] += 1
                if kind in ("file", "office") and code == 200:
                    STATE.to_bin(kind, int(ident))
                STATE.done(kind, ident)
            else:
                report["failed"][kind] += 1
    _clean_history(s, host, send)
    left = {k: len(v) for k, v in STATE.binned.items() if v}
    files = sum(v for k, v in left.items() if not k.startswith("office"))
    if files:
        STATE.note("files", f"{files} stress- file(s) left in the recycle bin (purging needs your approval; the bin "
                            "empties itself after 30 days)")
    office = sum(v for k, v in left.items() if k.startswith("office"))
    if office:
        STATE.note("office", f"{office} stress- document(s) left in the recycle bin (purging needs your approval; "
                             "the bin empties itself after 30 days)")
    for kind, n in report["failed"].items():
        STATE.note(KIND_FEATURE.get(kind, "files"), f"cleanup could not delete {n} {kind} item(s) - look for "
                                                    "'stress-' names")
    report["deleted"] = dict(report["deleted"])
    report["failed"] = dict(report["failed"])
    report["recycle_bin"] = left
    STATE.cleanup = report


def _clean_history(s: requests.Session, host: str, send: Callable[..., int]) -> None:
    """Browser-history entries of the test's example.com visits (never an entry that existed before the run)."""
    if not STATE.flags & {"browser-visited"}:
        return
    page = _get_json(s, host, "/api/browser/history?q=example.com&limit=200") or {}
    for item in page.get("items") or []:
        if isinstance(item, dict) and isinstance(item.get("id"), int) and item["id"] not in STATE.history_before:
            send("DELETE", f"/api/browser/history/{item['id']}")


def _write_coverage(environment: Any) -> None:
    """Per-feature numbers (Locust's histograms merged per feature) + skip reasons for run_stress.py."""
    if not COVERAGE_FILE:
        return
    from locust.stats import StatsEntry

    groups: dict[str, Any] = {}
    flows: dict[str, list[Any]] = defaultdict(list)
    names: Counter[str] = Counter()
    flow_failures: Counter[str] = Counter()
    for (name, method), entry in environment.stats.entries.items():
        key = feature_of(name)
        if method == "FLOW":
            flows[key].append(entry)
            flow_failures[key] += entry.num_failures
            continue
        if key not in groups:
            groups[key] = StatsEntry(environment.stats, key, "")
        groups[key].extend(entry)
        names[key] += 1
    features: dict[str, Any] = {}
    for key in {*groups, *flows}:
        e = groups.get(key)
        n = e.num_requests if e else 0
        features[key] = {
            "requests": n, "failures": (e.num_failures if e else 0) + flow_failures[key],
            "p50": e.get_response_time_percentile(0.5) if n else 0, "p95": e.get_response_time_percentile(0.95) if n
            else 0, "p99": e.get_response_time_percentile(0.99) if n else 0, "max": e.max_response_time if n else 0,
            "avg": round(e.avg_response_time, 1) if n else 0, "endpoints": names[key],
            "backpressure": STATE.backpressure[key], "exact": True}
        for flow in flows.get(key, []):
            if flow.num_requests:
                label = flow.name.split("] ", 1)[-1]
                STATE.note(key, f"{label}: {flow.num_requests}x, p95 {flow.get_response_time_percentile(0.95):.0f} ms"
                                + (f", {flow.num_failures} failed" if flow.num_failures else ""))
    for key, n in STATE.backpressure.items():
        if n:
            STATE.note(key, f"{n} answer(s) were designed back-pressure (409/429)")
    data = {"version": 1, "ai": AI_ENABLED, "media": MEDIA_ENABLED, "error": STATE.error, "features": features,
            "skips": {k: dict(v) for k, v in STATE.skips.items()},
            "notes": {k: list(v) for k, v in STATE.notes.items()},
            "routes": {k: v for k, v in STATE.routes.items() if isinstance(v, bool | str)}, "cleanup": STATE.cleanup}
    try:
        Path(COVERAGE_FILE).write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
    except OSError as exc:
        log.error("could not write the coverage file: %s", exc)


@events.test_stop.add_listener
def _finish(environment: Any, **_: Any) -> None:
    """Sweep leftovers, write the coverage file, then sign the shared session out (it never counts against the
    10 active logins afterwards)."""
    if STATE.cookies:
        try:
            _sweep(environment)
        except Exception as exc:  # noqa: BLE001 - the coverage file and the logout must still happen
            log.error("cleanup sweep failed: %s: %s", type(exc).__name__, exc)
            STATE.note("files", f"the final cleanup sweep failed ({type(exc).__name__}) - look for 'stress-' items")
    _write_coverage(environment)
    if not STATE.host or not STATE.cookies:
        return
    try:
        s = _session()
        s.cookies.update(STATE.cookies)
        page = s.get(f"{STATE.host}/chat", headers={"accept": "text/html"}, timeout=30)
        token = CSRF_META.search(page.text) or CSRF_FIELD.search(page.text)
        s.post(f"{STATE.host}/auth/logout", data={"csrf_token": token.group(1) if token else ""},
               allow_redirects=False, timeout=30)
    except requests.RequestException:
        log.warning("could not sign the stress-test session out")


# ====================================================================================== the simulated users
class Client(HttpUser):
    """Request helpers shared by both user classes."""

    abstract = True

    def on_start(self) -> None:
        self.client.headers["User-Agent"] = USER_AGENT

    def _headers(self, method: str, accept: str) -> dict[str, str]:
        headers = {"Accept": accept}
        if method not in ("GET", "HEAD", "OPTIONS"):
            headers.update({"X-CSRF-Token": STATE.csrf, "X-Idempotency-Key": uuid.uuid4().hex,
                            "Origin": self.host.rstrip("/")})
        return headers

    def call(self, feature: str, method: str, path: str, label: str | None = None, *, ok: tuple[int, ...] = (200,),
             allow: tuple[int, ...] = (), bp: tuple[int, ...] = (429,), accept: str = "application/json",
             check: Callable[[Any], bool] | None = None, timeout: float = 60.0, **kwargs: Any) -> Any:
        """One request named ``[feature] METHOD label``. Returns the response for ``ok`` / ``allow`` statuses;
        ``bp`` statuses are designed back-pressure (success, counted); anything else is a failure (None)."""
        name = f"[{feature}] {method} {label or path.split('?')[0]}"
        with self.client.request(method, path, name=name, headers=self._headers(method, accept), catch_response=True,
                                 allow_redirects=False, timeout=timeout, **kwargs) as r:
            code = r.status_code
            if code in ok or code in allow:
                if check is not None and code in ok and not check(r):
                    r.failure(f"HTTP {code} with unexpected content: {(r.text or '')[:120]!r}")
                    return None
                r.success()
                return r
            if code in bp:
                r.success()
                STATE.backpressure[feature] += 1
                return None
            r.failure(f"HTTP {code}: {_detail(r)}")
            return None

    def page(self, feature: str, path: str, label: str | None = None) -> bool:
        name = f"[{feature}] page {label or path}"
        with self.client.get(path, name=name, headers={"Accept": "text/html"}, catch_response=True,
                             allow_redirects=False, timeout=60) as r:
            if r.status_code == 200 and "<html" in (r.text or "")[:3000].lower():
                r.success()
                return True
            if r.status_code == 429:
                r.success()
                STATE.backpressure[feature] += 1
                return False
            r.failure(f"HTTP {r.status_code}" + (f" -> {r.headers.get('location')}" if r.is_redirect else ""))
            return False

    def flow(self, feature: str, label: str, ms: float, error: str | None = None) -> None:
        _flow(self.environment, feature, label, ms, error)


class ElvinUser(Client):
    """One device of the owner: browses every feature, writes and cleans up stress- items, and (tag ai) asks the AI."""

    weight = 12
    wait_time = between(1, 4)

    def on_start(self) -> None:
        super().on_start()
        self.client.cookies.update(STATE.cookies)
        self.chat_ids: list[int] = []
        self.office_turn = random.randrange(3)

    # ---------------------------------------------------------------------------------------- shared flows
    def wait_job(self, feature: str, job_id: str, label: str, timeout: float = JOB_TIMEOUT_S,
                 benign: Callable[[str], bool] | None = None) -> dict[str, Any] | None:
        """Poll a queued job until it ends; the whole job is recorded as one FLOW sample ``[feature] job <label>``.
        ``benign(error)`` marks failures that describe the instance, not the app (e.g. no market data yet)."""
        STATE.jobs[job_id] = feature
        started = time.monotonic()
        delay = 0.5
        while time.monotonic() - started < timeout:
            r = self.call(feature, "GET", f"/api/jobs/{job_id}", "/api/jobs/[id] (poll)", allow=(404,))
            if r is not None and r.status_code == 404:
                self.flow(feature, f"job {label}", (time.monotonic() - started) * 1000, "the job disappeared")
                STATE.jobs.pop(job_id, None)
                return None
            data = _json(r) if r is not None else {}
            if data.get("status") in JOB_FINAL:
                ms = (time.monotonic() - started) * 1000
                error = None if data["status"] == "succeeded" else f"job {data['status']}: {data.get('error') or ''}"
                if error and benign is not None and benign(error):
                    error = None
                self.flow(feature, f"job {label}", ms, error)
                STATE.jobs.pop(job_id, None)
                return data
            gevent.sleep(delay)
            delay = min(2.0, delay * 1.5)
        self.flow(feature, f"job {label}", timeout * 1000,
                  f"not finished after {timeout:.0f} s (cleaned up at the end)")
        return None

    def stream_reply(self, chat_id: int, message_id: int | None, *, label: str = "reply",
                     before: str | None = None) -> dict[str, Any] | None:
        """Follow a streamed reply the way a page that (re)opens the chat does: poll the messages until the reply
        is final. Records time to the first streamed text and to the end (FLOW samples)."""
        started = time.monotonic()
        first = None
        seen_busy = before is None
        while time.monotonic() - started < CHAT_REPLY_TIMEOUT_S:
            r = self.call("chat", "GET", f"/api/chats/{chat_id}/messages?limit=8", "/api/chats/[id]/messages (stream)")
            items = _json(r).get("items") or [] if r is not None else []
            replies = [m for m in items if isinstance(m, dict) and m.get("role") == "assistant"]
            msg = next((m for m in replies if m.get("id") == message_id), None) or (replies[-1] if replies else None)
            if msg is not None:
                content = str(msg.get("content") or "")
                if msg.get("status") not in REPLY_FINAL:
                    seen_busy = True
                if first is None and content and content != before and (seen_busy or before is None):
                    first = time.monotonic()
                    self.flow("chat", f"{label}: first token", (first - started) * 1000)
                final = msg.get("status") in REPLY_FINAL and (seen_busy or content != before)
                if final:
                    ok = msg.get("status") == "done"
                    self.flow("chat", f"{label}: complete", (time.monotonic() - started) * 1000,
                              None if ok else f"reply {msg.get('status')}: {content[:120]}")
                    return msg
            gevent.sleep(0.5 if time.monotonic() - started < 5 else 1.0)
        self.flow("chat", f"{label}: complete", CHAT_REPLY_TIMEOUT_S * 1000,
                  f"no final reply after {CHAT_REPLY_TIMEOUT_S:.0f} s")
        return None

    def delete_project(self, feature: str, project_id: int) -> None:
        r = self.call(feature, "POST", f"/api/projects/{project_id}/delete", "/api/projects/[id]/delete",
                      json={"delete_files": True, "password": STATE.password}, allow=(403, 404), bp=(429,))
        if r is None or r.status_code == 403:  # password checks locked: keep the (empty) folder instead
            r = self.call(feature, "POST", f"/api/projects/{project_id}/delete", "/api/projects/[id]/delete",
                          json={"delete_files": False}, allow=(404,))
        if r is not None:
            STATE.done("project", project_id)

    def upload(self, feature: str, path: str, filename: str, data: bytes, mime: str, field: str = "files",
               form: dict[str, str] | None = None, label: str | None = None) -> Any:
        return self.call(feature, "POST", path, label, files={field: (filename, data, mime)}, data=form or {},
                         timeout=120)

    def restore_binned(self, feature: str, kind: str, label: str) -> int | None:
        """Restore one of this test's own items from the recycle bin (None when there is none or it is gone)."""
        while (file_id := STATE.take_binned(kind)) is not None:
            r = self.call(feature, "POST", f"/api/files/{file_id}/restore", label, allow=(404, 409))
            if r is not None and r.status_code == 200:
                return file_id
        return None

    def ensure_csv(self, feature: str) -> int | None:
        """One small CSV per run for the charts flows (deleted to the recycle bin at the end)."""
        if STATE.csv_id:
            return STATE.csv_id
        with STATE.sem["csv"]:
            if STATE.csv_id:
                return STATE.csv_id
            fid = self.restore_binned(feature, "csv", "/api/files/[id]/restore (csv)")
            if fid is None:
                r = self.upload(feature, "/api/data/upload", f"{_name('sheet')}.csv", _csv_bytes(), "text/csv",
                                field="file", form={"purpose": "sheet"})
                fid = _json(r).get("id") if r is not None else None
            if isinstance(fid, int):
                STATE.csv_id = fid
                STATE.track("file", fid)
        return STATE.csv_id

    # ---------------------------------------------------------------------------------------- chat
    @task(3)
    @guarded("chat")
    def chat_browse(self) -> None:
        offset: int | None = 0
        for _ in range(3):
            r = self.call("chat", "GET", f"/api/chats?limit=20&offset={offset}&all=true", "/api/chats?offset=[n]")
            page = _json(r)
            if not page:
                break
            self.chat_ids = [c["id"] for c in STATE.theirs("chat", page.get("items") or [], "title")][:20] \
                or self.chat_ids
            offset = page.get("next_offset")
            if offset is None:
                break
        if self.chat_ids:
            self.call("chat", "GET", f"/api/chats/{random.choice(self.chat_ids)}/messages?limit=40",
                      "/api/chats/[id]/messages")
        self.page("chat", "/chat")

    @task(2)
    @guarded("chat")
    def chat_crud(self) -> None:
        r = self.call("chat", "POST", "/api/chats", json={"title": _name("chat"), "effort": "low"})
        chat_id = _json(r).get("id")
        if not isinstance(chat_id, int):
            return
        STATE.track("chat", chat_id)
        self.call("chat", "GET", f"/api/chats/{chat_id}", "/api/chats/[id]")
        self.call("chat", "PATCH", f"/api/chats/{chat_id}", "/api/chats/[id]",
                  json={"title": f"{_name('chat')} renamed"})
        self.call("chat", "GET", f"/api/chats/{chat_id}/messages?limit=40", "/api/chats/[id]/messages")
        self.page("chat", f"/chat/{chat_id}", "/chat/[id]")
        self.call("chat", "GET", f"/api/chats/{chat_id}/export?format=md", "/api/chats/[id]/export", accept="*/*")
        self.call("chat", "GET", f"/api/chats?q={PREFIX}&limit=10&all=true", "/api/chats?q=")
        if self.call("chat", "DELETE", f"/api/chats/{chat_id}", "/api/chats/[id]") is not None:
            STATE.done("chat", chat_id)

    @tag("ai")
    @task(3)
    @guarded("chat")
    def chat_ai(self) -> None:
        if not AI_ENABLED:
            return
        r = self.call("chat", "POST", "/api/chats", json={"title": _name("chat-ai"), "effort": "low"})
        chat_id = _json(r).get("id")
        if not isinstance(chat_id, int):
            return
        STATE.track("chat", chat_id)
        try:
            text = f"{_name('msg')}: reply with one short sentence about {random.choice(TOPICS)}."
            r = self.call("chat", "POST", f"/api/chats/{chat_id}/messages", "/api/chats/[id]/messages (send AI)",
                          json={"content": text, "effort": "low"}, bp=EXPECTED_BACKPRESSURE)
            if r is None:
                return
            assistant = (_json(r).get("assistant_message") or {}).get("id")
            reply = self.stream_reply(chat_id, assistant)
            if reply and reply.get("status") == "done" and STATE.routes.get("regenerate"):
                rr = self.call("chat", "POST", f"/api/chats/{chat_id}/messages/{reply['id']}/regenerate",
                               "/api/chats/[id]/messages/[id]/regenerate", json={"effort": "low"},
                               bp=EXPECTED_BACKPRESSURE)
                if rr is not None:
                    body = _json(rr)
                    new_id = ((body.get("assistant_message") or {}).get("id") if isinstance(body, dict) else None)
                    self.stream_reply(chat_id, new_id or reply["id"], label="regenerated reply",
                                      before=None if new_id and new_id != reply["id"] else reply.get("content"))
            self.call("chat", "GET", f"/api/chats/{chat_id}/export?format=json", "/api/chats/[id]/export", accept="*/*")
        finally:
            if self.call("chat", "DELETE", f"/api/chats/{chat_id}", "/api/chats/[id]") is not None:
                STATE.done("chat", chat_id)

    # ---------------------------------------------------------------------------------------- projects
    @task(1)
    @guarded("projects")
    def projects(self) -> None:
        self.page("projects", "/projects")
        self.call("projects", "GET", "/api/projects?limit=50", "/api/projects")
        self.call("projects", "GET", "/api/projects?archived=true&limit=20", "/api/projects?archived=true")
        r = self.call("projects", "POST", "/api/projects", allow=(409,),
                      json={"name": _name("project"), "description": "Created by the stress test, deleted again.",
                            "color": "#7c5cff"})
        if r is not None and r.status_code == 409:
            STATE.skip("projects", "create + delete", f"project limit reached: {_detail(r)}")
            return
        project_id = _json(r).get("id")
        if not isinstance(project_id, int):
            return
        STATE.track("project", project_id)
        self.call("projects", "PATCH", f"/api/projects/{project_id}", "/api/projects/[id]",
                  json={"description": "stress test - renamed"})
        self.call("projects", "GET", f"/api/chats?project_id={project_id}&limit=10", "/api/chats?project_id=")
        self.delete_project("projects", project_id)

    # ---------------------------------------------------------------------------------------- memory
    @task(2)
    @guarded("memory")
    def memory(self) -> None:
        self.call("memory", "GET", f"/api/memory/search?q={random.choice(SEARCH_WORDS)}&limit=10", "/api/memory/search")
        self.call("memory", "GET", "/api/memory/overview?top=4", "/api/memory/overview")
        self.call("memory", "GET", "/api/memory/emotions?limit=20", "/api/memory/emotions")
        self.call("memory", "GET", "/api/memories?limit=20", "/api/memories")
        if random.random() < 0.3:
            self.page("memory", "/memory")
        content = f"{_name('memory')}: an event the stress test writes and deletes again"
        # kind "event" is never merged into an existing memory (no near-duplicate folding), so the id is ours
        r = self.call("memory", "POST", "/api/memories", json={"kind": "event", "content": content,
                                                               "importance": 0.1}, allow=(409, 422))
        data = _json(r)
        if r is not None and r.status_code != 200:
            STATE.skip("memory", "add + delete", f"refused: {_detail(r)}")
            return
        memory_id = data.get("id")
        if not isinstance(memory_id, int):
            return
        if data.get("merged") or not str(data.get("content") or "").startswith(PREFIX):
            STATE.note("memory", "a stress memory was merged into an existing one - left alone")
            return
        STATE.track("memory", memory_id)
        self.call("memory", "GET", f"/api/memory/search?q={quote(content[:30])}&limit=5", "/api/memory/search (own)")
        if self.call("memory", "DELETE", f"/api/memories/{memory_id}", "/api/memories/[id]") is not None:
            STATE.done("memory", memory_id)

    # ---------------------------------------------------------------------------------------- knowledge
    @task(1)
    @guarded("knowledge")
    def knowledge(self) -> None:
        self.call("knowledge", "GET", "/api/knowledge?limit=20", "/api/knowledge")
        self.call("knowledge", "GET", "/api/knowledge/domains")
        self.call("knowledge", "POST", "/api/knowledge/match",
                  json={"text": "Your parcel is on hold - pay the small customs fee today via this link",
                        "domains": []})
        if random.random() < 0.3:
            self.page("knowledge", "/knowledge")
        domain = f"stress-{_uid()[:8]}"  # its own domain: it can never be merged into one of your techniques
        r = self.call("knowledge", "POST", "/api/knowledge", allow=(400,), json={
            "domain": domain, "title": _name("technique"), "severity": "low",
            "description": "Created by the stress test and deleted again right away.",
            "indicators": {"phrases": [f"{PREFIX}phrase-{_uid()}"]}})
        if r is not None and r.status_code == 400:
            STATE.skip("knowledge", "teach + delete", f"refused: {_detail(r)}")
            return
        data = _json(r)
        item_id = data.get("id")
        if not isinstance(item_id, int) or data.get("merged") or data.get("duplicate_of"):
            return
        STATE.track("knowledge", item_id)
        self.call("knowledge", "GET", f"/api/knowledge/{item_id}", "/api/knowledge/[id]")
        self.call("knowledge", "PATCH", f"/api/knowledge/{item_id}", "/api/knowledge/[id]", json={"severity": "medium"})
        if self.call("knowledge", "DELETE", f"/api/knowledge/{item_id}", "/api/knowledge/[id]") is not None:
            STATE.done("knowledge", item_id)

    # ---------------------------------------------------------------------------------------- skills
    @task(1)
    @guarded("skills")
    def skills(self) -> None:
        r = self.call("skills", "GET", "/api/skills?limit=30", "/api/skills")
        names = [s.get("name") for s in (_json(r).get("items") or []) if isinstance(s, dict) and s.get("name")]
        self.call("skills", "GET", "/api/skills/stats")
        self.call("skills", "GET", "/api/skills/schema")
        self.call("skills", "GET", "/api/skills/tools")
        self.call("skills", "GET", "/api/skills/patterns?limit=10", "/api/skills/patterns")
        if names:
            name = random.choice(names)
            self.call("skills", "GET", f"/api/skills/{name}", "/api/skills/[name]")
            r = self.call("skills", "GET", f"/api/skills/{name}/raw", "/api/skills/[name]/raw", accept="text/markdown",
                          allow=(404, 409))
            if r is not None and r.status_code == 409:
                STATE.note("skills", f"skill {name}: file no longer matches its verified checksum")
        if random.random() < 0.3:
            self.page("skills", "/skills")

    # ---------------------------------------------------------------------------------------- files
    @task(2)
    @guarded("files")
    def files(self) -> None:
        f = "files"
        self.call(f, "GET", "/api/files?limit=20", "/api/files")
        self.call(f, "GET", "/api/files/tree")
        self.call(f, "GET", "/api/files/usage")
        self.call(f, "GET", "/api/files/recycle?limit=10", "/api/files/recycle")
        if random.random() < 0.3:
            self.page(f, "/files")
        # reuse one of this test's own files from the recycle bin before making a new one
        file_id = self.restore_binned(f, "file", "/api/files/[id]/restore")
        info: dict[str, Any] = {}
        if file_id is None:
            if not STATE.reserve("file", MAX_FILES):
                return  # every file this run may make is in use right now
            name = f"{_name('file')}.txt"
            r = self.upload(f, "/api/files/upload", name, f"{name}\nline two\n".encode(), "text/plain")
            body = _json(r)
            uploaded = body.get("files") or []
            if not uploaded:
                if r is not None:
                    self.flow(f, "upload accepted the file", 0, f"rejected: {body.get('rejected')}")
                return
            info = uploaded[0]
            file_id = info.get("id")
            if not isinstance(file_id, int):
                return
        STATE.track("file", file_id)
        info = _json(self.call(f, "GET", f"/api/files/{file_id}", "/api/files/[id]")) or info
        name = str(info.get("name") or "")
        self.call(f, "GET", f"/api/files?q={quote(name or PREFIX)}&limit=10", "/api/files?q=")
        self.call(f, "GET", f"/api/files/search?q={quote(name or PREFIX)}&limit=5", "/api/files/search")
        self.call(f, "GET", f"/api/files/{file_id}/text", "/api/files/[id]/text")
        self.call(f, "GET", f"/files/{file_id}/preview", "/files/[id]/preview", accept="*/*")
        edit = {"content": f"{name}\nline two\nedited by the stress test {_uid()}\n",
                "base_sha256": str(info.get("sha256") or ""), "note": "stress test edit"}
        self.call(f, "PUT", f"/api/files/{file_id}/text", "/api/files/[id]/text", json=edit)
        versions = (_json(self.call(f, "GET", f"/api/files/{file_id}/versions", "/api/files/[id]/versions"))
                    .get("items") or [])
        oldest = min((v.get("version_no") for v in versions if isinstance(v, dict) and v.get("version_no")),
                     default=1)
        self.call(f, "GET", f"/api/files/{file_id}/versions/{oldest}/diff", "/api/files/[id]/versions/[n]/diff")
        if self.call(f, "DELETE", f"/api/files/{file_id}", "/api/files/[id]") is None:
            return
        if self.call(f, "POST", f"/api/files/{file_id}/restore", "/api/files/[id]/restore") is None:
            STATE.to_bin("file", file_id)
            return
        # Purging needs the owner's approval: the file goes back to the recycle bin (and is reused next time).
        if self.call(f, "DELETE", f"/api/files/{file_id}", "/api/files/[id]") is not None:
            STATE.to_bin("file", file_id)

    # ---------------------------------------------------------------------------------------- office
    @task(2)
    @guarded("office")
    def office(self) -> None:
        f = "office"
        kind = list(OFFICE_KINDS)[self.office_turn % 3]
        self.office_turn += 1
        self.call(f, "GET", "/api/office/files?limit=12", "/api/office/files")
        self.call(f, "GET", f"/api/office/files?kind={kind}&limit=12", "/api/office/files?kind=")
        self.call(f, "GET", "/api/office/features")
        if random.random() < 0.3:
            self.page(f, "/office")
        file_id = self.restore_binned(f, f"office:{kind}", "/api/files/[id]/restore (office)")
        if file_id is None:
            if not STATE.reserve(f"office:{kind}", MAX_OFFICE_PER_KIND):
                return
            r = self.call(f, "POST", "/api/office/files", json={"kind": kind, "title": _name(kind)})
            file_id = _json(r).get("id")
            if not isinstance(file_id, int):
                return
        STATE.track("office", file_id)
        doc = _json(self.call(f, "GET", f"/api/office/files/{file_id}", "/api/office/files/[id]"))
        content = doc.get("content") if isinstance(doc.get("content"), dict) else None
        if content is not None:
            content["title"] = _name(kind)
            if kind == "doc":
                content.setdefault("blocks", []).append(
                    {"id": f"b{_uid()}", "type": "paragraph", "runs": [{"t": f"Stress test edit {_uid()}."}]})
            elif kind == "sheet" and content.get("sheets"):
                content["sheets"][0].setdefault("cells", {}).update(
                    {"A1": {"v": "stress"}, "B1": {"v": random.randint(1, 999)}, "C1": {"f": "=B1*2"}})
            self.call(f, "PUT", f"/api/office/files/{file_id}", "/api/office/files/[id]", allow=(409,),
                      json={"content": content, "base_version": doc.get("version"), "note": "stress test edit",
                            "client": "stress", "done": True})
        self.call(f, "GET", f"/api/office/files/{file_id}/versions", "/api/office/files/[id]/versions")
        fmt = OFFICE_KINDS[kind]
        self.call(f, "GET", f"/api/office/files/{file_id}/export?format={fmt}",
                  f"/api/office/files/[id]/export ({fmt})",
                  accept="*/*", timeout=120, check=lambda r: r.content[:2] == b"PK")
        self.page(f, f"/office/{kind}/{file_id}", f"/office/{kind}/[id]")
        if self.call(f, "DELETE", f"/api/office/files/{file_id}", "/api/office/files/[id]") is not None:
            STATE.done("office", file_id)
            STATE.to_bin(f"office:{kind}", file_id)

    # ---------------------------------------------------------------------------------------- charts
    @task(1)
    @guarded("charts")
    def charts(self) -> None:
        f = "charts"
        self.call(f, "GET", "/api/viz?limit=12", "/api/viz")
        self.call(f, "GET", "/api/data/files?purpose=sheet&limit=10", "/api/data/files")
        if random.random() < 0.3:
            self.page(f, "/charts")
        chart = {"type": "bar", "title": "Stress test", "labels": ["a", "b", "c", "d"],
                 "datasets": [{"label": "value", "data": [random.randint(1, 50) for _ in range(4)]}]}
        r = self.call(f, "POST", "/api/viz", allow=(409, 422), json={
            "title": _name("chart"), "chart": chart, "data": {}, "insight": "Made by the stress test.",
            "source_kind": "data"})
        if r is not None and r.status_code != 200:
            STATE.skip(f, "create + delete a chart", f"refused: {_detail(r)}")
            return
        viz_id = _json(r).get("id")
        if not isinstance(viz_id, int):
            return
        STATE.track("viz", viz_id)
        self.call(f, "GET", f"/api/viz/{viz_id}", "/api/viz/[id]")
        self.page(f, f"/charts/{viz_id}", "/charts/[id]")
        self.call(f, "GET", f"/api/viz/{viz_id}/questions", "/api/viz/[id]/questions")
        self.call(f, "PATCH", f"/api/viz/{viz_id}", "/api/viz/[id]", json={"title": f"{_name('chart')} renamed"})
        if self.call(f, "DELETE", f"/api/viz/{viz_id}", "/api/viz/[id]") is not None:
            STATE.done("viz", viz_id)
        csv_id = self.ensure_csv(f)
        if csv_id:
            self.call(f, "GET", f"/api/data/files/{csv_id}/download", "/api/data/files/[id]/download", accept="*/*")

    @tag("ai")
    @task(1)
    @guarded("charts")
    def charts_ai(self) -> None:
        if not AI_ENABLED:
            return
        f = "charts"
        csv_id = self.ensure_csv(f)
        if not csv_id:
            return
        r = self.call(f, "POST", "/api/data/analyze", json={"file_id": csv_id}, bp=EXPECTED_BACKPRESSURE)
        job_id = _json(r).get("job_id")
        if not job_id:
            return
        data = self.wait_job(f, job_id, "analyse CSV") or {}
        viz_id = (data.get("result") or {}).get("viz_id") if isinstance(data.get("result"), dict) else None
        if not isinstance(viz_id, int):
            return
        STATE.track("viz", viz_id)
        try:
            self.call(f, "GET", f"/api/viz/{viz_id}", "/api/viz/[id]")
            r = self.call(f, "POST", f"/api/viz/{viz_id}/questions", "/api/viz/[id]/questions",
                          json={"question": f"{_name('q')}: which month has the highest sales?"},
                          bp=EXPECTED_BACKPRESSURE)
            job = _json(r).get("job_id")
            if job:
                self.wait_job(f, job, "ask AI about a chart")
                self.call(f, "GET", f"/api/viz/{viz_id}/questions", "/api/viz/[id]/questions")
        finally:
            if self.call(f, "DELETE", f"/api/viz/{viz_id}", "/api/viz/[id]") is not None:
                STATE.done("viz", viz_id)

    # ---------------------------------------------------------------------------------------- insights
    @task(2)
    @guarded("insights")
    def insights(self) -> None:
        f = "insights"
        for category in ("news", "scam", "market"):
            self.call(f, "GET", f"/api/insights/items?category={category}&limit=10",
                      f"/api/insights/items ({category})")
        self.call(f, "GET", "/api/insights/status")
        self.call(f, "GET", "/api/insights/techniques?limit=6", "/api/insights/techniques")
        self.call(f, "GET", "/api/market/watchlist")
        self.call(f, "GET", "/api/market/advice/latest")
        if random.random() < 0.3:
            self.page(f, f"/insights/{random.choice(['news', 'scams', 'market'])}", "/insights/[tab]")
        symbol = STATE.symbol
        if not symbol:
            return
        self.call(f, "GET", f"/api/market/history?symbol={quote(symbol)}&days=90", "/api/market/history", allow=(400,))
        self.call(f, "GET", f"/api/market/montecarlo/latest?symbol={quote(symbol)}", "/api/market/montecarlo/latest")
        if "montecarlo-off" in STATE.flags:
            return
        r = self.call(f, "POST", "/api/market/montecarlo", json={"symbol": symbol, "days": 30, "paths": 200,
                                                                  "seed": 7}, bp=EXPECTED_BACKPRESSURE)
        job_id = _json(r).get("job_id")
        if not job_id:
            return
        data = self.wait_job(f, job_id, "Monte Carlo", benign=lambda e: "price history" in e.lower()) or {}
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        if data.get("status") == "failed" and "price history" in str(data.get("error") or "").lower():
            STATE.flags.add("montecarlo-off")  # no market data (offline instance): do not hammer the data source
            STATE.skip(f, "Monte Carlo", f"no price history for {symbol} on this instance")
        viz_id = result.get("viz_id")
        if isinstance(viz_id, int):
            STATE.track("viz", viz_id)
            self.call(f, "GET", f"/api/viz/{viz_id}", "/api/viz/[id]")
            if self.call(f, "DELETE", f"/api/viz/{viz_id}", "/api/viz/[id]") is not None:
                STATE.done("viz", viz_id)

    @tag("ai")
    @task(1)
    @guarded("insights")
    def insights_ai(self) -> None:
        if not AI_ENABLED:
            return
        text = f"{_name('scam-check')}: Hi, see you at lunch tomorrow near the station? Bring the book back please."
        r = self.call("insights", "POST", "/api/insights/scam-check", json={"text": text}, bp=EXPECTED_BACKPRESSURE)
        job_id = _json(r).get("job_id")
        if not job_id:
            return
        data = self.wait_job("insights", job_id, "scam check") or {}
        learned = (data.get("result") or {}).get("learned_pending") if isinstance(data.get("result"), dict) else None
        if isinstance(learned, int):  # a technique the AI learned from our text: ours to delete
            STATE.track("knowledge", learned)
            if self.call("insights", "DELETE", f"/api/knowledge/{learned}", "/api/knowledge/[id]") is not None:
                STATE.done("knowledge", learned)

    # ---------------------------------------------------------------------------------------- planner + estimator
    @task(1)
    @guarded("planner")
    def planner(self) -> None:
        r = self.call("planner", "GET", "/api/plans?limit=12", "/api/plans")
        self.call("planner", "GET", "/api/plans?kind=trip&limit=6", "/api/plans?kind=trip")
        self.page("planner", "/planner")
        plans = [p for p in STATE.theirs("plan", _json(r).get("items") or [], "title") if p.get("kind") != "estimate"]
        if plans:
            plan_id = random.choice(plans).get("id")
            self.call("planner", "GET", f"/api/plans/{plan_id}", "/api/plans/[id]")
            self.call("planner", "GET", f"/api/plans/{plan_id}/markdown", "/api/plans/[id]/markdown", accept="*/*")
            self.page("planner", f"/planner/{plan_id}", "/planner/[id]")

    @tag("ai")
    @task(1)
    @guarded("planner")
    def planner_ai(self) -> None:
        if not AI_ENABLED or not STATE.reserve("trip", MAX_TRIPS):
            return
        r = self.call("planner", "POST", "/api/plans/trip", bp=EXPECTED_BACKPRESSURE, json={
            "destination": "Lisbon", "days": 1, "interests": ["museums"], "pace": "relaxed",
            "notes": f"{_name('trip')} (made by the stress test, deleted again)"})
        job_id = _json(r).get("job_id")
        if not job_id:
            return
        data = self.wait_job("planner", job_id, "trip plan", timeout=600) or {}
        plan_id = (data.get("result") or {}).get("plan_id") if isinstance(data.get("result"), dict) else None
        if isinstance(plan_id, int):
            STATE.track("plan", plan_id)
            self.call("planner", "GET", f"/api/plans/{plan_id}", "/api/plans/[id]")
            if self.call("planner", "DELETE", f"/api/plans/{plan_id}", "/api/plans/[id]") is not None:
                STATE.done("plan", plan_id)

    @task(1)
    @guarded("estimator")
    def estimator(self) -> None:
        self.page("estimator", "/estimator")
        r = self.call("estimator", "GET", "/api/plans?kind=estimate&limit=6", "/api/plans?kind=estimate")
        items = STATE.theirs("plan", _json(r).get("items") or [], "title")
        if items:
            self.call("estimator", "GET", f"/api/plans/{random.choice(items)['id']}", "/api/plans/[id]")
        self.call("estimator", "GET", "/api/data/files?purpose=drawing&limit=10", "/api/data/files (drawing)")

    @tag("ai")
    @task(1)
    @guarded("estimator")
    def estimator_ai(self) -> None:
        if not AI_ENABLED or not STATE.reserve("estimate", MAX_ESTIMATES):
            return
        drawing = self.restore_binned("estimator", "drawing", "/api/files/[id]/restore (drawing)")
        if drawing is None:
            r = self.upload("estimator", "/api/data/upload", f"{_name('drawing')}.png", _png(), "image/png",
                            field="file", form={"purpose": "drawing"})
            drawing = _json(r).get("id")
        if not isinstance(drawing, int):
            return
        STATE.track("file", drawing)
        r = self.call("estimator", "POST", "/api/estimates", bp=EXPECTED_BACKPRESSURE, json={
            "file_id": drawing, "currency": "USD", "quantity": 1, "notes": f"{_name('estimate')} - a plain bracket"})
        job_id = _json(r).get("job_id")
        if job_id:
            data = self.wait_job("estimator", job_id, "estimate from a drawing", timeout=600) or {}
            estimate = (data.get("result") or {}).get("estimate_id") if isinstance(data.get("result"), dict) else None
            if isinstance(estimate, int):
                STATE.track("plan", estimate)
                self.call("estimator", "GET", f"/api/plans/{estimate}", "/api/plans/[id]")
                if self.call("estimator", "DELETE", f"/api/plans/{estimate}", "/api/plans/[id]") is not None:
                    STATE.done("plan", estimate)
        if self.call("estimator", "DELETE", f"/api/files/{drawing}", "/api/files/[id]") is not None:
            STATE.to_bin("drawing", drawing)
            STATE.done("file", drawing)

    # ---------------------------------------------------------------------------------------- products
    @task(1)
    @guarded("products")
    def products(self) -> None:
        r = self.call("products", "GET", "/api/products?limit=20", "/api/products")
        self.page("products", "/products")
        items = [p for p in (_json(r).get("items") or []) if isinstance(p, dict) and isinstance(p.get("id"), int)]
        if items:
            self.call("products", "GET", f"/api/products/{random.choice(items)['id']}", "/api/products/[id]")

    # ---------------------------------------------------------------------------------------- built-in browser
    @task(1)
    @guarded("browser")
    def browser(self) -> None:
        f = "browser"
        self.call(f, "GET", "/api/browser/status")
        self.call(f, "GET", "/api/browser/tabs")
        self.call(f, "GET", "/api/browser/bookmarks?limit=10", "/api/browser/bookmarks")
        self.call(f, "GET", "/api/browser/history?limit=10", "/api/browser/history")
        self.call(f, "GET", "/api/browser/downloads?limit=10", "/api/browser/downloads")
        if random.random() < 0.3:
            self.page(f, "/browser")
        if not STATE.routes.get("browser") or not STATE.sem["browser"].acquire(blocking=False):
            return  # Chromium is heavy: one stress tab at a time
        try:
            r = self.call(f, "POST", "/api/browser/tabs", json={"url": EXAMPLE_URL}, allow=(503,),
                          bp=EXPECTED_BACKPRESSURE, timeout=120)
            STATE.flags.add("browser-visited")
            if r is not None and r.status_code == 503:
                STATE.skip(f, "open / scan / read / close", f"browser unavailable: {_detail(r)}")
                STATE.routes["browser"] = False
                return
            tab_id = _json(r).get("id")
            if not tab_id:
                return
            STATE.track("tab", tab_id)
            self.call(f, "POST", f"/api/browser/tabs/{tab_id}/scan", "/api/browser/tabs/[id]/scan", timeout=120)
            self.call(f, "GET", f"/api/browser/tabs/{tab_id}/reader", "/api/browser/tabs/[id]/reader", timeout=120,
                      check=lambda resp: "example" in (resp.text or "").lower())
            if self.call(f, "DELETE", f"/api/browser/tabs/{tab_id}", "/api/browser/tabs/[id]", allow=(404,)):
                STATE.done("tab", tab_id)
            page = _json(self.call(f, "GET", "/api/browser/history?q=example.com&limit=50", "/api/browser/history?q="))
            for item in page.get("items") or []:
                if isinstance(item, dict) and isinstance(item.get("id"), int) and \
                        item["id"] not in STATE.history_before:
                    self.call(f, "DELETE", f"/api/browser/history/{item['id']}", "/api/browser/history/[id]",
                              allow=(404,))
        finally:
            STATE.sem["browser"].release()

    # ---------------------------------------------------------------------------------------- mail + social guard
    @task(1)
    @guarded("mail")
    def mail(self) -> None:
        f = "mail"
        self.call(f, "GET", "/api/mail/status")
        r = self.call(f, "GET", "/api/mail/messages?folder=inbox&limit=20", "/api/mail/messages (inbox)")
        self.call(f, "GET", "/api/mail/messages?folder=drafts&limit=10", "/api/mail/messages (drafts)")
        self.call(f, "GET", "/api/mail/blocks?limit=10", "/api/mail/blocks")
        if random.random() < 0.3:
            self.page(f, "/mail")
        threads = [m.get("thread_id") for m in (_json(r).get("items") or []) if isinstance(m, dict) and
                   m.get("thread_id")]
        if threads:
            self.call(f, "GET", f"/api/mail/thread?id={quote(str(random.choice(threads)))}", "/api/mail/thread")
        elif STATE.once("mail-no-threads"):
            STATE.note(f, "no e-mail threads in this mailbox: the thread view was not exercised")
        # A draft without any recipient: it can never be sent (sending needs an approval anyway; the test never asks)
        r = self.call(f, "POST", "/api/mail/drafts", allow=(400,), json={
            "to": "", "subject": _name("draft"), "body": "Stress test draft - never sent, deleted again."})
        if r is not None and r.status_code == 400:
            STATE.skip(f, "draft create / edit / delete", f"refused: {_detail(r)}")
            return
        draft_id = _json(r).get("id")
        if not isinstance(draft_id, int):
            return
        STATE.track("draft", draft_id)
        self.call(f, "PATCH", f"/api/mail/drafts/{draft_id}", "/api/mail/drafts/[id]",
                  json={"body": f"Stress test draft, edited {_uid()} - never sent."})
        if self.call(f, "DELETE", f"/api/mail/messages/{draft_id}", "/api/mail/messages/[id]") is not None:
            STATE.done("draft", draft_id)

    @task(1)
    @guarded("social")
    def social(self) -> None:
        r = self.call("social", "GET", "/api/guard/social", allow=(503,))
        if r is not None and r.status_code == 503:
            STATE.skip("social", "scan results", f"social guard unavailable: {_detail(r)}")

    # ---------------------------------------------------------------------------------------- devices
    @task(1)
    @guarded("devices")
    def devices(self) -> None:
        f = "devices"
        self.call(f, "GET", "/api/devices/overview")
        r = self.call(f, "GET", "/api/devices?limit=20", "/api/devices")
        self.call(f, "GET", "/api/devices/sessions?limit=20", "/api/devices/sessions")
        self.call(f, "GET", "/api/devices/commands?limit=10", "/api/devices/commands")
        self.call(f, "GET", "/api/devices/pairings")
        self.call(f, "GET", "/api/devices/blocked?limit=10", "/api/devices/blocked")
        if random.random() < 0.3:
            self.page(f, "/devices")
        items = [d for d in (_json(r).get("items") or []) if isinstance(d, dict) and isinstance(d.get("id"), int)]
        if items:
            self.call(f, "GET", f"/api/devices/{random.choice(items)['id']}", "/api/devices/[id]")
        if STATE.routes.get("local_agent"):
            self.call(f, "GET", STATE.routes["local_agent"], f"{STATE.routes['local_agent']} (local agent)")

    # ---------------------------------------------------------------------------------------- media, voice, characters
    @task(1)
    @guarded("media")
    def media(self) -> None:
        self.call("media", "GET", "/api/media/items?limit=24", "/api/media/items")
        self.call("media", "GET", "/api/media/features")
        self.call("media", "GET", "/api/mood/current")
        self.call("media", "GET", "/api/mood/suggestions?mood=calm", "/api/mood/suggestions")
        if random.random() < 0.3:
            self.page("media", "/media")

    @tag("media")
    @task(1)
    @guarded("media")
    def media_generate(self) -> None:
        if not MEDIA_ENABLED:
            return
        if STATE.reserve("media-image", 1):
            kind, path = "image", "/api/media/generate/image"
            body: dict[str, Any] = {"prompt": f"{_name('image')}: a small blue paper boat on calm water", "count": 1,
                                    "aspect": "square", "title": _name("image")}
        elif STATE.reserve("media-music", 1):
            kind, path = "music", "/api/media/generate/music"
            body = {"prompt": f"{_name('music')}: calm solo piano", "duration": 10, "instrumental": True,
                    "title": _name("music")}
        else:
            return
        r = self.call("media", "POST", path, json=body, allow=(503,), bp=EXPECTED_BACKPRESSURE)
        if r is not None and r.status_code == 503:
            STATE.skip("media", f"{kind} generation", f"unavailable: {_detail(r)}")
            return
        job_id = _json(r).get("job_id")
        if not job_id:
            return
        data = self.wait_job("media", job_id, f"generate {kind}", timeout=1200) or {}
        for art_kind, ident in _artifacts(data.get("result")):
            STATE.track(art_kind, ident)
        for media_id in [i for k, i in _artifacts(data.get("result")) if k == "media"]:
            if self.call("media", "DELETE", f"/api/media/items/{media_id}", "/api/media/items/[id]") is not None:
                STATE.done("media", media_id)
        for file_id in [i for k, i in _artifacts(data.get("result")) if k == "file"]:
            if self.call("media", "DELETE", f"/api/files/{file_id}", "/api/files/[id]") is not None:
                STATE.done("file", file_id)
                STATE.to_bin("media-file", file_id)  # never reused by the text-file flow

    @task(1)
    @guarded("voice")
    def voice(self) -> None:
        self.call("voice", "GET", "/api/voice/status")
        self.call("voice", "GET", "/api/voice/kokoro-voices")
        if "voice-off" in STATE.flags or not STATE.sem["voice"].acquire(blocking=False):
            return
        try:
            r = self.call("voice", "POST", "/api/voice/speak", json={"text": "This is a short stress test sentence."},
                          allow=(503,), timeout=120, accept="audio/*,application/json",
                          check=lambda resp: len(resp.content) > 100)
            if r is not None and r.status_code == 503:
                STATE.flags.add("voice-off")
                STATE.skip("voice", "speak", f"no speech engine: {_detail(r)}")
        finally:
            STATE.sem["voice"].release()

    @task(1)
    @guarded("characters")
    def characters(self) -> None:
        f = "characters"
        self.call(f, "GET", "/api/characters?limit=20", "/api/characters")
        if random.random() < 0.3:
            self.page(f, "/characters")
        r = self.call(f, "POST", "/api/characters", allow=(409, 422), data={
            "name": _name("character"), "persona": "A calm, friendly test persona made by the stress test.",
            "greeting": "Hello from the stress test.", "voice_mode": "default"})
        if r is not None and r.status_code != 200:
            STATE.skip(f, "create + delete", f"refused: {_detail(r)}")
            return
        character_id = _json(r).get("id")
        if not isinstance(character_id, int):
            return
        STATE.track("character", character_id)
        self.call(f, "GET", f"/api/characters/{character_id}", "/api/characters/[id]")
        self.call(f, "PATCH", f"/api/characters/{character_id}", "/api/characters/[id]",
                  json={"greeting": f"Hello again ({_uid()})."})
        if self.call(f, "DELETE", f"/api/characters/{character_id}", "/api/characters/[id]") is not None:
            STATE.done("character", character_id)

    @task(1)
    @guarded("live")
    def live(self) -> None:
        self.page("live", "/live")
        self.page("live", "/live/immersive")

    # ---------------------------------------------------------------------------------------- vault
    @task(1)
    @guarded("vault")
    def vault(self) -> None:
        meta = _json(self.call("vault", "GET", "/api/vault/meta"))
        self.call("vault", "GET", "/api/vault/items?limit=20", "/api/vault/items")
        if random.random() < 0.3:
            self.page("vault", "/vault")
        if not meta.get("exists"):
            return  # never create a vault: it would get a master password the owner does not know
        r = self.call("vault", "POST", "/api/vault/items", json={"blob": _cipher_blob()}, allow=(409,))
        if r is not None and r.status_code == 409:
            STATE.skip("vault", "create + delete an item", f"refused: {_detail(r)}")
            return
        item_id = _json(r).get("id")
        if not isinstance(item_id, int):
            return
        STATE.track("vault", item_id)
        if self.call("vault", "DELETE", f"/api/vault/items/{item_id}", "/api/vault/items/[id]") is not None:
            STATE.done("vault", item_id)

    # ---------------------------------------------------------------------------------------- terminal + live status
    @task(2)
    @guarded("terminal")
    def terminal(self) -> None:
        command = random.choice(TERMINAL_COMMANDS)
        self.call("terminal", "POST", "/api/terminal/exec", json={"command": command},
                  check=lambda r: isinstance(_json(r).get("lines"), list))
        if random.random() < 0.3:
            self.call("terminal", "GET", "/api/terminal/commands")
            self.call("terminal", "GET", "/api/terminal/cwd")

    @task(4)
    @guarded("terminal")
    def live_status(self) -> None:
        """What every open page polls: queue, jobs, the terminal log."""
        self.call("terminal", "GET", "/api/queue")
        self.call("terminal", "GET", "/api/jobs?limit=20", "/api/jobs")
        self.call("terminal", "GET", "/api/terminal?limit=50", "/api/terminal")

    # ---------------------------------------------------------------------------------------- code
    @task(1)
    @guarded("code")
    def code(self) -> None:
        f = "code"
        self.call(f, "GET", "/api/code/status")
        r = self.call(f, "GET", "/api/code/projects?limit=20", "/api/code/projects")
        self.call(f, "GET", "/api/code/recent-projects")
        self.call(f, "GET", "/api/code/usage")
        if random.random() < 0.3:
            self.page(f, "/code")
        # the owner's projects only: stress- projects of other simulated users may be deleted any moment
        projects = [p for p in (_json(r).get("items") or []) if isinstance(p, dict) and isinstance(p.get("id"), int)
                    and not str(p.get("name") or "").startswith(PREFIX)]
        if projects:
            self.code_project_reads(random.choice(projects)["id"])
        if STATE.routes.get("sandbox") and STATE.reserve("code-run", MAX_CODE_RUNS):
            self.code_run()

    def code_project_reads(self, project_id: int) -> None:
        self.page("code", f"/code/p/{project_id}/editor", "/code/p/[id]/editor")
        self.call("code", "GET", f"/api/code/projects/{project_id}/runs?limit=10", "/api/code/projects/[id]/runs")
        self.call("code", "GET", f"/api/code/projects/{project_id}/tree", "/api/code/projects/[id]/tree")

    def code_run(self) -> None:
        """One tiny sandbox run per test, in a stress- project of its own (deleted afterwards)."""
        f = "code"
        r = self.call(f, "POST", "/api/projects",
                      json={"name": _name("code"), "description": "stress test sandbox run"})
        project_id = _json(r).get("id")
        if not isinstance(project_id, int):
            return
        STATE.track("project", project_id)
        try:
            r = self.call(f, "POST", f"/api/code/projects/{project_id}/runs", "/api/code/projects/[id]/runs",
                          json={"command": "python -c \"print('stress ok')\""}, bp=EXPECTED_BACKPRESSURE)
            run = _json(r)
            run_id = run.get("id") or run.get("run_id")
            if not isinstance(run_id, int):
                return
            started = time.monotonic()
            status = run.get("status")
            while status in RUN_FINAL_NOT and time.monotonic() - started < 180:
                gevent.sleep(1.5)
                status = _json(self.call(f, "GET", f"/api/code/runs/{run_id}", "/api/code/runs/[id]")).get("status")
            self.flow(f, "sandbox run", (time.monotonic() - started) * 1000,
                      None if status == "ok" else f"sandbox run ended '{status}'")
            self.code_project_reads(project_id)  # its editor + run history (covered even without own projects)
        finally:
            self.delete_project(f, project_id)

    # ---------------------------------------------------------------------------------------- system
    @task(2)
    @guarded("system")
    def system(self) -> None:
        f = "system"
        self.call(f, "GET", "/api/system/overview")
        self.call(f, "GET", "/api/system/latency?hours=24&kind=probe", "/api/system/latency (probe)")
        self.call(f, "GET", "/api/system/latency?hours=24&kind=chat", "/api/system/latency (chat)")
        self.call(f, "GET", "/api/gpu")
        self.call(f, "GET", "/api/features")
        self.call(f, "GET", "/api/presence")
        if random.random() < 0.4:
            self.call(f, "GET", "/api/system/services")
            self.call(f, "GET", "/api/system/gateway")
            self.call(f, "GET", "/api/system/models")
            self.call(f, "GET", "/api/system/skills?limit=10", "/api/system/skills")
            self.call(f, "GET", "/api/system/devices")
            self.call(f, "GET", "/api/integrity")
        if random.random() < 0.3:
            self.page(f, random.choice(["/system", "/integrity"]), "/system | /integrity")

    # ---------------------------------------------------------------------------------------- notifications etc.
    @task(2)
    @guarded("notifications")
    def notifications(self) -> None:
        self.call("notifications", "GET", "/api/notifications?limit=20", "/api/notifications")
        self.call("notifications", "GET", "/api/notifications?unread=true&limit=20", "/api/notifications?unread=")
        if STATE.notices:  # only the sign-in notice of this test (an empty list would mean "mark everything read")
            self.call("notifications", "POST", "/api/notifications/read", json={"ids": list(STATE.notices)})

    @task(1)
    @guarded("approvals")
    def approvals(self) -> None:
        self.call("approvals", "GET", "/api/approvals?status=pending&limit=20", "/api/approvals (pending)")
        self.call("approvals", "GET", "/api/approvals?status=all&limit=20", "/api/approvals (all)")

    @task(1)
    @guarded("results")
    def results(self) -> None:
        r = self.call("results", "GET", "/api/results?limit=20", "/api/results")
        runs = [x for x in (_json(r).get("items") or []) if isinstance(x, dict) and isinstance(x.get("id"), int)]
        if runs:
            run_id = runs[0]["id"]
            self.call("results", "GET", f"/api/results/{run_id}", "/api/results/[id]")
            if "coverage-api-missing" not in STATE.flags:
                r = self.call("results", "GET", f"/api/results/{run_id}/coverage?limit=20",
                              "/api/results/[id]/coverage",
                              allow=(404,))
                if r is not None and r.status_code == 404:
                    STATE.flags.add("coverage-api-missing")
                    STATE.skip("results", "coverage table API", "not in this build (restart the app to load it)")
        if random.random() < 0.3:
            self.page("results", "/results")

    @task(1)
    @guarded("settings")
    def settings(self) -> None:
        self.call("settings", "GET", "/api/settings")
        self.call("settings", "GET", "/api/settings/prefs")
        self.call("settings", "GET", "/api/settings/wellbeing")
        self.call("settings", "GET", "/api/settings/api-keys?limit=10", "/api/settings/api-keys")
        if random.random() < 0.3:
            self.page("settings", "/settings")

    # ---------------------------------------------------------------------------------------- notes, to-dos ...
    @task(2)
    @guarded("productivity")
    def productivity(self) -> None:
        f = "productivity"
        for path in ("/api/notes?limit=20", "/api/todos?limit=20", "/api/reminders?limit=20", "/api/contacts?limit=20"):
            self.call(f, "GET", path, path.split("?")[0])
        self.call(f, "GET", "/api/upcoming")
        if random.random() < 0.3:
            self.page(f, random.choice(["/notes", "/todos", "/reminders", "/contacts"]), "/notes | /todos | ...")
        self.call(f, "POST", "/api/reminders/parse", json={"when": "tomorrow at 9am"})
        for kind, path, body in (
                ("note", "/api/notes", {"title": _name("note"), "body": "Written by the stress test."}),
                ("todo", "/api/todos", {"title": _name("todo")}),
                ("contact", "/api/contacts", {"name": _name("contact"), "notes": "stress test contact"})):
            r = self.call(f, "POST", path, json=body, allow=(409, 422))
            if r is not None and r.status_code != 200:
                STATE.skip(f, f"add + delete a {kind}", f"refused: {_detail(r)}")
                continue
            ident = _json(r).get("id")
            if isinstance(ident, int):
                STATE.track(kind, ident)
                if self.call(f, "DELETE", f"{path}/{ident}", f"{path}/[id]") is not None:
                    STATE.done(kind, ident)

    # ---------------------------------------------------------------------------------------- OpenAI-compatible API
    def _bearer(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {STATE.api_key}"}

    @task(1)
    @guarded("openai")
    def openai_models(self) -> None:
        if not STATE.api_key:
            return
        with self.client.get("/v1/models", headers=self._bearer(), name="[openai] GET /v1/models",
                             catch_response=True, timeout=60) as r:
            if r.status_code == 200:
                r.success()
                models = [m.get("id") for m in (_json(r).get("data") or []) if isinstance(m, dict)]
            else:
                r.failure(f"HTTP {r.status_code}: {_detail(r)}")
                models = []
        if models:
            with self.client.get(f"/v1/models/{models[0]}", headers=self._bearer(), name="[openai] GET /v1/models/[id]",
                                 catch_response=True, timeout=60) as r:
                r.success() if r.status_code == 200 else r.failure(f"HTTP {r.status_code}")

    @tag("ai")
    @task(1)
    @guarded("openai")
    def openai_completion(self) -> None:
        if not (AI_ENABLED and STATE.api_key):
            return
        body = {"model": "elvin-auto", "max_tokens": 24,
                "messages": [{"role": "user", "content": f"Say hi in three words ({_uid()})."}]}
        with self.client.post("/v1/chat/completions", json=body, headers=self._bearer(), catch_response=True,
                              name="[openai] POST /v1/chat/completions", timeout=240) as r:
            if r.status_code == 200 or r.status_code == 429:
                r.success()
                if r.status_code == 429:
                    STATE.backpressure["openai"] += 1
            else:
                r.failure(f"HTTP {r.status_code}: {_detail(r)}")
        started = time.monotonic()
        first = None
        error = None
        with self.client.post("/v1/chat/completions", json={**body, "stream": True}, headers=self._bearer(),
                              catch_response=True, stream=True, timeout=240,
                              name="[openai] POST /v1/chat/completions (stream)") as r:
            if r.status_code == 429:
                r.success()
                STATE.backpressure["openai"] += 1
                return
            if r.status_code != 200:
                r.failure(f"HTTP {r.status_code}: {_detail(r)}")
                return
            r.success()
            done = False
            for line in r.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    done = True
                    break
                if first is None and '"content"' in payload:
                    first = time.monotonic()
                if '"error"' in payload:
                    error = payload[:200]
            if not done and error is None:
                error = "stream ended without [DONE]"
        if first is not None:
            self.flow("openai", "stream: first token", (first - started) * 1000)
        self.flow("openai", "stream: complete", (time.monotonic() - started) * 1000, error)

    # ---------------------------------------------------------------------------------------- docs / help
    @task(1)
    @guarded("help")
    def help_search(self) -> None:
        if STATE.routes.get("help_page"):
            self.page("help", "/help")
            r = self.call("help", "GET", "/api/help/docs?limit=20", "/api/help/docs", allow=(404,))
            docs = [d for d in (_json(r).get("items") or []) if isinstance(d, dict) and d.get("slug")] \
                if r is not None and r.status_code == 200 else []
            if docs:
                slug = quote(str(random.choice(docs)["slug"]))
                self.call("help", "GET", f"/api/help/docs/{slug}", "/api/help/docs/[slug]")
                self.page("help", f"/help/{slug}", "/help/[slug]")
        if STATE.routes.get("help_search"):
            word = random.choice(["vault", "files", "stress", "memory", "devices", "approval"])
            self.call("help", "GET", f"/api/help/search?q={word}", "/api/help/search")


class AnonymousVisitor(Client):
    """Somebody without a session: sees the public pages, 401s for the API and the login page - nothing else.
    Always at least one (about one in 15 users) so the public pages are covered in every run."""

    weight = 1
    fixed_count = max(1, USERS // 15) if USERS >= 2 else 0
    wait_time = between(3, 8)

    @task
    @guarded("public")
    def public_pages(self) -> None:
        self.client.cookies.clear()
        with self.client.get("/api/queue", headers={"Accept": "application/json"},
                             name="[public] GET /api/* (anonymous)",
                             catch_response=True, timeout=30) as r:
            r.success() if r.status_code == 401 else r.failure(f"expected 401, got {r.status_code}")
        self.page("public", "/auth/login")
        self.call("public", "GET", "/healthz")
        if STATE.routes.get("legal_public"):
            self.page("public", "/legal")
        if STATE.routes.get("stress_public"):
            self.page("public", "/stress")
        if STATE.routes.get("help_public"):
            self.page("public", "/help")
