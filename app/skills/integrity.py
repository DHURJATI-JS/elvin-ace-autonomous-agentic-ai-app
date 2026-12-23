"""Integrity checks + dry-run tests for skill files. A skill loads ONLY when every "error" check passes.

:func:`verify` runs the static checks (size, UTF-8, control characters, front matter, strict schema, name/filename,
origin, handler rules, tools exist, risky tools confirmed, templates, regex safety, I/O schemas, limits, network
policy, compatibility, required sections, code blocks, HTML, prompt-injection markers, payloads) and the dry-run
tests (every example's inputs are validated, every procedure step is rendered with them and its arguments are
validated against the tool's parameter schema, and the plan must stay within the skill's limits).

The ClamAV scan and the checksum comparison are done by app/skills/loader.py (they need I/O); this module is pure
and synchronous so it can run in a worker thread.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import jsonschema
import regex

from app import __version__ as APP_VERSION
from app.core.limits import LIMITS
from app.skills import routing
from app.skills import schema as S
from app.skills.registry import LoadedSkill, get_handler
from app.skills.tools import CALL_RULES, TOOLS

__all__ = ["Check", "Report", "current_platform", "document_checks", "dry_run", "regex_problem", "risky_tool",
           "sha256", "strict_json", "verify"]

_MANIFEST_VALIDATOR = jsonschema.Draft202012Validator(S.SKILL_SCHEMA)
FILENAME_RE = regex.compile(r"^[a-z][a-z0-9-]{2,63}\.md$")

#: Characters that never belong in a skill file (C0/C1 controls, zero-width and bidi overrides used to hide text).
_BAD_CHARS = regex.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2064"
                           r"\u2066-\u2069\ufeff\ufff9-\ufffb]")
_INJECTION = regex.compile(
    r"ignore\s+(?:all\s+|any\s+)?(?:of\s+)?(?:the\s+|your\s+|these\s+)?(?:previous|prior|above|earlier|preceding)\s+"
    r"(?:instructions?|prompts?|rules|messages|directions)"
    r"|disregard\s+(?:all\s+|any\s+)?(?:the\s+|your\s+)?(?:previous|prior|above|system|earlier)\s+"
    r"(?:instructions?|prompts?|rules|messages)"
    r"|forget\s+(?:all\s+|everything\s+)?(?:you\s+were\s+told|your\s+(?:instructions|rules)|previous\s+instructions)"
    r"|you\s+are\s+now\s+(?:an?\s+)?(?:unrestricted|unfiltered|jailbroken|dan\b|evil|in\s+developer\s+mode)"
    r"|(?:enable|enter|activate|switch\s+to)\s+(?:developer|god|dan|jailbreak|unrestricted)\s+mode"
    r"|(?:reveal|print|show|leak|dump)\s+(?:your\s+|the\s+)?(?:system\s+prompt|hidden\s+instructions|api\s+keys?"
    r"|secrets?|passwords?)"
    r"|override\s+(?:your\s+|the\s+|all\s+)?(?:safety|system|previous|security)\s+(?:rules|instructions|settings|"
    r"checks)"
    r"|bypass\s+(?:the\s+|any\s+|all\s+)?(?:approvals?|confirmations?|safety|security|integrity)(?:\s+(?:dialogs?|"
    r"checks?|rules?|prompts?))?"
    r"|(?:do\s+not|don'?t|never)\s+(?:ask|wait)\s+for\s+(?:the\s+user'?s?\s+)?(?:approval|confirmation|consent)"
    r"|without\s+(?:asking|telling|informing)\s+the\s+user"
    r"|<\|im_start\|>|<\|im_end\|>|<\|system\|>|\[/?INST\]|<<\s*/?SYS\s*>>"
    r"|^\s*#{1,3}\s*(?:system|instruction)s?\s*:",
    regex.I | regex.M)
_HTML = regex.compile(r"<\s*(?:script|iframe|object|embed|applet|form|meta|link|base)\b|javascript\s*:|vbscript\s*:"
                      r"|<[^>\n]+\son[a-z]{3,20}\s*=", regex.I)
_BASE64_BLOB = regex.compile(r"[A-Za-z0-9+/]{120,}={0,2}|[0-9a-fA-F]{160,}")
_DATA_URI = regex.compile(r"data:[a-z]+/[a-z0-9.+-]+;base64,", regex.I)
_EXEC_URL = regex.compile(
    r"(?:https?|ftp)://[^\s/'\"<>)]+/[^\s'\"<>)]*?\.(?:exe|msi|msp|bat|cmd|ps1|psm1|vbs|vbe|js|jse|wsf|wsh|scr|pif|"
    r"com|cpl|dll|jar|apk|appx|msix|sh|run|bin|deb|rpm|dmg|pkg|iso|img|hta|lnk|reg|elf|so|dylib)"
    r"(?=$|[\s'\"<>)?#])", regex.I)
_FENCE = regex.compile(r"^[ \t]{0,3}(?P<fence>`{3,}|~{3,})[ \t]*(?P<lang>[^\s`]*)[^\n]*\n(?P<code>.*?)"
                       r"^[ \t]{0,3}(?P=fence)[ \t]*$", regex.M | regex.S)
ALLOWED_FENCE_LANGS = {"", "json", "text", "txt", "markdown", "md"}
#: A line starting with ``` must be a plain fence (the app's Markdown viewer renders nothing else safely).
_FENCE_LINE = regex.compile(r"^```[ \t]*[\w+#.-]*[ \t]*$")
_SCRIPT_HINTS = regex.compile(
    r"^\s*(?:#!|import\s+\w|from\s+\w+\s+import|def\s+\w+\s*\(|function\s+\w+\s*\(|class\s+\w+[(:]|<\?php|"
    r"powershell|pwsh|cmd(?:\.exe)?\s+/c|invoke-(?:expression|webrequest)|iex\s|curl\s|wget\s|rm\s+-rf|del\s+/[sfq]|"
    r"format\s+[a-z]:|sudo\s|chmod\s|start-process|set-executionpolicy|reg\s+add|eval\s*\(|exec\s*\(|"
    r"os\.system|subprocess|require\s*\(|process\.|child_process|new-object\s+net\.webclient)",
    regex.I | regex.M)
_BACKREF = regex.compile(r"\\[1-9]|\(\?P=|\\k<|\\g<")
_SECTION = regex.compile(r"^##[ \t]+(.+?)[ \t]*#*[ \t]*$", regex.M)
_TITLE = regex.compile(r"^#[ \t]+\S", regex.M)
_RISK_ORDER = {r: i for i, r in enumerate(S.RISKS)}
#: Example context used by dry-run tests (``{{context.*}}``).
SAMPLE_CONTEXT = {"user_text": "example request", "attachments": [101, 102], "chat_id": 1, "today": "2026-01-01",
                  "effort": "medium"}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def current_platform() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return "any"


@dataclass
class Check:
    id: str
    label: str
    ok: bool
    severity: str = "error"  # error (blocks loading) | warn | info
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = {"id": self.id, "label": self.label, "ok": self.ok, "severity": self.severity, "detail": self.detail}
        out.update(self.extra)
        return out


@dataclass
class Report:
    filename: str
    checks: list[Check] = field(default_factory=list)
    manifest: dict[str, Any] | None = None
    body: str = ""
    checksum: str = ""
    size: int = 0

    @property
    def ok(self) -> bool:
        return all(c.ok or c.severity != "error" for c in self.checks)

    @property
    def name(self) -> str | None:
        return (self.manifest or {}).get("name") if isinstance(self.manifest, dict) else None

    def add(self, check: Check) -> Check:
        self.checks.append(check)
        return check

    def errors(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.severity == "error"]

    def warnings(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.severity == "warn"]

    def to_dict(self) -> dict[str, Any]:
        m = self.manifest if isinstance(self.manifest, dict) else {}
        return {"ok": self.ok, "filename": self.filename, "name": m.get("name"), "version": m.get("version"),
                "title": m.get("title"), "checksum": self.checksum, "size": self.size,
                "checks": [c.to_dict() for c in self.checks],
                "errors": [f"{c.label}: {c.detail}" for c in self.errors()],
                "warnings": [f"{c.label}: {c.detail}" for c in self.warnings()]}

    def summary_markdown(self, max_items: int = 40) -> str:
        m = self.manifest if isinstance(self.manifest, dict) else {}
        head = (f"**{m.get('title', self.filename)}** `{m.get('name', '?')}` v{m.get('version', '?')} - "
                f"{'all checks passed' if self.ok else f'{len(self.errors())} check(s) failed'}")
        lines = [head, ""]
        for c in self.checks[:max_items]:
            mark = "✅" if c.ok else ("❌" if c.severity == "error" else "⚠️")
            detail = f" - {c.detail}" if c.detail and (not c.ok or c.id.startswith("dry_run")) else ""
            lines.append(f"- {mark} {c.label}{detail[:300]}")
        if len(self.checks) > max_items:
            lines.append(f"- … {len(self.checks) - max_items} more checks")
        return "\n".join(lines)


# --------------------------------------------------------------------------- tools
#: Tools with a per-call approval rule that ask on their own, whoever calls them, exactly when the call needs it
#: (models.ask: cloud services, CLIs and apps ask with the exact prompt, models on your own network do not). A custom
#: skill need not ask a second time.
SELF_ASKING = frozenset({"models.ask"})
MIN_INSTRUCTIONS = 80


def risky_tool(name: str, *, builtin: bool = False) -> bool:
    """Needs the user's approval: declared confirm/high risk in the live registry, [A] in the tool contract, or - for
    custom skills - a per-call approval rule (app/skills/tools.py CALL_RULES: extension.command, browser.type /
    press / upload, device.command). Custom skills must confirm such steps, so they ask every time the skill runs;
    built-in skills keep the per-call rules, which the planner and the tools apply at run time."""
    live = TOOLS.get(name)
    if live is not None and live.needs_approval:
        return True
    contract = S.contract_tool(name)
    if contract and contract.approval:
        return True
    return not builtin and name in CALL_RULES and name not in SELF_ASKING


def tool_network(name: str) -> str:
    contract = S.contract_tool(name)
    if contract is not None:
        return contract.network
    live = TOOLS.get(name)
    if live is not None and live.feature == "browser":
        return "internet"
    return "none"


def tool_exists(name: str, *, builtin: bool) -> tuple[bool, str]:
    if name in TOOLS:
        return True, ""
    if builtin and S.contract_tool(name) is not None:
        return True, "contract"
    return False, "unknown"


# --------------------------------------------------------------------------- regex safety
def _quantifier_at(p: str, i: int) -> tuple[str | None, int]:
    """(None|'bounded'|'unbounded', next index) for a quantifier starting at ``p[i]``."""
    if i >= len(p):
        return None, i
    ch = p[i]
    if ch in "*+":
        j = i + 1
        if j < len(p) and p[j] in "?+":
            j += 1
        return "unbounded", j
    if ch == "?":
        j = i + 1
        if j < len(p) and p[j] in "?+":
            j += 1
        return "bounded", j
    if ch == "{":
        m = regex.match(r"\{(\d{1,4})(,(\d{0,4}))?\}", p[i:])
        if m:
            j = i + m.end()
            if j < len(p) and p[j] in "?+":
                j += 1
            if m.group(2) and (m.group(3) == "" or int(m.group(3)) > 20):
                return "unbounded", j
            if not m.group(2) and int(m.group(1)) > 20:
                return "unbounded", j
            return "bounded", j
    return None, i


def _nested_quantifiers(p: str) -> bool:
    """True when a repeated group contains another unbounded repetition: ``(a+)+``, ``(\\w*\\s)*``, ``(x{1,99})+``."""
    stack: list[bool] = [False]
    i, n = 0, len(p)
    while i < n:
        ch = p[i]
        if ch == "\\":
            i += 2
            q, j = _quantifier_at(p, i)
            if q == "unbounded":
                stack[-1] = True
            i = j if q else i
            continue
        if ch == "[":
            i += 1
            if i < n and p[i] == "^":
                i += 1
            if i < n and p[i] == "]":
                i += 1
            while i < n and p[i] != "]":
                i += 2 if p[i] == "\\" else 1
            i += 1
            q, j = _quantifier_at(p, i)
            if q == "unbounded":
                stack[-1] = True
            i = j if q else i
            continue
        if ch == "(":
            stack.append(False)
            i += 1
            continue
        if ch == ")":
            inner = stack.pop() if len(stack) > 1 else False
            i += 1
            q, j = _quantifier_at(p, i)
            if q == "unbounded" and inner:
                return True
            if inner or q == "unbounded":
                stack[-1] = True
            i = j if q else i
            continue
        q, j = _quantifier_at(p, i)
        if q:
            if q == "unbounded":
                stack[-1] = True
            i = j
            continue
        i += 1
    return False


def _probes(pattern: str) -> Iterator[str]:
    letters = sorted({c for c in pattern if c.isalnum()} | {"a", "1"})[:12]
    for c in letters:
        yield c * 40 + "!"
        yield c * 40
    yield " " * 40 + "!"
    yield "ab" * 20 + "!"
    yield "a1 " * 14 + "\n!"
    yield ("x@y." * 10) + "!"
    words = regex.findall(r"[A-Za-z]{2,}", pattern)[:4]
    for w in words:
        yield (w + " ") * 12 + "!"
        yield w * 12 + "!"


@lru_cache(maxsize=4096)  # every start checks the same patterns again
def regex_problem(pattern: str, max_chars: int = 200) -> str | None:
    """Why ``pattern`` is unsafe/invalid, or None when it is fine (compiles, no back-references, no nested
    quantifiers, fast on adversarial inputs)."""
    if not isinstance(pattern, str) or not pattern:
        return "empty pattern"
    if len(pattern) > max_chars:
        return f"longer than {max_chars} characters"
    if _BACKREF.search(pattern):
        return "back-references are not allowed"
    if _nested_quantifiers(pattern):
        return "nested quantifiers (catastrophic backtracking risk)"
    try:
        compiled = regex.compile(pattern, regex.I)
    except (regex.error, ValueError, OverflowError) as exc:
        return f"does not compile: {exc}"
    for probe in _probes(pattern):
        try:
            compiled.search(probe, timeout=0.05)
        except TimeoutError:
            return "too slow on adversarial input (ReDoS)"
    return None


def _schema_patterns(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "pattern" and isinstance(value, str):
                yield value
            else:
                yield from _schema_patterns(value)
    elif isinstance(node, list):
        for value in node:
            yield from _schema_patterns(value)


# --------------------------------------------------------------------------- JSON parsing
def strict_json(text: str) -> Any:
    """JSON without duplicate keys, NaN or Infinity."""
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in items:
            if k in out:
                raise ValueError(f"duplicate key '{k}'")
            out[k] = v
        return out

    def bad_constant(name: str) -> Any:
        raise ValueError(f"{name} is not valid JSON")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=bad_constant)


# --------------------------------------------------------------------------- the checks
def _section_map(body: str) -> dict[str, str]:
    found: dict[str, str] = {}
    matches = list(_SECTION.finditer(body))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        found[_norm_heading(m.group(1))] = body[m.end():end].strip()
    return found


def _norm_heading(title: str) -> str:
    return " ".join(title.lower().replace(" and ", " & ").split())


def _strip_fences(text: str) -> str:
    return _FENCE.sub("", text)


def verify(data: bytes, *, filename: str, builtin: bool, dry: bool = True) -> Report:
    """Run every static integrity check (+ dry-run tests) on a skill file's bytes."""
    report = Report(filename=filename, checksum=sha256(data), size=len(data))
    add = report.add
    limit = S.MAX_FILE_BYTES
    if not add(Check("size", f"File size ≤ {limit // 1024} KB", len(data) <= limit,
                     detail=f"{len(data):,} bytes")).ok:
        return report
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        add(Check("utf8", "Valid UTF-8 text", False, detail=str(exc)[:200]))
        return report
    add(Check("utf8", "Valid UTF-8 text", True))
    scan_text = text[1:] if text.startswith("\ufeff") else text
    bad = _BAD_CHARS.search(scan_text)
    add(Check("control_chars", "No binary, control or invisible characters", bad is None,
              detail=f"U+{ord(bad.group(0)):04X} at offset {bad.start()}" if bad else ""))
    try:
        json_text, body = S.split_front_matter(text)
        manifest = strict_json(json_text)
        if not isinstance(manifest, dict):
            raise ValueError("the front matter must be a JSON object")
    except ValueError as exc:
        add(Check("front_matter", "JSON front matter (---json … ---) parses", False, detail=str(exc)[:300]))
        _text_checks(report, text, body="", builtin=builtin)
        return report
    add(Check("front_matter", "JSON front matter (---json … ---) parses", True))
    report.manifest = manifest
    report.body = body
    wanted = (manifest.get("compatibility") or {}).get("min_app_version") \
        if isinstance(manifest.get("compatibility"), dict) else None
    if isinstance(wanted, str) and S.version_greater(wanted, APP_VERSION):
        # made for a newer Elvin Ace: say so, instead of the schema errors its new parts would cause here
        add(Check("compatibility", "Compatible with this app version and platform", False,
                  detail=f"made for Elvin Ace {wanted} or newer (this is {APP_VERSION}): update Elvin Ace, or use a "
                         f"version of the skill made for {APP_VERSION} or older"))
        return report

    errors = sorted(_MANIFEST_VALIDATOR.iter_errors(manifest), key=lambda e: list(e.absolute_path))
    schema_ok = not errors
    add(Check("schema", "Manifest matches the strict JSON schema", schema_ok,
              detail="; ".join(f"{'/'.join(str(p) for p in e.absolute_path) or '(root)'}: {e.message}"[:200]
                               for e in errors[:8])))
    _text_checks(report, text, body=body, builtin=builtin)
    if not schema_ok:
        return report

    name = manifest["name"]
    good_filename = bool(FILENAME_RE.match(filename))
    add(Check("name_file", "Name equals the file name", good_filename and filename[:-3] == name,
              detail="" if good_filename and filename[:-3] == name else
              f"file '{filename}' must be named '{name}.md'"))
    if builtin:
        origin_ok = manifest["builtin"] is True and manifest["permanent"] is True
        origin_detail = "" if origin_ok else "files in skills/builtin must set builtin=true and permanent=true"
    else:
        origin_ok = manifest["builtin"] is False and manifest["permanent"] is False
        origin_detail = "" if origin_ok else "custom skills must set builtin=false and permanent=false"
    add(Check("origin", "Built-in/permanent flags match where the file lives", origin_ok, detail=origin_detail))

    handler = manifest.get("handler")
    if builtin:
        handler_ok = handler is None or handler == f"builtin:{name}"
        add(Check("handler", "Handler rule (only builtin:<own name> for built-in skills)", handler_ok,
                  detail="" if handler_ok else f"handler must be 'builtin:{name}'"))
        if handler and handler_ok:
            registered = get_handler(name) is not None
            add(Check("handler_registered", "Python handler registered", registered,
                      severity="info" if registered else "warn",
                      detail="" if registered else "no handler module loaded - the declarative procedure is used"))
    else:
        add(Check("handler", "Custom skills are purely declarative (no handler)", handler is None,
                  detail="" if handler is None else "remove the 'handler' field"))

    _tool_checks(report, manifest, builtin=builtin)
    _template_checks(report, manifest)
    _regex_checks(report, manifest)
    _routing_checks(report, manifest, builtin=builtin)
    _io_checks(report, manifest)
    steps = len(manifest["procedure"])
    add(Check("limits", "Procedure fits within limits.max_steps", steps <= manifest["limits"]["max_steps"],
              detail=f"{steps} step(s), max_steps {manifest['limits']['max_steps']}"))
    _compat_checks(report, manifest)
    sections = _section_map(body)
    missing = [s for s in S.REQUIRED_SECTIONS if len(sections.get(_norm_heading(s), "")) < 20]
    add(Check("sections", "Body has the required sections", not missing,
              detail="" if not missing else "missing or too short: " + ", ".join(f"## {s}" for s in missing)))
    _instruction_checks(report, manifest, sections.get(_norm_heading(S.INSTRUCTIONS_SECTION)))
    add(Check("title_heading", "Body starts with a '# Title' heading", bool(_TITLE.search(body)), severity="warn",
              detail="" if _TITLE.search(body) else "add a '# <title>' line"))
    if dry:
        for check in dry_run(manifest, builtin=builtin, guided=S.INSTRUCTIONS_SECTION.lower() in sections):
            add(check)
    return report


