"""Secret detection shared by Bug Hunt and the GitHub push guard (nothing secret is ever pushed).

``scan_text(text, path)`` finds credentials in file contents (cloud keys, tokens, private keys, passwords in
code, database URLs with passwords); ``risky_file(path)`` flags files that should never be committed (``.env``,
private keys, credential stores). Matches are masked before they are shown or stored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SecretRule:
    id: str
    title: str
    pattern: re.Pattern[str]
    severity: str = "high"
    group: int = 0  # regex group holding the secret value (0 = whole match)


RULES: tuple[SecretRule, ...] = (
    SecretRule("aws-access-key", "AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "critical"),
    SecretRule("aws-secret-key", "AWS secret access key",
               re.compile(r"(?i)aws.{0,30}(?:secret|private).{0,30}['\"]([0-9a-zA-Z/+]{40})['\"]"), "critical", 1),
    SecretRule("github-token", "GitHub token",
               re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{22,255})\b"), "critical"),
    SecretRule("gitlab-token", "GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"), "critical"),
    SecretRule("slack-token", "Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), "high"),
    SecretRule("slack-webhook", "Slack webhook URL",
               re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]{20,}"), "high"),
    SecretRule("private-key", "Private key",
               re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----"),
               "critical"),
    SecretRule("google-api-key", "Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "high"),
    SecretRule("stripe-key", "Stripe live key", re.compile(r"\b(?:sk|rk)_live_[0-9a-zA-Z]{20,}\b"), "critical"),
    SecretRule("anthropic-key", "Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"), "critical"),
    SecretRule("openai-key", "OpenAI API key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}\b"),
               "critical"),
    SecretRule("sendgrid-key", "SendGrid API key",
               re.compile(r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b"), "high"),
    SecretRule("twilio-key", "Twilio API key", re.compile(r"\bSK[0-9a-fA-F]{32}\b"), "medium"),
    SecretRule("npm-token", "npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), "critical"),
    SecretRule("jwt", "JSON Web Token",
               re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "medium"),
    SecretRule("db-url-password", "Database URL with a password",
               re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqp|mssql)"
                          r"(?:\+\w+)?://[^:\s/@'\"]+:([^@\s/'\"]{4,})@"), "high", 1),
    SecretRule("hardcoded-password", "Hard-coded password / secret",
               re.compile(r"(?i)\b(?:password|passwd|pwd|secret|secret[_-]?key|api[_-]?key|apikey|access[_-]?token|"
                          r"auth[_-]?token|client[_-]?secret|private[_-]?key)\b[\"']?\s*[:=]\s*[\"']([^\"'\s]{8,})[\"']"),
               "high", 1),
)

_PLACEHOLDER = re.compile(r"(?i)^(?:x{4,}|\*{4,}|change[_-]?me|example|sample|dummy|test|testing|placeholder|"
                          r"your[_-].*|<.*>|\$\{.*\}|\{\{.*\}\}|%\(.*\)s|none|null|undefined|password|secret|"
                          r"redacted|todo|fixme|\.{3,}|0+|1234.*|abcd.*)$")
_CODE_VALUE = re.compile(r"(?i)(os\.environ|getenv|process\.env|settings\.|config\[|env\(|import\.meta\.env)")

RISKY_NAMES = re.compile(r"(?i)(^|/)(\.env(\.(?!example|sample|template|dist)[\w.-]+)?|id_rsa|id_dsa|id_ecdsa|"
                         r"id_ed25519|\.pypirc|\.netrc|_netrc|\.git-credentials|credentials(\.json)?|"
                         r"service[-_]?account[\w.-]*\.json|[\w.-]+\.(pem|key|p12|pfx|jks|keystore|ppk|kdbx))$")


def mask(value: str) -> str:
    value = value.strip()
    if len(value) <= 8:
        return "****"
    return f"{value[:4]}…{value[-2:]} ({len(value)} chars)"


def scan_text(text: str, path: str = "", *, max_findings: int = 50) -> list[dict[str, Any]]:
    """Secrets found in ``text`` (masked). Placeholders and values read from the environment are ignored."""
    findings: list[dict[str, Any]] = []
    if not text:
        return findings
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(line) > 4000:
            line = line[:4000]
        for rule in RULES:
            for m in rule.pattern.finditer(line):
                value = m.group(rule.group) if rule.group else m.group(0)
                if rule.id in ("hardcoded-password", "db-url-password") and (
                        _PLACEHOLDER.match(value) or _CODE_VALUE.search(line)):
                    continue
                findings.append({"rule": rule.id, "title": rule.title, "severity": rule.severity, "file": path,
                                 "line": lineno, "excerpt": mask(value)})
                if len(findings) >= max_findings:
                    return findings
    return findings


def risky_file(path: str) -> dict[str, Any] | None:
    """A file that should never be committed (``.env``, private keys, credential stores)."""
    if RISKY_NAMES.search(path.replace("\\", "/")):
        return {"rule": "secret-file", "title": "File that usually holds secrets", "severity": "high", "file": path,
                "line": 0, "excerpt": path.rsplit("/", 1)[-1]}
    return None
