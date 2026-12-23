#!/usr/bin/env python3
r"""Pre-publish safety check: run it before every first commit / push of Elvin Ace.

    .venv\Scripts\python.exe scripts\check_publish_safe.py           # report, exit code 1 when anything is found
    .venv\Scripts\python.exe scripts\check_publish_safe.py --list    # also list every file that would be committed
    .venv\Scripts\python.exe scripts\check_publish_safe.py --json    # machine-readable report (still masked)

It walks the project the way git does - every ``.gitignore`` is honoured with git's own matching rules (implemented
here, so it works before ``git init``) - and checks every file that WOULD be committed for:

* **secrets**: private keys, API keys and tokens in known formats, passwords in URLs and in assignments, and any
  value equal to a secret value of ``.env``. The ``.env`` values are hashed (SHA-256) in memory and compared by
  hash only: they are never printed, logged or written anywhere, and such a finding can never be allow-listed;
* **personal data**: this PC's user name, home folder (``C:\Users\<name>``) and host name, e-mail addresses,
  phone numbers, LAN IP addresses (192.168.x.x, 10.x.x.x, 172.16-31.x.x) and this PC's other IP addresses, plus
  any term given with ``--personal`` (e.g. your real name);
* **files that must stay out**: over 50 MB (GitHub refuses files over 100 MB), executables and other binaries,
  databases, logs, model weights, archives, anything under ``data/``, ``.env`` files and keys, ``PROMPT.md``;
* **training/**: UTF-8, LF line endings, valid JSON, no absolute paths, no profanity (word digests in
  ``scripts/profanity_digests.txt``), no IP addresses or host names at all, and no names of this install's contacts
  and devices (``data/private-names.json``, digests written by scripts/export_training_data.py; skipped without it).
  The same checks (:func:`training_problems`) make the export drop an item before it is written.

Every finding shows ``file:line``, its kind and a MASKED excerpt. Legitimate fixtures (example.com addresses, 555
phone numbers, sample IPs in tests ...) pass through the explicit, documented allow-list
``scripts/publish_allowlist.json``: each rule names the finding kinds, the files it covers and why.

Exit codes: 0 = clean, 1 = findings, 2 = usage error. Standard library only.
"""

from __future__ import annotations

import argparse
import fnmatch
import getpass
import hashlib
import ipaddress
import itertools
import json
import math
import os
import platform
import re
import socket
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROFANITY_FILE = Path(__file__).resolve().with_name("profanity_digests.txt")
DEFAULT_ALLOWLIST = ROOT / "scripts" / "publish_allowlist.json"

MB = 1024 * 1024
WARN_BYTES = 50 * MB    # GitHub warns above 50 MB ...
LIMIT_BYTES = 100 * MB  # ... and refuses files above 100 MB
SNIFF_BYTES = 8192
MAX_TEXT_BYTES = 50 * MB  # bigger files are findings by their size alone (file:large / file:too-large)

EXECUTABLE_EXT = {".exe", ".dll", ".so", ".dylib", ".msi", ".msix", ".pyd", ".pdb", ".o", ".obj", ".a", ".lib",
                  ".class", ".jar", ".war", ".apk", ".aab", ".ipa", ".dmg", ".pkg", ".iso", ".img", ".deb", ".rpm",
                  ".appimage", ".scr", ".sys", ".cpl", ".bin", ".elf", ".out"}
DATABASE_EXT = {".db", ".db3", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".db-journal", ".sqlite-wal",
                ".sqlite-shm", ".sqlite-journal", ".mdb", ".accdb", ".rdb", ".aof", ".dump", ".bak", ".frm", ".ibd",
                ".ldb", ".kdbx"}
MODEL_EXT = {".gguf", ".ggml", ".safetensors", ".onnx", ".pt", ".pth", ".ckpt", ".h5", ".hdf5", ".tflite", ".pb",
             ".mlmodel", ".pkl", ".pickle", ".joblib", ".npy", ".npz", ".msgpack", ".caffemodel", ".params"}
ARCHIVE_EXT = {".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".xz", ".bz2", ".zst", ".lz4", ".cab", ".whl", ".egg"}
LOG_EXT = {".log"}
#: Binary files that may be committed (pictures, the demo videos and fonts). Their bytes are still searched for this
#: PC's identity, and every demo video has a contact sheet to look at first (scripts/record_demo.py).
MEDIA_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".avif", ".webm", ".woff", ".woff2", ".ttf",
             ".otf", ".eot"}
SECRET_FILE = re.compile(r"(?i)(?:^|/)(?:\.env(?:\.(?!example$|sample$|template$|dist$)[\w.-]+)?|id_rsa|id_dsa|"
                         r"id_ecdsa|id_ed25519|\.pypirc|\.netrc|_netrc|\.git-credentials|\.npmrc|credentials\.json|"
                         r"service[-_]?account[\w.-]*\.json|[\w.-]+\.(?:pem|key|p12|pfx|jks|keystore|ppk|asc|gpg))$")
PRIVATE_FILES = {"prompt.md": "the private prompt log - keep it out of the repository (.gitignore: PROMPT.md)"}
#: Dependabot is switched off for this project (docs/PUBLISHING.md): a config file would switch it on again
DEPENDABOT_FILE = re.compile(r"(?i)^\.github/dependabot\.ya?ml$")
RUNTIME_DIRS = {"data": "runtime data (database files, uploads, logs, workspace) - keep data/ in .gitignore"}

#: Folders that hold test fixtures (allow-list rules may target them; the LAN-IP check skips nothing by itself).
TEST_GLOBS = ("tests/**",)


# =============================================================================================== .gitignore
def _translate(pattern: str) -> str:
    """A git wildmatch pattern (``*``, ``?``, ``[...]``, ``**``) as a regular expression (no anchors)."""
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            j = i
            while j < n and pattern[j] == "*":
                j += 1
            if j - i >= 2 and (i == 0 or pattern[i - 1] == "/") and (j == n or pattern[j] == "/"):
                if j == n:
                    out.append(".*")          # trailing "/**": everything inside
                    i = j
                else:
                    out.append("(?:.*/)?")    # "**/": zero or more directories
                    i = j + 1
                continue
            out.append("[^/]*")
            i = j
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:  # no closing bracket: a literal "["
                out.append(re.escape(c))
                i += 1
                continue
            body = pattern[i + 1:j]
            negate = body[:1] in ("!", "^")
            if negate:
                body = body[1:]
            body = body.replace("\\", "\\\\").replace("[:", "\\[:")
            out.append(f"(?!/)[{'^' if negate else ''}{body}]")
            i = j + 1
        elif c == "\\" and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


@dataclass
class IgnoreRule:
    base: str            # folder of the .gitignore ("" = project root), posix
    regex: re.Pattern[str]
    negate: bool
    dir_only: bool
    anchored: bool       # contains a "/" (other than at the end): matched against the path below ``base``
    source: str          # "<file>:<line>: <pattern>" for --explain


def parse_gitignore(text: str, base: str, *, source: str = ".gitignore",
                    ignore_case: bool = False) -> list[IgnoreRule]:
    rules: list[IgnoreRule] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip("\r")
        if not line or line.startswith("#"):
            continue
        # Trailing spaces are dropped unless escaped with a backslash.
        while line.endswith(" ") and not line.endswith("\\ "):
            line = line[:-1]
        if not line:
            continue
        negate = line.startswith("!")
        if negate or line.startswith(("\\!", "\\#")):  # "!x" negates; "\!x" / "\#x" are literal names
            line = line[1:]
        dir_only = line.endswith("/")
        line = line.rstrip("/")
        if not line:
            continue
        anchored = "/" in line
        line = line.lstrip("/")
        flags = re.IGNORECASE if ignore_case else 0
        rules.append(IgnoreRule(base, re.compile(_translate(line), flags), negate, dir_only, anchored,
                                f"{source}:{lineno}: {raw.strip()}"))
    return rules