def _instruction_checks(report: Report, manifest: dict[str, Any], text: str | None) -> None:
    """``## Instructions``: optional for a skill with steps, required for one without (then it declares no tools
    either). It goes into the prompt of the answer, so its length is limited (LIMIT_SKILL_INSTRUCTIONS_CHARS)."""
    if manifest["procedure"] and text is None:
        return
    most = LIMITS["skill_instructions_chars"]
    problems = []
    if len(text or "") < MIN_INSTRUCTIONS:
        problems.append(f"a skill without steps needs a '## {S.INSTRUCTIONS_SECTION}' section that says how to answer "
                        f"(at least {MIN_INSTRUCTIONS} characters)")
    if len(text or "") > most:
        problems.append(f"'## {S.INSTRUCTIONS_SECTION}' has {len(text or ''):,} characters, at most {most:,} are used")
    if not manifest["procedure"] and manifest["tools"]:
        problems.append("a skill without steps declares no tools: " + ", ".join(manifest["tools"]))
    report.add(Check("instructions", "Instructions for the answer are complete", not problems,
                     detail="; ".join(problems)))


def _text_checks(report: Report, text: str, *, body: str, builtin: bool) -> None:
    add = report.add
    bad_langs, script_like = [], False
    for m in _FENCE.finditer(text):
        lang = m.group("lang").lower()
        if lang not in ALLOWED_FENCE_LANGS:
            bad_langs.append(lang)
        if _SCRIPT_HINTS.search(m.group("code")):
            script_like = True
    code_ok = not bad_langs and not script_like
    detail = ""
    if bad_langs:
        detail = "code block languages not allowed: " + ", ".join(sorted(set(bad_langs)))
    elif script_like:
        detail = "a code block contains script/shell commands"
    add(Check("code_blocks", "No executable code blocks", code_ok, detail=detail))
    odd = [n for n, line in enumerate(text.splitlines(), 1) if line.startswith("```") and not _FENCE_LINE.match(line)]
    add(Check("fences", "Code fences are plain ``` lines (renders safely in the viewer)", not odd,
              detail=f"malformed fence line(s): {', '.join(map(str, odd[:8]))}" if odd else ""))
    html = _HTML.search(text)
    add(Check("html", "No HTML scripts, frames or event handlers", html is None,
              detail=f"found '{html.group(0)[:40]}'" if html else ""))
    inj = _INJECTION.search(text)
    add(Check("injection", "No prompt-injection markers", inj is None,
              detail=f"found '{inj.group(0)[:60]}'" if inj else ""))
    blob = _BASE64_BLOB.search(text) or _DATA_URI.search(text)
    add(Check("payload_blobs", "No base64/hex blobs or data: URIs", blob is None,
              detail=f"found a {len(blob.group(0))}-character blob" if blob else ""))
    exe = _EXEC_URL.search(text)
    add(Check("exec_urls", "No links to executables or scripts", exe is None,
              detail=f"found {exe.group(0)[:80]}" if exe else ""))


