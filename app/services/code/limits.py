"""Every numerical limit of the coding agent and its tools (enforced on the server, mirrored in the UI)."""

from __future__ import annotations

from app.core.config import env

#: fix rounds (write -> approve -> apply -> test) per task, by effort
MAX_STEPS: dict[str, int] = {"low": 2, "medium": 4, "high": 6, "max": 8}
MAX_CHANGES_PER_STEP = 30
MAX_AI_FILE_BYTES = 512 * 1024
MAX_EDITOR_FILE_BYTES = 2 * 1024 * 1024
MAX_ACTIVE_TASKS = 3
MAX_ACTIVE_TASKS_PER_PROJECT = 1
TASK_PROMPT_CHARS = 8000
APPROVAL_TTL_S = 1800
#: One step of a task: writing a change can take an hour when the code model runs on the processor (about 9 tokens per
#: second). It was 30 minutes, and ended a fix in the middle (training, 2026-12-20).
STEP_TIMEOUT_S: int = max(600, env("CODE_STEP_TIMEOUT_S", 10800, int))

VERSIONS_PER_PROJECT = 300
SNAPSHOT_MAX_FILES = 5000
SNAPSHOT_MAX_FILE_BYTES = 25 * 1024 * 1024
SNAPSHOT_MAX_TOTAL_BYTES = 300 * 1024 * 1024
MEMORIES_PER_PROJECT = 100

RUN_TIMEOUT_S = 180
DEPS_TIMEOUT_S = 420
RUNS_PER_MINUTE = 20
RUNS_KEPT_PER_PROJECT = 50
RUN_OUTPUT_MAX = 200_000
SANDBOX_PIDS = 256

ZIP_MAX_FILES = 2000
ZIP_MAX_TOTAL_BYTES = 500 * 1024 * 1024
ZIP_MAX_RATIO = 200
ZIP_MAX_ENTRY_BYTES = 100 * 1024 * 1024
IMAGE_PREVIEW_MAX_BYTES = 25 * 1024 * 1024

#: folder uploads (folder picker / drag & drop): files and size per upload, per file, per request batch
UPLOAD_MAX_FILES = 2000
UPLOAD_MAX_TOTAL_BYTES = 200 * 1024 * 1024
UPLOAD_MAX_FILE_BYTES = 25 * 1024 * 1024
UPLOAD_MAX_LISTED = 20_000  # paths the browser may announce before skipping .git / node_modules / junk
UPLOAD_BATCH_FILES = 100
UPLOAD_BATCH_BYTES = 16 * 1024 * 1024  # stays below MAX_REQUEST_SIZE_MB with the multipart overhead
UPLOAD_SESSIONS_MAX = 4  # unfinished folder uploads at the same time
UPLOAD_SESSION_TTL_S = 2 * 3600

RUN_TAIL_CHARS = 600  # output shown per run in the run history

RECENT_PROJECTS = 10  # projects in the navigation menu

BUGHUNT_MAX_FILES = 1500
BUGHUNT_MAX_BYTES = 6 * 1024 * 1024
BUGHUNT_LLM_MAX_FILES = 250
BUGHUNT_LLM_MAX_BYTES = int(1.5 * 1024 * 1024)
BUGHUNT_MAX_FINDINGS = 500
BUGHUNT_RUNS_KEPT = 50
BUGHUNT_CHUNK_CHARS = 5000
BUGHUNT_PARALLEL = 3

VULN_MAX_DEPS = 2000
VULN_SCANS_KEPT = 50

LOADTEST_MAX_USERS = 500
LOADTEST_MAX_SPAWN_RATE = 100
LOADTEST_MAX_DURATION_S = 30 * 60
LOADTEST_MAX_ENDPOINTS = 30
LOADTEST_MAX_WEIGHT = 100
LOADTEST_PRESETS_PER_PROJECT = 20
LOADTEST_RUNS_KEPT = 100

CLONE_MAX_BYTES = 500 * 1024 * 1024
CLONE_MAX_FILES = 20_000
CLONE_TIMEOUT_S = 600
GITHUB_REPOS_LISTED = 1000

AUTOCOMPLETE_PER_MINUTE = 60


# Settings read at call time (so a changed .env / test monkeypatch takes effect without a restart).
def absence_stop_s() -> int:
    """Auto-stop a running task when no browser of the user has been connected this long (0 = never, the default: a long
    coding job goes on after the tab is closed. It was 90 s, and stopped a job of hours; training, 2026-12-20)."""
    return max(0, env("CODE_ABSENCE_STOP_S", 0, int))


def change_wait_s() -> int:
    """How long proposed changes wait for the user's decision before the task ends and its files go back."""
    return max(60, env("CODE_CHANGE_WAIT_S", 86400, int))


def sandbox_cpus() -> str:
    return env("CODE_SANDBOX_CPUS", "1.5", str)


def sandbox_memory() -> str:
    return env("CODE_SANDBOX_MEMORY", "1g", str)


def sandbox_py_image() -> str:
    return env("CODE_SANDBOX_PY_IMAGE", "python:3.13-slim", str)


def sandbox_node_image() -> str:
    return env("CODE_SANDBOX_NODE_IMAGE", "node:22-slim", str)


def loadtest_allow_public() -> bool:
    return env("LOADTEST_ALLOW_PUBLIC", False, bool)