class GitIgnore:
    """Every rule of every ``.gitignore`` read so far; ``ignored(path)`` answers like ``git check-ignore``."""

    def __init__(self, root: Path, *, ignore_case: bool | None = None) -> None:
        self.root = root
        # git on Windows and macOS sets core.ignorecase=true: patterns then match case-insensitively.
        self.ignore_case = sys.platform in ("win32", "darwin") if ignore_case is None else ignore_case
        self.rules: dict[str, list[IgnoreRule]] = {}
        self.load(root / ".gitignore", "")

    def load(self, path: Path, base: str) -> None:
        if base in self.rules or not path.is_file():
            return
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        rel = f"{base}/.gitignore" if base else ".gitignore"
        self.rules[base] = parse_gitignore(text, base, source=rel, ignore_case=self.ignore_case)

    def _rules_for(self, rel: str) -> Iterator[IgnoreRule]:
        """Rules from the root .gitignore first, deeper ones later (a later match wins, as in git)."""
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        bases = sorted((b for b in self.rules if b == "" or parent == b or parent.startswith(b + "/")),
                       key=lambda b: (b.count("/") + (1 if b else 0), b))
        for base in bases:
            yield from self.rules[base]

    def match(self, rel: str, is_dir: bool) -> IgnoreRule | None:
        """The rule that decides ``rel`` (the last matching one), ignoring the parent folders."""
        decided: IgnoreRule | None = None
        for rule in self._rules_for(rel):
            if rule.dir_only and not is_dir:
                continue
            sub = rel[len(rule.base) + 1:] if rule.base else rel
            target = sub if rule.anchored else sub.rsplit("/", 1)[-1]
            if rule.regex.fullmatch(target):
                decided = rule
        return decided

    def ignored(self, rel: str, is_dir: bool = False) -> bool:
        """True when git would not add ``rel`` (posix, relative to the root): the path or a parent folder is
        excluded. Like git, a file inside an excluded folder cannot be re-included."""
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            rule = self.match("/".join(parts[:depth]), True)
            if rule is not None and not rule.negate:
                return True
        rule = self.match(rel, is_dir)
        return rule is not None and not rule.negate


def publishable_files(root: Path, *, ignore_case: bool | None = None) -> list[str]:
    """Every file below ``root`` that ``git add -A`` would add (posix paths, sorted)."""
    ignore = GitIgnore(root, ignore_case=ignore_case)
    found: list[str] = []
    stack = [""]
    while stack:
        rel_dir = stack.pop()
        folder = root / rel_dir if rel_dir else root
        if rel_dir:
            ignore.load(folder / ".gitignore", rel_dir)
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if entry.name == ".git":
                continue
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            is_dir = entry.is_dir(follow_symlinks=False)
            if ignore.ignored(rel, is_dir):
                continue
            if is_dir:
                stack.append(rel)
            else:
                found.append(rel)
    return sorted(found)


def glob_match(path: str, pattern: str) -> bool:
    """``**``-aware glob on a posix path (``tests/**``, ``**/*.md``, ``docs/models/RUNTIMES.md``)."""
    return re.fullmatch(_translate(pattern.strip("/")), path, re.IGNORECASE) is not None


# =============================================================================================== findings
@dataclass
class Finding:
    path: str
    line: int          # 0 = the whole file
    kind: str          # "<category>:<what>", e.g. secret:github-token, personal:email, file:executable
    detail: str        # what it is, without the value
    excerpt: str = ""  # masked
    value_sha256: str = field(default="", repr=False)  # for allow-list rules; never the value itself
    value_key: str = field(default="", repr=False)     # normalised value for allow-list matching (non-secrets)
    allowed_by: str = ""

    @property
    def category(self) -> str:
        return self.kind.split(":", 1)[0]

    def public(self) -> dict[str, Any]:
        """The finding as JSON: masked; neither the value nor its digest (a digest of a short password could be
        brute-forced from a public CI log)."""
        data = asdict(self)
        data.pop("value_key")
        data.pop("value_sha256")
        return data


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mask_middle(value: str, keep: int = 1) -> str:
    if len(value) <= keep * 2 + 1:
        return "*" * max(3, len(value))
    return value[:keep] + "*" * min(8, max(3, len(value) - 2 * keep)) + value[-keep:]


def mask_email(value: str) -> str:
    local, _, domain = value.partition("@")
    return f"{mask_middle(local)}@{domain}"


def mask_phone(value: str) -> str:
    digits = sum(ch.isdigit() for ch in value)
    seen = 0
    out = []
    for ch in value:
        if ch.isdigit():
            seen += 1
            out.append(ch if seen > digits - 2 else "*")
        else:
            out.append(ch)
    return "".join(out)


def mask_ip(value: str) -> str:
    parts = value.split(".")
    return ".".join(parts[:2] + ["*"] * (len(parts) - 2))


_TYPE_PREFIX = re.compile(r"^[A-Za-z]{1,10}(?:[_-][a-z]{2,4})?[_-]")


def mask_secret(value: str, prefix: str = "") -> str:
    """``ghp_… (40 chars)``: only the token TYPE (its fixed prefix) and the length are shown, never a secret char."""
    if not prefix:
        return f"**** ({len(value)} chars)"
    typed = _TYPE_PREFIX.match(value)
    shown = typed.group(0) if typed and typed.group(0).startswith(prefix[:2]) else prefix
    return f"{shown}… ({len(value)} chars)"


def entropy(value: str) -> float:
    if not value:
        return 0.0
    counts = Counter(value)
    return -sum(c / len(value) * math.log2(c / len(value)) for c in counts.values())


def _ascending_run(value: str) -> int:
    best = run = 1
    for a, b in itertools.pairwise(value):
        run = run + 1 if ord(b) - ord(a) == 1 else 1
        best = max(best, run)
    return best


_FAKE_WORDS = re.compile(r"(?i)example|sample|dummy|fake|placeholder|your[_-]?|changeme|change[_-]me|redacted|"
                         r"xxxx|test[_-]?(?:key|token|secret|pass)|not[_-]?a[_-]?real|0123456789|abcdef")


def looks_fake(value: str) -> bool:
    """Obvious placeholders and test values: repeated or ascending characters, "example"/"dummy" words."""
    body = re.sub(r"^[A-Za-z]{2,10}[_-]", "", value)  # without the token type prefix (ghp_, sk-, AKIA...)
    return (len(set(body)) <= 3 or entropy(body) < 2.5 or _ascending_run(body) >= 8
            or bool(_FAKE_WORDS.search(value)))


# =============================================================================================== detectors
@dataclass(frozen=True)
class TokenRule:
    id: str
    title: str
    pattern: re.Pattern[str]
    prefix: str = ""   # the token-type prefix that may be shown in the masked excerpt
    group: int = 0