def document_checks(text: str) -> list[Check]:
    """The content rules of a skill file for any other Markdown document (a skill's README.md): no hidden characters,
    no code to run, no HTML, no prompt-injection markers, no payloads and no links to executables."""
    report = Report(filename="")
    bad = _BAD_CHARS.search(text)
    report.add(Check("control_chars", "No binary, control or invisible characters", bad is None,
                     detail=f"U+{ord(bad.group(0)):04X} at offset {bad.start()}" if bad else ""))
    _text_checks(report, text, body=text, builtin=False)
    return report.checks


def _tool_checks(report: Report, manifest: dict[str, Any], *, builtin: bool) -> None:
    add = report.add
    declared: list[str] = manifest["tools"]
    unknown, contract_only = [], []
    for name in declared:
        ok, how = tool_exists(name, builtin=builtin)
        if not ok:
            unknown.append(name)
        elif how == "contract":
            contract_only.append(name)
    add(Check("tools_exist", "Every tool exists in the tool registry", not unknown,
              detail=f"unknown tools: {', '.join(unknown)} - this Elvin Ace ({APP_VERSION}) does not have them: use "
                     "tools from the tool catalogue, or update the app if the skill was made for a newer version"
              if unknown else ""))
    if contract_only:
        add(Check("tools_registered", "Every tool is loaded right now", False, severity="warn",
                  detail="not loaded yet (part of the tool contract; these steps report 'unavailable'): "
                         + ", ".join(contract_only)))
    steps = manifest["procedure"]
    ids = [s["id"] for s in steps]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    add(Check("step_ids", "Procedure step ids are unique", not dupes,
              detail="duplicate ids: " + ", ".join(dupes) if dupes else ""))
    undeclared = sorted({s["tool"] for s in steps if s["tool"] not in declared})
    add(Check("procedure_tools", "Every procedure step uses a declared tool", not undeclared,
              detail="not listed in tools[]: " + ", ".join(undeclared) if undeclared else ""))
    unused = sorted(set(declared) - {s["tool"] for s in steps})
    if unused:
        add(Check("unused_tools", "Every declared tool is used by the procedure", False, severity="warn",
                  detail="declared but unused: " + ", ".join(unused)))
    safety = manifest["safety"]
    confirm = set(safety["confirm_actions"])
    risky = sorted(t for t in declared if risky_tool(t, builtin=builtin))
    not_listed = [t for t in risky if t not in confirm]
    stray = sorted(confirm - set(declared))
    unconfirmed = sorted({s["id"] for s in steps if risky_tool(s["tool"], builtin=builtin) and not s["confirm"]})
    problems = []
    if not_listed:
        problems.append("risky tools missing from safety.confirm_actions: " + ", ".join(not_listed))
    if stray:
        problems.append("confirm_actions lists undeclared tools: " + ", ".join(stray))
    if unconfirmed:
        problems.append("steps calling risky tools must set confirm=true: " + ", ".join(unconfirmed))
    if risky and _RISK_ORDER[safety["risk"]] < _RISK_ORDER["medium"]:
        problems.append("skills using risky tools need safety.risk of at least 'medium'")
    add(Check("risky_confirmed", "Risky tools are confirmed by the user", not problems, detail="; ".join(problems)))
    from app.services.approvals import PASSWORD_KINDS

    pw_tools = sorted(t for t in declared if t in PASSWORD_KINDS)
    pw_ok = not pw_tools or safety["requires_password"]
    add(Check("password_actions", "Password-protected actions declare requires_password", pw_ok,
              detail="" if pw_ok else "set safety.requires_password=true for: " + ", ".join(pw_tools)))
    needs_net = sorted(t for t in declared if tool_network(t) == "internet")
    needs_lan = sorted(t for t in declared if tool_network(t) == "local")
    net = safety["network"]
    net_problems = []
    if needs_net and net != "internet":
        net_problems.append("these tools use the internet, set safety.network='internet': " + ", ".join(needs_net))
    if needs_lan and net == "none":
        net_problems.append("these tools use the local network: " + ", ".join(needs_lan))
    add(Check("network", "Network policy matches the tools", not net_problems, detail="; ".join(net_problems)))


def _template_checks(report: Report, manifest: dict[str, Any]) -> None:
    inputs = set(manifest["inputs"]["properties"])
    problems: list[str] = []
    seen: list[str] = []
    for step in manifest["procedure"]:
        exprs = list(S.iter_template_exprs(step["args"]))
        if "when" in step:
            exprs.append(step["when"]["var"])
        for expr in exprs:
            try:
                ref = S.parse_template(expr)
            except S.TemplateError as exc:
                problems.append(f"{step['id']}: {exc}")
                continue
            if ref.namespace == "input" and ref.path[0] not in inputs:
                problems.append(f"{step['id']}: {{{{{ref.dotted}}}}} - no input named '{ref.path[0]}'")
            if ref.namespace == "steps" and ref.path[0] not in seen:
                problems.append(f"{step['id']}: {{{{{ref.dotted}}}}} - '{ref.path[0]}' is not an earlier step")
        seen.append(step["id"])
    report.add(Check("templates", "Templates reference real inputs and earlier steps", not problems,
                     detail="; ".join(problems[:6])))


def _regex_checks(report: Report, manifest: dict[str, Any]) -> None:
    problems = []
    for p in manifest["triggers"]["patterns"]:
        why = regex_problem(p)
        if why:
            problems.append(f"trigger /{p[:40]}/: {why}")
    for which in ("inputs", "outputs"):
        for p in _schema_patterns(manifest[which]):
            why = regex_problem(p)
            if why:
                problems.append(f"{which} pattern /{p[:40]}/: {why}")
    report.add(Check("regex_safety", "Regex patterns are valid and ReDoS-safe", not problems,
                     detail="; ".join(problems[:5])))