TOKEN_RULES: tuple[TokenRule, ...] = (
    TokenRule("private-key", "private key block",
              re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----"),
              "-----BEGIN"),
    TokenRule("aws-access-key", "AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "AKIA"),
    TokenRule("github-token", "GitHub token",
              re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{22,255})\b"), "gh"),
    TokenRule("gitlab-token", "GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"), "glpat-"),
    TokenRule("anthropic-key", "Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"), "sk-ant-"),
    TokenRule("openai-key", "OpenAI-style API key",
              re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{32,}"), "sk-"),
    TokenRule("google-api-key", "Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "AIza"),
    TokenRule("google-oauth-secret", "Google OAuth client secret", re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{28}\b"),
              "GOCSPX-"),
    TokenRule("huggingface-token", "Hugging Face token", re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"), "hf_"),
    TokenRule("slack-token", "Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), "xox"),
    TokenRule("slack-webhook", "Slack webhook URL",
              re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]{20,}"), "https://hooks.slack.com/"),
    TokenRule("discord-webhook", "Discord webhook URL",
              re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]{20,}"),
              "https://discord.com/api/webhooks/"),
    TokenRule("telegram-bot-token", "Telegram bot token", re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b")),
    TokenRule("stripe-key", "Stripe secret key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9a-zA-Z]{20,}\b"), "sk_"),
    TokenRule("sendgrid-key", "SendGrid API key", re.compile(r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b"), "SG."),
    TokenRule("npm-token", "npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), "npm_"),
    TokenRule("azure-storage-key", "Azure storage account key",
              re.compile(r"AccountKey=([A-Za-z0-9+/]{86}==)"), "AccountKey=", 1),
    TokenRule("jwt", "JSON Web Token",
              re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "eyJ"),
)
DB_URL_PASSWORD = re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqps?|mssql|"
                             r"ftp|sftp|smtp|imap|https?)(?:\+\w+)?://[^:\s/@'\"<>]*:([^@\s/'\"<>]{4,})@")
HARDCODED = re.compile(r"(?i)\b(?:password|passwd|pwd|secret|secret[_-]?key|api[_-]?key|apikey|access[_-]?token|"
                       r"auth[_-]?token|client[_-]?secret|private[_-]?key|bearer)\b[\"']?\s*[:=]\s*[bru]?[\"']"
                       r"([^\"'\s]{8,})[\"']")
_PLACEHOLDER = re.compile(r"(?i)^(?:x{3,}|\*{3,}|•{3,}|change[_-]?me|example\S*|sample|dummy|tests?|testing|"
                          r"placeholder|your[_-].*|<.*>|\$\{.*\}|\{\{.*\}\}|\{.*\}|%\(.*\)s|%[A-Z_]+%|\$[A-Z_]+|"
                          r"none|null|undefined|password|secret|redacted|todo|fixme|\.{3,}|…|0+|1234.*|abcd.*|"
                          r"\[.*\])$")
_CODE_VALUE = re.compile(r"(?i)(os\.environ|getenv|process\.env|settings\.|config\[|env\(|import\.meta\.env|"
                         r"get_secret_value|\bsecrets\.|token_urlsafe|token_hex)")

EMAIL = re.compile(r"(?<![\w.+%-])[A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                   r"\.)+[A-Za-z]{2,24}(?![\w-])")
_FILE_TLDS = {"png", "jpg", "jpeg", "gif", "svg", "webp", "ico", "js", "mjs", "css", "py", "md", "json", "html",
              "htm", "txt", "ts", "tsx", "jsx", "map", "woff", "woff2", "ttf", "min", "toml", "yml", "yaml", "lock"}
_URL_CREDENTIALS_BEFORE = re.compile(r"(?i)[a-z][a-z0-9+.-]*://(?:[^\s/@:]*:)?$")
PHONE_PATTERNS = (
    # international: +CC AA NNNN NNNN, +C (AAA) NNN-NNNN ...
    re.compile(r"(?<![\w+/=.#-])\+\d{1,3}(?:[ .-]?\(?\d{1,4}\)?){2,5}(?![\w/-])"),
    # North American: (AAA) NNN-NNNN, AAA-NNN-NNNN, AAA.NNN.NNNN
    re.compile(r"(?<![\w.+/#-])(?:\(\d{3}\)\s?|\d{3}[.-])\d{3}[.-]\d{4}(?![\w.-]*\d)"),
    # national numbers with a trunk 0: 0AA NNN NNNN, 0AAAA NNNNNN ...
    re.compile(r"(?<![\w.+/#-])0\d{2,4}[ -]\d{3,4}[ -]?\d{3,4}(?![\w.-]*\d)"),
    # Indian mobile numbers: NNNNN NNNNN starting with 6-9
    re.compile(r"(?<![\w.+/#-])[6-9]\d{4}[ -]\d{5}(?![\w.-]*\d)"),
)
IPV4 = re.compile(r"(?<![\w.])((?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3})"
                  r"(/\d{1,2})?(?![\w.]*\w)")
LAN_NETS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
HOME_PATH = re.compile(r"(?i)(?<![\w])(?:[a-z]:|/[a-z]|/mnt/[a-z])(?:\\\\|\\|/)+(?:users|documents and settings)"
                       r"(?:\\\\|\\|/)+([^\\/\s\"'`<>|:*?,;()\[\]{}]+)")
POSIX_HOME = re.compile(r"(?<![\w.])/(?:home|Users)/([A-Za-z0-9._-]+)")
_PLACEHOLDER_NAMES = {"me", "you", "user", "users", "username", "user-name", "user_name", "yourname", "your-name",
                      "your_name", "name", "x", "xx", "xxx", "example", "someone", "somebody", "default",
                      "default user", "defaultuser0", "public", "all users", "runner", "runneradmin", "admin",
                      "administrator", "owner", "dev", "developer", "foo", "bar", "alice", "bob", "jane", "john",
                      "test", "tester", "demo", "...", "…"}
GENERIC_IDENTITIES = {"admin", "administrator", "user", "users", "runner", "runneradmin", "root", "guest", "owner",
                      "default", "public", "test", "tester", "me", "dev", "developer", "ubuntu", "vagrant", "pi",
                      "docker", "app", "home", "system", "local", "windows", "localhost", "codespace", "vscode"}


#: "my password is hunter2", "the API key: abc123": a secret told in words (training text only)
_SPOKEN_SECRET = re.compile(r"(?i)\b(?:password|passcode|passphrase|pin|api[\s_-]?key|secret|token)\s+(?:is|was|=|:)\s+"
                            r"[\"'\u201c]?((?=[^\s\"'\u201d]*\d)[^\s\"'\u201d.,;]{4,})")
_RESERVED_DOMAIN = re.compile(r"(?i)(?:^|\.)(?:example(?:\.com|\.org|\.net)?|test|invalid|localhost|local|internal)$")


def _fictional_number(digits: str) -> bool:
    """555 numbers, Ofcom's drama range, and sequential or zero-filled placeholders."""
    return digits[-7:-4] == "555" or digits.startswith("447700900") or "1234567" in digits or "000000" in digits


def _is_placeholder_name(name: str) -> bool:
    low = name.strip().lower()
    return (low in _PLACEHOLDER_NAMES or low[:1] in "<%${[(" or low.endswith(">") or "..." in low
            or "…" in low or low.startswith("your"))


# =============================================================================================== training text
_LOOKALIKE = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i",
                            "+": "t"})
_TEXT_WORD = re.compile(r"[^\W_]+(?:[@$!+][^\W_]+)*")
_SPELLED_OUT = re.compile(r"(?<![^\W_])(?:[^\W\d_][ ._-]){2,}[^\W\d_](?![^\W_])")
_PHRASE_MAX = 4


class Profanity:
    """Finds the words of ``scripts/profanity_digests.txt`` - digests, so neither this file nor the repository holds
    the words. Look-alike spellings ("sh1t"), stretched ("fuuu...") and spelled-out ("f u c k") ones count too."""

    def __init__(self, path: Path = PROFANITY_FILE) -> None:
        self.words: set[str] = set()
        self.phrases: dict[int, set[str]] = {}
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            count, _, digest = line.rpartition(" ")
            if count:
                self.phrases.setdefault(int(count), set()).add(digest)
            else:
                self.words.add(digest)
        if not self.words:
            raise ValueError(f"{path.name} holds no words")

    @staticmethod
    def digest(word: str) -> str:
        return hashlib.sha256(f"elvin-ace:{word}".encode()).hexdigest()[:16]

    @staticmethod
    def _spellings(token: str) -> set[str]:
        letters = sum(ch.isalpha() for ch in token)
        if letters < 2:
            return set()  # "455", "a55": a number or an id, not a word
        plain = re.sub(r"[^a-z]", "", token.casefold().translate(_LOOKALIKE))
        found = {plain, re.sub(r"(.)\1{2,}", r"\1", plain), re.sub(r"(.)\1{2,}", r"\1\1", plain)}
        return {w for w in found if len(w) >= 3}

    def find(self, text: str) -> list[tuple[int, int]]:
        """(start, end) of every hit."""
        hits = []
        tokens = [(m.start(), m.end(), self._spellings(m.group(0))) for m in _TEXT_WORD.finditer(text)]
        for start, end, spellings in tokens:
            if any(self.digest(w) in self.words or (re.search(r"[^s]s$", w) and self.digest(w[:-1]) in self.words)
                   for w in spellings):
                hits.append((start, end))
        for m in _SPELLED_OUT.finditer(text):
            if self.digest(re.sub(r"[ ._-]", "", m.group(0)).casefold()) in self.words:
                hits.append((m.start(), m.end()))
        for size in range(2, min(_PHRASE_MAX, max(self.phrases, default=1)) + 1):
            wanted = self.phrases.get(size) or set()
            for i in range(len(tokens) - size + 1) if wanted else ():
                group = tokens[i:i + size]
                words = [min(g[2], key=len, default="") for g in group]
                if all(words) and self.digest(" ".join(words)) in wanted:
                    hits.append((group[0][0], group[-1][1]))
        return sorted(set(hits))


#: Words a device name may consist of without naming anybody ("Office PC"), and first names that are everyday words.
_PLAIN_DEVICE_WORDS = {"office", "gaming", "work", "home", "main", "old", "new", "big", "small", "pc", "laptop",
                       "desktop", "computer", "server", "workstation", "notebook", "mac", "macbook", "imac", "phone",
                       "tablet", "windows", "linux", "this", "that", "my", "the", "our", "test", "kitchen", "living",
                       "room", "bedroom", "kids", "media", "tv", "mini", "pro", "air", "studio", "device", "machine",
                       "a", "an", "of", "and", "in", "elvin", "ace"}
_EVERYDAY_NAMES = {"will", "mark", "may", "grace", "rose", "hope", "faith", "joy", "art", "bill", "sue", "pat", "rob",
                   "drew", "dean", "chase", "max", "ray", "june", "april", "august", "amber", "ruby", "dawn", "ivy",
                   "lily", "daisy", "miles", "grant", "frank", "jack", "nick", "rich", "guy", "earl", "summer",
                   "autumn", "skip", "buddy", "jordan", "paris", "london", "hunter", "carter", "mason", "mom", "mum",
                   "dad", "mama", "papa", "mother", "father", "sister", "brother", "boss", "bank", "police", "support",
                   "admin", "team", "help", "info", "service", "family", "friend", "group", "doctor", "email", "elvin",
                   "claude", "gemma", "user", "you", "me"}
_NAME_WORD = re.compile(r"[^\W\d_]+(?:['\u2019-][^\W\d_]+)*|\d+")


class NameDigests:
    """This install's contact and device names as salted SHA-256 digests: they are recognised, never stored or
    shown. Whole names match in any case; a single first or last name only when it is written with a capital."""

    MAX_WORDS = 5

    def __init__(self, salt: str, whole: Iterable[str] = (), single: Iterable[str] = ()) -> None:
        self.salt, self.whole, self.single = salt, set(whole), set(single)

    def digest(self, words: Iterable[str]) -> str:
        return hashlib.sha256((self.salt + "\0" + " ".join(w.casefold() for w in words)).encode()).hexdigest()[:32]

    @classmethod
    def of(cls, names: Iterable[str], salt: str) -> NameDigests:
        made = cls(salt)
        for name in names:
            words = _NAME_WORD.findall(str(name or ""))[: cls.MAX_WORDS]
            if not words or all(w.casefold() in _PLAIN_DEVICE_WORDS for w in words):
                continue
            if len(words) > 1:
                made.whole.add(made.digest(words))
            for w in words:
                if len(w) >= 3 and w[:1].isupper() and w.casefold() not in _EVERYDAY_NAMES | _PLAIN_DEVICE_WORDS:
                    made.single.add(made.digest([w]))
        return made

    @classmethod
    def load(cls, path: Path) -> NameDigests | None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return cls(str(data.get("salt") or ""), data.get("whole") or [], data.get("single") or [])

    def dump(self) -> str:
        return json.dumps({"about": "Digests of contact and device names, for scripts/check_publish_safe.py. Never "
                                    "committed (data/ is ignored).", "salt": self.salt, "whole": sorted(self.whole),
                           "single": sorted(self.single)}, indent=1) + "\n"

    def find(self, text: str) -> list[tuple[int, int]]:
        if not self.whole and not self.single:
            return []
        found = [(m.start(), m.end(), m.group(0)) for m in _NAME_WORD.finditer(text)]
        hits = []
        for i, (start, end, word) in enumerate(found):
            parts = re.split(r"['\u2019]", word)  # "Priya's" -> "Priya"
            if word[:1].isupper() and any(self.digest([w]) in self.single for w in {word, parts[0]}):
                hits.append((start, end))
            for size in range(2, self.MAX_WORDS + 1):
                group = found[i:i + size]
                if len(group) == size and self.digest([g[2] for g in group]) in self.whole:
                    hits.append((start, group[-1][1]))
        return hits


#: Where the export leaves the digests of the contact and device names.
PRIVATE_NAMES = "data/private-names.json"
_MACHINE_NAME = re.compile(r"\b(?:DESKTOP|LAPTOP|WIN|WS|PC|SRV|NAS)-(?=[A-Z0-9-]*\d)[A-Z0-9][A-Z0-9-]{3,14}\b|"
                           r"\b[A-Za-z0-9][\w-]*\.(?:local|lan|home|internal|corp|intranet|fritz\.box)\b")
_DOC_NETS = tuple(ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24"))


def _is_ip(m: re.Match[str]) -> bool:
    try:
        addr = ipaddress.ip_address(m.group(1))
    except ValueError:
        return False
    return not (addr.is_loopback or addr.is_unspecified or any(addr in n for n in _DOC_NETS) or m.group(2))


def training_problems(text: str, *, profanity: Profanity, names: NameDigests | None = None,
                      identity: Identity | None = None) -> list[tuple[str, int, int]]:
    """``(what, start, end)`` of everything in ``text`` that must not be published as training data: secrets, personal
    data, profanity. Used by the export (an item with any of them is dropped) and by this check."""
    out: list[tuple[str, int, int]] = []
    for rule in TOKEN_RULES:
        out += [("secret", m.start(), m.end()) for m in rule.pattern.finditer(text)
                if rule.id == "private-key" or not looks_fake(m.group(rule.group))]
    for rx, what in ((DB_URL_PASSWORD, "secret"), (HARDCODED, "secret"), (_SPOKEN_SECRET, "secret in words")):
        out += [(what, m.start(1), m.end(1)) for m in rx.finditer(text)
                if not _PLACEHOLDER.match(m.group(1)) and not m.group(1).startswith(("$", "%", "{", "<", "["))]
    for m in EMAIL.finditer(text):
        domain = m.group(0).rsplit("@", 1)[1].lower()
        if domain.rsplit(".", 1)[-1] not in _FILE_TLDS and not _RESERVED_DOMAIN.search(domain):
            out.append(("e-mail address", m.start(), m.end()))
    for rx in PHONE_PATTERNS:
        for m in rx.finditer(text):
            digits = re.sub(r"\D", "", m.group(0))
            if 9 <= len(digits) <= 15 and len(set(digits)) > 2 and not _fictional_number(digits):
                out.append(("phone number", m.start(), m.end()))
    out += [("IP address", m.start(1), m.end(1)) for m in IPV4.finditer(text) if _is_ip(m)]
    out += [("host name", m.start(), m.end()) for m in _MACHINE_NAME.finditer(text)]
    out += [("local path", m.start(), m.end()) for m in ABSOLUTE_PATH.finditer(text)]
    if identity is not None:
        for kind, word in identity.words():
            what = {"personal:username": "user name", "personal:hostname": "host name"}.get(kind, "personal term")
            out += [(what, m.start(), m.end()) for m in
                    re.finditer(rf"(?i)(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", text)]
    if names is not None:
        out += [("name of a contact or device", s, e) for s, e in names.find(text)]
    out += [("profanity", s, e) for s, e in profanity.find(text)]
    return sorted(out, key=lambda t: (t[1], t[2]))


# =============================================================================================== identity
@dataclass
class Identity:
    username: str = ""
    hostname: str = ""
    home: str = ""
    machine_ips: set[str] = field(default_factory=set)  # this PC's addresses outside the LAN ranges
    terms: list[str] = field(default_factory=list)

    def words(self) -> list[tuple[str, str]]:
        """(kind, word) pairs searched as whole words, case-insensitively."""
        out = []
        if self.username and len(self.username) >= 3 and self.username.lower() not in GENERIC_IDENTITIES:
            out.append(("personal:username", self.username))
        if self.hostname and len(self.hostname) >= 4 and self.hostname.lower() not in GENERIC_IDENTITIES:
            out.append(("personal:hostname", self.hostname))
        out.extend(("personal:term", t) for t in self.terms if len(t) >= 3)
        return out


def detect_identity(extra_terms: Iterable[str] = ()) -> Identity:
    """This PC's user name, host name, home folder and IP addresses (computed at run time, never stored)."""
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if not user:
        try:
            user = getpass.getuser()
        except (OSError, KeyError):
            user = ""
    host = os.environ.get("COMPUTERNAME") or socket.gethostname() or platform.node() or ""
    host = host.split(".")[0]
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(str(info[4][0]))
    except OSError:
        pass
    keep = set()
    for ip in ips:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_unspecified or any(addr in n for n in LAN_NETS):
            continue
        keep.add(ip)
    try:
        home = str(Path.home())
    except RuntimeError:
        home = ""
    terms = [t.strip() for t in extra_terms if t and t.strip()]
    return Identity(username=user, hostname=host, home=home, machine_ips=keep, terms=terms)


# =============================================================================================== .env values
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=\s*(.*)$")
_SECRET_KEY_NAME = re.compile(r"(?i)(?:^|_)(?:SECRET|TOKEN|PASSWORD|PASSWD|PWD|PASS|CREDENTIALS?|PRIVATE|SALT|"
                              r"SIGNATURE|DSN)(?:_|$)|(?:^|_)KEY$")
_IDENTITY_KEY_NAME = re.compile(r"(?i)^(?!RATE_LIMIT)\w*(?:^|_)(?:USER|USERNAME|LOGIN|EMAIL|MAIL_FROM)$")
_GENERIC_VALUES = {"true", "false", "yes", "no", "on", "off", "none", "null", "admin", "administrator", "root",
                   "user", "postgres", "elvin", "elvin-ace", "elvinace", "elvin_ace", "app", "test", "development",
                   "production", "localhost", "127.0.0.1", "0.0.0.0", "changeme", "change-me",  # noqa: S104
                   "password"}
_URL_USERINFO = re.compile(r"^[a-z][a-z0-9+.-]*://([^:/@\s]*):([^@/\s]+)@", re.I)
_SEPARATOR = re.compile(r"[:/@=?&#|\\]")
_RUN_SPLIT = re.compile(r"[\s\"'`<>()\[\]{},;]+")
_TOKEN_CHARS = re.compile(r"[A-Za-z0-9+/=_\-.~!$%^*]{16,}")


def _clean_env_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value.split(" #", 1)[0].strip()


def _secretish(key: str, value: str) -> bool:
    """Is this .env value a secret (or an account name) whose appearance in a file must be reported? Plain
    settings (ports, hosts, URLs without a password, paths, model names) are not: they appear in the docs."""
    if len(value) < 6 or value.lower() in _GENERIC_VALUES or re.fullmatch(r"[\d.,:_-]+", value):
        return False
    if _SECRET_KEY_NAME.search(key) or _IDENTITY_KEY_NAME.search(key):
        return True
    # An unknown key holding something that looks like a random token (no URL, path, JSON or list structure).
    classes = sum(bool(re.search(p, value)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    return bool(_TOKEN_CHARS.fullmatch(value)) and classes >= 3 and entropy(value) >= 3.5


class EnvSecrets:
    """SHA-256 digests of the secret values in the given .env files. Each value is hashed right after it is read
    and then dropped: only (length, digest, key name) are kept, so a value can be recognised but never shown."""

    def __init__(self, files: Iterable[Path]) -> None:
        self.by_length: dict[int, dict[str, str]] = {}  # length -> {sha256: key name}
        self._quick: set[tuple[int, int]] = set()        # (length, process-local hash) - cheap pre-filter
        self.count = 0
        for path in files:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                m = _ENV_LINE.match(line)
                if not m or line.lstrip().startswith("#"):
                    continue
                key, value = m.group(1), _clean_env_value(m.group(2))
                candidates = [value] if _secretish(key, value) else []
                creds = _URL_USERINFO.match(value)
                if creds and len(creds.group(2)) >= 4 and creds.group(2).lower() not in _GENERIC_VALUES:
                    candidates.append(creds.group(2))  # the password inside DATABASE_URL / REDIS_URL ...
                for v in candidates:
                    self.by_length.setdefault(len(v), {})[sha256(v)] = key
                    self._quick.add((len(v), hash(v)))
                    self.count += 1
            del text

    def find(self, line: str) -> Iterator[tuple[int, int, str]]:
        """(start, end, key name) of every .env secret inside ``line``. Candidate windows start at the beginning of
        a token or right after a separator (``:/@=?&#``...) and have the length of a known secret; each one is
        compared by digest."""
        if not self.by_length:
            return
        lengths = sorted(self.by_length)
        shortest = lengths[0]
        pos = 0
        for m in [*_RUN_SPLIT.finditer(line), None]:
            end = m.start() if m is not None else len(line)
            if end - pos >= shortest:
                starts = [pos] + [s.end() for s in _SEPARATOR.finditer(line, pos, end)]
                for s in starts:
                    for n in lengths:
                        if s + n > end:
                            break
                        window = line[s:s + n]
                        if (n, hash(window)) in self._quick:
                            key = self.by_length[n].get(sha256(window))
                            if key:
                                yield s, s + n, key
            if m is not None:
                pos = m.end()


# =============================================================================================== allow-list
@dataclass
class AllowRule:
    kinds: list[str]
    paths: list[str]
    values: set[str]
    value_globs: list[str]
    sha256s: set[str]
    reason: str
    index: int

    def matches(self, finding: Finding) -> bool:
        if finding.kind in NEVER_ALLOWED:
            return False
        if not any(fnmatch.fnmatchcase(finding.kind, k) for k in self.kinds):
            return False
        if self.paths and not any(glob_match(finding.path, p) for p in self.paths):
            return False
        if not (self.values or self.value_globs or self.sha256s):
            return True  # the whole kind in these files
        key = finding.value_key.lower()
        if key and (key in self.values or any(fnmatch.fnmatchcase(key, g) for g in self.value_globs)):
            return True
        return bool(finding.value_sha256) and finding.value_sha256 in self.sha256s

    def label(self) -> str:
        return f"rule #{self.index + 1}: {self.reason}"


#: Kinds no allow-list rule can hide.
NEVER_ALLOWED = {"secret:env-value", "secret:private-key", "file:too-large", "file:secret-file", "file:private",
                 "file:runtime-data", "file:dependabot"}


def load_allowlist(path: Path | None) -> list[AllowRule]:
    if path is None or not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    rules = []
    for i, raw in enumerate(data.get("rules") or []):
        reason = str(raw.get("reason") or "").strip()
        kinds = raw.get("kinds") or ([raw["kind"]] if raw.get("kind") else [])
        if not reason or not kinds:
            raise ValueError(f"{path.name}: rule #{i + 1} needs 'kinds' and a 'reason'")
        rules.append(AllowRule(
            kinds=[str(k) for k in kinds], paths=[str(p) for p in raw.get("paths") or []],
            values={str(v).lower() for v in raw.get("values") or []},
            value_globs=[str(v).lower() for v in raw.get("value_globs") or []],
            sha256s={str(v).lower() for v in raw.get("sha256") or []}, reason=reason, index=i))
    return rules


# =============================================================================================== scanning
class Scanner:
    def __init__(self, root: Path, *, identity: Identity, env: EnvSecrets, allow: list[AllowRule],
                 ignore_case: bool | None = None, allowlist_rel: str | None = None,
                 names: NameDigests | None = None, profanity: Profanity | None = None) -> None:
        self.root = root
        self.names = names
        self.profanity = profanity or Profanity()
        self.identity = identity
        self.env = env
        self.allow = allow
        self.ignore_case = ignore_case
        # The allow-list file names the values it allows: those mentions are not findings themselves.
        self.allowlist_rel = allowlist_rel
        self.allowlist_values = set().union(*(r.values for r in allow)) if allow else set()
        self.allowlist_globs = [g for r in allow for g in r.value_globs]
        self.findings: list[Finding] = []
        self.allowed: list[Finding] = []
        self.rule_hits: Counter[int] = Counter()
        self.files: list[str] = []
        self.stats = Counter()
        words = identity.words()
        self.word_rx = [(kind, word, re.compile(rf"(?i)(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])"))
                        for kind, word in words]
        self.machine_ips = set(identity.machine_ips)
        self.username = identity.username.lower()

    # ----------------------------------------------------------------------------------------- helpers
    def add(self, finding: Finding) -> None:
        for rule in self.allow:
            if rule.matches(finding):
                finding.allowed_by = rule.label()
                self.allowed.append(finding)
                self.rule_hits[rule.index] += 1
                return
        key = finding.value_key.lower()
        if (finding.path == self.allowlist_rel and finding.kind not in NEVER_ALLOWED and key
                and (key in self.allowlist_values or any(fnmatch.fnmatchcase(key, g) for g in self.allowlist_globs))):
            finding.allowed_by = "a value named by an allow-list rule"
            self.allowed.append(finding)
            return
        self.findings.append(finding)

    def run(self) -> None:
        self.files = publishable_files(self.root, ignore_case=self.ignore_case)
        for rel in self.files:
            self.scan_file(rel)

    def scan_file(self, rel: str) -> None:
        path = self.root / rel
        try:
            size = path.stat().st_size
        except OSError:
            return
        name = rel.rsplit("/", 1)[-1]
        ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name.lstrip(".") else ""
        self.stats["files"] += 1
        self.check_file_kind(rel, name, ext, size)
        if size > MAX_TEXT_BYTES:
            self.stats["skipped-large"] += 1
            return
        try:
            data = path.read_bytes()
        except OSError:
            return
        head = data[:SNIFF_BYTES]
        if b"\x00" in head or (ext in MEDIA_EXT | EXECUTABLE_EXT | MODEL_EXT | ARCHIVE_EXT | DATABASE_EXT):
            self.stats["binary"] += 1
            if ext not in MEDIA_EXT | EXECUTABLE_EXT | MODEL_EXT | ARCHIVE_EXT | DATABASE_EXT:
                magic = _magic_kind(head)
                self.add(Finding(rel, 0, "file:executable" if magic else "file:binary",
                                 f"{magic or 'binary'} file ({size / MB:.1f} MB): binaries cannot be reviewed - keep "
                                 "it out of git (.gitignore) or replace it with its source"))
            self.scan_binary_identity(rel, data)
            return
        self.stats["text"] += 1
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
            if rel.startswith("training/"):
                self.add(Finding(rel, 0, "training:encoding", "not UTF-8: training data must be UTF-8"))
        if text.startswith("\ufeff") and rel.startswith("training/"):
            self.add(Finding(rel, 0, "training:encoding", "starts with a byte-order mark: write UTF-8 without BOM"))
        if rel.startswith("training/"):
            self.check_training(rel, ext, text)
        is_test = any(glob_match(rel, g) for g in TEST_GLOBS)
        for lineno, line in enumerate(text.splitlines(), 1):
            self.scan_line(rel, lineno, line, is_test=is_test)
        self.scan_path_name(rel)

    def check_file_kind(self, rel: str, name: str, ext: str, size: int) -> None:
        low = rel.lower()
        top = low.split("/", 1)[0]
        if size > LIMIT_BYTES:
            self.add(Finding(rel, 0, "file:too-large", f"{size / MB:.1f} MB: GitHub refuses files over 100 MB"))
        elif size > WARN_BYTES:
            self.add(Finding(rel, 0, "file:large", f"{size / MB:.1f} MB: over GitHub's 50 MB warning size"))
        if low in PRIVATE_FILES:
            self.add(Finding(rel, 0, "file:private", PRIVATE_FILES[low]))
        if top in RUNTIME_DIRS and "/" in low:
            self.add(Finding(rel, 0, "file:runtime-data", RUNTIME_DIRS[top]))
        if SECRET_FILE.search(low):
            self.add(Finding(rel, 0, "file:secret-file", "a file that normally holds secrets or keys"))
        if DEPENDABOT_FILE.match(low):
            self.add(Finding(rel, 0, "file:dependabot", "Dependabot is switched off for this project - delete the file "
                             "(Elvin Ace checks its own packages; docs/PUBLISHING.md)"))
        if ext in EXECUTABLE_EXT:
            self.add(Finding(rel, 0, "file:executable",
                             f"executable/binary ({size / MB:.1f} MB) - download it at install time instead"))
        elif ext in DATABASE_EXT:
            self.add(Finding(rel, 0, "file:database", "a database or dump: holds private runtime data"))
        elif ext in MODEL_EXT:
            self.add(Finding(rel, 0, "file:model", "model weights / serialized data: download them at runtime"))
        elif ext in ARCHIVE_EXT:
            self.add(Finding(rel, 0, "file:archive", "an archive cannot be reviewed: commit the files instead"))
        elif ext in LOG_EXT or ("/logs/" in f"/{low}" and ext in {".txt", ".out", ".err", ""}):
            self.add(Finding(rel, 0, "file:log", "a log file: may contain personal data"))

    def scan_binary_identity(self, rel: str, data: bytes) -> None:
        """Pictures and fonts can carry metadata (author, editor paths): look for this PC's identity in them."""
        text = data.decode("latin-1")
        m = HOME_PATH.search(text)
        if m and not _is_placeholder_name(m.group(1)):
            self.add(Finding(rel, 0, "personal:home-path", "inside a binary file (metadata?)",
                             mask_middle(m.group(1)), value_key=m.group(1).lower()))
            text = text[:m.start()] + text[m.end():]  # the user name inside that path is the same finding
        for kind, word, rx in self.word_rx:
            if rx.search(text):
                self.add(Finding(rel, 0, kind, "inside a binary file (metadata?)", mask_middle(word),
                                 value_key=word.lower()))

    def scan_path_name(self, rel: str) -> None:
        for kind, word, rx in self.word_rx:
            if rx.search(rel):
                self.add(Finding(rel, 0, kind, "in the file name", mask_middle(word), value_key=word.lower()))

    # --------------------------------------------------------------------------------------- per line
    def scan_line(self, rel: str, lineno: int, line: str, *, is_test: bool) -> None:
        if not line.strip():
            return
        secrets: list[tuple[int, int, Finding]] = []
        personal: list[tuple[int, int, Finding, str]] = []  # (start, end, finding, mask)

        for start, end, key in self.env.find(line):
            secrets.append((start, end, Finding(rel, lineno, "secret:env-value",
                                                f"equals the value of {key} in .env",
                                                f"[value of .env {key}]")))
        for rule in TOKEN_RULES:
            for m in rule.pattern.finditer(line):
                value = m.group(rule.group)
                if rule.id != "private-key" and looks_fake(value):
                    continue
                secrets.append((m.start(rule.group), m.end(rule.group),
                                Finding(rel, lineno, f"secret:{rule.id}", rule.title,
                                        mask_secret(value, rule.prefix), sha256(value))))
        for m in DB_URL_PASSWORD.finditer(line):
            value = m.group(1)
            if _PLACEHOLDER.match(value) or value.startswith(("$", "%", "{", "<")) or looks_fake(value):
                continue
            secrets.append((m.start(1), m.end(1), Finding(rel, lineno, "secret:url-password",
                                                          "password inside a URL", mask_secret(value),
                                                          sha256(value))))
        for m in HARDCODED.finditer(line):
            value = m.group(1)
            if (_PLACEHOLDER.match(value) or _CODE_VALUE.search(line) or entropy(value) < 2.8
                    or value.startswith(("$", "%", "{", "<", "/", "http"))):
                continue
            secrets.append((m.start(1), m.end(1), Finding(rel, lineno, "secret:hardcoded-password",
                                                          "password / secret assigned in the file",
                                                          mask_secret(value), sha256(value))))

        for m in HOME_PATH.finditer(line):
            name = m.group(1)
            if _is_placeholder_name(name):
                continue
            mine = name.lower() == self.username
            personal.append((m.start(1), m.end(1), Finding(
                rel, lineno, "personal:home-path",
                "this PC's home folder" if mine else "a user's home folder (use a placeholder such as <you>)",
                value_key=name.lower()), mask_middle(name)))
        for m in POSIX_HOME.finditer(line):
            name = m.group(1)
            if self.username and name.lower() == self.username:
                personal.append((m.start(1), m.end(1), Finding(rel, lineno, "personal:home-path",
                                                               "this PC's home folder", value_key=name.lower()),
                                 mask_middle(name)))
        for kind, word, rx in self.word_rx:
            for m in rx.finditer(line):
                what = {"personal:username": "this PC's user name", "personal:hostname": "this PC's host name"}.get(
                    kind, "a personal term (--personal)")
                personal.append((m.start(), m.end(), Finding(rel, lineno, kind, what, value_key=word.lower()),
                                 mask_middle(m.group(0))))
        for m in EMAIL.finditer(line):
            value = m.group(0)
            domain = value.rsplit("@", 1)[1].lower()
            if domain.rsplit(".", 1)[-1] in _FILE_TLDS:
                continue
            if _URL_CREDENTIALS_BEFORE.search(line, 0, m.start()):
                continue  # scheme://user:password@host - a credential (secret:url-password), not an address
            personal.append((m.start(), m.end(), Finding(rel, lineno, "personal:email", "e-mail address",
                                                         value_key=value.lower()), mask_email(value)))
        for rx in PHONE_PATTERNS:
            for m in rx.finditer(line):
                value = m.group(0).rstrip(" .-")
                digits = re.sub(r"\D", "", value)
                if not 9 <= len(digits) <= 15 or len(set(digits)) <= 2:
                    continue
                personal.append((m.start(), m.start() + len(value), Finding(
                    rel, lineno, "personal:phone", "phone number", value_key=digits), mask_phone(value)))
        for m in IPV4.finditer(line):
            ip, prefix = m.group(1), m.group(2)
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError:
                continue
            if ip in self.machine_ips:
                personal.append((m.start(1), m.end(1), Finding(rel, lineno, "personal:machine-ip",
                                                               "an IP address of this PC", value_key=ip),
                                 mask_ip(ip)))
                continue
            if not any(addr in n for n in LAN_NETS):
                continue
            last = int(ip.rsplit(".", 1)[1])
            if prefix:
                net = ipaddress.ip_network(f"{ip}{prefix}", strict=False)
                if net.network_address == addr and net.prefixlen < 32:
                    continue  # a network range such as 10.0.0.0/8, not a host
            elif last in (0, 255):
                continue
            personal.append((m.start(1), m.end(1), Finding(rel, lineno, "personal:lan-ip",
                                                           "LAN IP address in a test" if is_test else
                                                           "LAN IP address", value_key=ip), mask_ip(ip)))

        # A span inside a bigger finding of the same category is the same thing (the user name inside the home
        # path, a URL password that is also a .env value...): keep the biggest / most specific one.
        kept_secrets = _dedupe([(s, e, f) for s, e, f in secrets], prefer="secret:env-value")
        for _, _, finding in kept_secrets:
            self.add(finding)
        kept_personal = _dedupe([(s, e, f) for s, e, f, _ in personal])
        masks = {id(f): mask for _, _, f, mask in personal}
        if kept_personal:
            # The masked line, built left to right; every finding remembers where it starts in it.
            pieces, starts, cursor = [], {}, 0
            for s, e, f in kept_personal:
                pieces.append(line[cursor:s])
                starts[id(f)] = sum(len(p) for p in pieces)
                pieces.append(masks[id(f)])
                cursor = e
            pieces.append(line[cursor:])
            masked = "".join(pieces)
            for _s, _e, f in kept_personal:
                f.excerpt = _window(masked, starts[id(f)])
                self.add(f)

    def check_training_text(self, rel: str, lineno: int, text: str, *, decoded: bool) -> None:
        """What training data must not hold beyond the checks of every file: any IP address or host name, a name of a
        contact or device, profanity. Text hidden by JSON escapes is checked for secrets and personal data as well."""
        seen: set[tuple[str, int]] = set()
        for what, start, end in training_problems(text, profanity=self.profanity, names=self.names):
            if (what in _EVERY_FILE and not decoded) or (what, start) in seen:
                continue  # found (and masked) line by line already
            seen.add((what, start))
            kind = {"profanity": "training:profanity", "name of a contact or device": "training:name"}.get(
                what, {"secret in words": "training:secret", "e-mail address": "training:email"}.get(
                    what, "training:" + what.lower().replace(" ", "-")))
            shown = not what.startswith(("secret", "profanity"))
            hidden = _window(text[:start] + "***" + text[end:], start) if shown else ""
            self.add(Finding(rel, lineno, kind, f"{what}: training data must not contain it", hidden))

    def check_training(self, rel: str, ext: str, text: str) -> None:
        if "\r" in text:
            self.add(Finding(rel, 0, "training:line-endings", "CR/CRLF line endings: training data must use LF"))
        if ext == ".json":
            try:
                data = json.loads(text)
            except ValueError as exc:
                self.add(Finding(rel, getattr(exc, "lineno", 0) or 0, "training:json", f"invalid JSON: {exc}"[:200]))
                return
            # JSON escapes backslashes ("\\b" in a regex): look at the decoded strings, not the raw text.
            for value in _json_strings(data):
                encoded = json.dumps(value, ensure_ascii=False)[1:-1]
                at = text.find(encoded[:60])
                self.check_training_text(rel, text.count("\n", 0, at) + 1 if at >= 0 else 0, value,
                                         decoded=encoded not in text)
                m = ABSOLUTE_PATH.search(value)
                if m:
                    lineno = text.count("\n", 0, at) + 1 if at >= 0 else 0
                    self.add(Finding(rel, lineno, "training:absolute-path",
                                     "absolute path: training data must be portable", _window(value, m.start())))
            return
        for lineno, line in enumerate(text.splitlines(), 1):
            self.check_training_text(rel, lineno, line, decoded=False)
            m = ABSOLUTE_PATH.search(line)
            if m:
                self.add(Finding(rel, lineno, "training:absolute-path",
                                 "absolute path: training data must be portable", _window(line, m.start())))


#: A Windows drive path, a UNC share or a POSIX home / system folder (in decoded text).
ABSOLUTE_PATH = re.compile(r"(?i)(?<![\w/\\])(?:[a-z]:[\\/]|\\\\[\w.$-]+\\[\w$.-]|/(?:home|Users|root|mnt|var|tmp|"
                           r"opt|etc)/)")


#: Found in every file by :meth:`Scanner.scan_line` (and ``training:absolute-path``): not reported twice.
_EVERY_FILE = {"secret", "e-mail address", "phone number", "local path"}


def _json_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield str(k)
            yield from _json_strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _json_strings(v)


def _dedupe(spans: list[tuple[int, int, Finding]], prefer: str = "") -> list[tuple[int, int, Finding]]:
    order = sorted(spans, key=lambda t: (-(t[1] - t[0]), 0 if t[2].kind == prefer else 1, t[0]))
    kept: list[tuple[int, int, Finding]] = []
    for s, e, f in order:
        if any(ks <= s and e <= ke for ks, ke, _ in kept):
            continue
        kept.append((s, e, f))
    return sorted(kept, key=lambda t: t[0])


def _window(masked: str, start: int, width: int = 110) -> str:
    """About ``width`` characters of the (already masked) line around position ``start``."""
    lo = max(0, min(start - width // 3, len(masked) - width))
    hi = min(len(masked), lo + width)
    snippet = masked[lo:hi].strip()
    return ("…" if lo > 0 else "") + snippet + ("…" if hi < len(masked) else "")


def _magic_kind(head: bytes) -> str:
    if head.startswith(b"MZ"):
        return "Windows executable"
    if head.startswith(b"\x7fELF"):
        return "ELF executable"
    if head[:4] in (b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe",
                    b"\xca\xfe\xba\xbe"):
        return "Mach-O executable"
    return ""


# =============================================================================================== report
_FIX_HINTS = {
    "secret": "remove the value (read it from .env / the environment) and rotate it if it was ever shared",
    "personal": "replace it with a placeholder (<you>, <this-PC-IP>, someone@example.com, 555-0100 ...)",
    "file": "add it to .gitignore (or delete it); binaries/tools are downloaded by install.bat",
    "training": "re-run scripts/export_training_data.py, or fix the file (UTF-8, LF, relative paths, valid JSON; no "
                "names, addresses or profanity)",
}


def render(scanner: Scanner, *, show_allowed: bool = False, list_files: bool = False) -> str:
    out: list[str] = []
    s = scanner.stats
    out.append(f"Publish safety check - {len(scanner.files)} files would be committed "
               f"({s['text']} text, {s['binary']} binary)")
    out.append(f".env values compared by SHA-256: {scanner.env.count} · allow-list rules: {len(scanner.allow)} "
               f"({len(scanner.allowed)} finding(s) allowed)")
    names = scanner.names
    out.append("training/ checked for profanity and for "
               + (f"{len(names.whole) + len(names.single)} contact / device name digest(s)" if names is not None else
                  "addresses (no contact / device names: run scripts/export_training_data.py first to check those)"))
    if list_files:
        out.append("")
        out.append("Files that would be committed:")
        out.extend(f"  {f}" for f in scanner.files)
    if show_allowed and scanner.allowed:
        out.append("")
        out.append("Allowed by the allow-list:")
        for f in sorted(scanner.allowed, key=lambda f: (f.path, f.line)):
            out.append(f"  {f.path}:{f.line}  {f.kind}  {f.excerpt or f.detail}  <- {f.allowed_by}")
    unused = [r for r in scanner.allow if not scanner.rule_hits[r.index]]
    if unused:
        out.append("")
        out.append("Note - allow-list rules that matched nothing (remove them: a stale rule could hide real data):")
        out.extend(f"  {r.label()}" for r in unused)
    out.append("")
    if not scanner.findings:
        out.append("OK: nothing to fix - the files above are safe to publish by these checks.")
        return "\n".join(out)
    out.append(f"FAIL: {len(scanner.findings)} finding(s)")
    by_cat: dict[str, list[Finding]] = {}
    for f in scanner.findings:
        by_cat.setdefault(f.category, []).append(f)
    for cat in ("secret", "personal", "file", "training"):
        items = by_cat.get(cat)
        if not items:
            continue
        out.append("")
        out.append(f"[{cat}] {len(items)} - fix: {_FIX_HINTS[cat]}")
        for f in sorted(items, key=lambda f: (f.path, f.line, f.kind)):
            where = f"{f.path}:{f.line}" if f.line else f.path
            tail = f"  {f.excerpt}" if f.excerpt else ""
            out.append(f"  {where}  {f.kind}  ({f.detail}){tail}")
    out.append("")
    out.append("Allow-list (fixtures only, with a reason): scripts/publish_allowlist.json - see docs/PUBLISHING.md")
    return "\n".join(out)


def env_files(root: Path, extra: Iterable[str]) -> list[Path]:
    files = [p for p in sorted(root.glob(".env*")) if p.is_file() and p.name not in (".env.example",)]
    files += [Path(e) for e in extra]
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that every file git would commit is safe to publish.")
    parser.add_argument("--root", type=Path, default=ROOT, help="project folder (default: this repository)")
    parser.add_argument("--allowlist", type=Path, default=None,
                        help="allow-list JSON (default: scripts/publish_allowlist.json under --root)")
    parser.add_argument("--env-file", action="append", default=[],
                        help="another env file whose secret values must not appear (repeatable)")
    parser.add_argument("--personal", action="append", default=[],
                        help="a personal term to search for, e.g. your real name (repeatable; also "
                             "PUBLISH_CHECK_PERSONAL=a,b)")
    parser.add_argument("--list", action="store_true", help="list every file that would be committed")
    parser.add_argument("--show-allowed", action="store_true", help="also list the findings the allow-list allowed")
    parser.add_argument("--json", action="store_true", help="JSON report (masked, like the text report)")
    parser.add_argument("--case-sensitive", action="store_true",
                        help="match .gitignore case-sensitively (git's default on Linux)")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # a redirected Windows console defaults to cp1252
        if (getattr(stream, "encoding", "") or "").lower().replace("-", "") != "utf8" and hasattr(stream,
                                                                                                "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    root = args.root.resolve()
    if not root.is_dir():
        print(f"not a folder: {root}", file=sys.stderr)
        return 2
    allow_path = args.allowlist or (root / "scripts" / "publish_allowlist.json")
    try:
        allow = load_allowlist(allow_path)
    except (ValueError, OSError) as exc:
        print(f"allow-list error: {exc}", file=sys.stderr)
        return 2
    terms = list(args.personal) + [t for t in os.environ.get("PUBLISH_CHECK_PERSONAL", "").split(",") if t.strip()]
    try:
        allowlist_rel = allow_path.resolve().relative_to(root).as_posix()
    except ValueError:
        allowlist_rel = None
    scanner = Scanner(root, identity=detect_identity(terms), env=EnvSecrets(env_files(root, args.env_file)),
                      allow=allow, ignore_case=False if args.case_sensitive else None, allowlist_rel=allowlist_rel,
                      names=NameDigests.load(root / PRIVATE_NAMES))
    scanner.run()
    if args.json:
        print(json.dumps({"ok": not scanner.findings, "files": len(scanner.files), "stats": dict(scanner.stats),
                          "findings": [f.public() for f in scanner.findings],
                          "allowed": [f.public() for f in scanner.allowed]}, indent=2, ensure_ascii=False))
    else:
        print(render(scanner, show_allowed=args.show_allowed, list_files=args.list))
    return 1 if scanner.findings else 0


if __name__ == "__main__":
    sys.exit(main())