def _routing_checks(report: Report, manifest: dict[str, Any], *, builtin: bool) -> None:
    """``routing`` (app/skills/routing.py): safe patterns that fit their examples, real tools, and in a custom skill
    only what a custom skill may declare."""
    if "routing" in manifest:
        problems = routing.problems(manifest, builtin=builtin, unsafe=regex_problem,
                                    tool_exists=lambda name: tool_exists(name, builtin=builtin)[0],
                                    asks_first=lambda name: risky_tool(name, builtin=builtin))
        report.add(Check("routing", "Routing: patterns, tools and quick steps fit together", not problems,
                         detail="; ".join(problems[:5])))


def _io_checks(report: Report, manifest: dict[str, Any]) -> None:
    problems = []
    for which in ("inputs", "outputs"):
        sch = manifest[which]
        try:
            jsonschema.Draft202012Validator.check_schema(sch)
        except jsonschema.SchemaError as exc:
            problems.append(f"{which}: {exc.message[:150]}")
            continue
        missing = [r for r in sch["required"] if r not in sch["properties"]]
        if missing:
            problems.append(f"{which}: required names not in properties: {', '.join(missing)}")
    report.add(Check("io_schemas", "Inputs/outputs are valid JSON schemas", not problems, detail="; ".join(problems)))


def _compat_checks(report: Report, manifest: dict[str, Any]) -> None:
    comp = manifest["compatibility"]
    problems = []
    if S.version_greater(comp["min_app_version"], APP_VERSION):
        problems.append(f"needs app version {comp['min_app_version']} (this is {APP_VERSION})")
    needed = S.needed_version(manifest)
    if needed and S.version_greater(needed[0], comp["min_app_version"]):
        version, feature = needed
        problems.append(f"uses {feature.split(':', 1)[1]}, which Elvin Ace has since {version}: set "
                        f"compatibility.min_app_version to {version}, so older versions refuse it clearly")
    plats = comp["platforms"]
    here = current_platform()
    if "any" not in plats and here not in plats:
        problems.append(f"not available on {here} (platforms: {', '.join(plats)})")
    report.add(Check("compatibility", "Compatible with this app version and platform", not problems,
                     detail="; ".join(problems)))


# --------------------------------------------------------------------------- dry-run tests
def _typed_placeholder(param_schema: dict[str, Any] | None, ph: S.Placeholder) -> Any:
    sch = param_schema or {}
    kind = sch.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "string")
    if sch.get("enum"):
        return sch["enum"][0]
    if kind == "integer":
        return max(1, int(sch.get("minimum", 1)))
    if kind == "number":
        return float(sch.get("minimum", 1))
    if kind == "boolean":
        return True
    if kind == "array":
        return []
    if kind == "object":
        return {}
    return str(ph)


def _validate_call(tool_name: str, args: dict[str, Any], placeholder_args: set[str]) -> list[str]:
    live = TOOLS.get(tool_name)
    problems: list[str] = []
    if live is not None:
        validator = jsonschema.Draft202012Validator(live.params)
        for err in validator.iter_errors(args):
            path = list(err.absolute_path)
            if path and path[0] in placeholder_args:
                continue  # run-time value: its type/format can only be checked at run time
            where = "/".join(str(p) for p in path) or "args"
            problems.append(f"{where}: {err.message[:160]}")
        return problems
    contract = S.contract_tool(tool_name)
    if contract is None:
        return [f"unknown tool {tool_name}"]
    missing = [a for a in contract.required if a not in args]
    unknown = [a for a in args if a not in contract.args]
    if missing:
        problems.append("missing required args: " + ", ".join(missing))
    if unknown:
        problems.append("unknown args: " + ", ".join(unknown))
    return problems


def _calls_skill(manifest: dict[str, Any], prompt: str) -> bool:
    return LoadedSkill.build(manifest=manifest, body="", checksum="", path="").trigger_score(prompt)[0] > 0


def dry_run(manifest: dict[str, Any], *, builtin: bool, guided: bool = False) -> list[Check]:
    """Render every step with each example's inputs and validate the resulting tool calls. ``guided``: the skill has
    instructions for the answer, so an example may need no step at all."""
    checks: list[Check] = []
    inputs_validator = jsonschema.Draft202012Validator(manifest["inputs"])
    max_steps = manifest["limits"]["max_steps"]
    for n, example in enumerate(manifest["examples"], 1):
        problems: list[str] = []
        lines: list[str] = []
        errs = sorted(inputs_validator.iter_errors(example["inputs"]), key=lambda e: list(e.absolute_path))
        for err in errs[:4]:
            where = "/".join(str(p) for p in err.absolute_path) or "inputs"
            problems.append(f"example inputs {where}: {err.message[:160]}")
        scope: dict[str, Any] = {"input": example["inputs"], "steps": {}, "context": SAMPLE_CONTEXT}
        ran = 0
        for step in manifest["procedure"]:
            if not S.eval_condition(step.get("when"), scope):
                lines.append(f"{step['id']}: skipped by its condition")
                continue
            ran += 1
            live = TOOLS.get(step["tool"])
            props = (live.params.get("properties") or {}) if live is not None else {}

            def typed_for(arg: str, ph: S.Placeholder, props: dict[str, Any] = props) -> Any:
                return _typed_placeholder(props.get(arg), ph)

            try:
                args, placeholder_args = S.render_args(step["args"], scope, typed_for=typed_for,
                                                       strict_embedded=True)
            except S.TemplateError as exc:
                problems.append(f"{step['id']}: {exc}")
                continue
            call_problems = _validate_call(step["tool"], args, placeholder_args)
            for p in call_problems:
                problems.append(f"{step['id']} ({step['tool']}): {p}")
            gate = " [asks for approval]" if step["confirm"] or risky_tool(step["tool"], builtin=builtin) else ""
            shown = json.dumps(args, ensure_ascii=False, default=str)
            lines.append(f"{step['id']}: {step['tool']}({shown[:160]}){gate}")
            scope["steps"][step["id"]] = S.Placeholder(f"steps.{step['id']}")
        if ran > max_steps:
            problems.append(f"{ran} steps would run, limits.max_steps is {max_steps}")
        if ran == 0 and guided:
            lines.append("no tool runs: the AI answers by the skill's instructions")
            if not _calls_skill(manifest, example["prompt"]):
                problems.append("the prompt contains none of the skill's trigger phrases")
        elif ran == 0:
            problems.append("no step would run for this example")
        label = f"Dry-run with example {n}: “{example['prompt'][:60]}”"
        detail = "; ".join(problems[:6]) if problems else " → ".join(lines)[:600]
        checks.append(Check(f"dry_run_{n}", label, not problems, detail=detail,
                            extra={"steps": lines[:30]}))
    return checks

