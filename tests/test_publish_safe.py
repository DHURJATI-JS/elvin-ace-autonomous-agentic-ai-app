"""scripts/check_publish_safe.py: the pre-publish scanner.

Planted secrets and personal data in a temporary tree must be found (masked, never printed), .gitignore must be
honoured exactly like git honours it, and the allow-list must let documented fixtures through - but never a .env
secret. Every secret / personal value below is built at run time, so this file holds none of them itself."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import secrets
import shutil
import string
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which("git")
AT = "@"
USER = "jdoe"
HOST = "WS-JDOE-42"
MACHINE_IP = "100.101.102.103"


@pytest.fixture(scope="module")
def check() -> Any:
    spec = importlib.util.spec_from_file_location("check_publish_safe_under_test",
                                                  ROOT / "scripts" / "check_publish_safe.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


def rand(n: int, alphabet: str = string.ascii_letters + string.digits) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(n))


def write(root: Path, rel: str, content: str | bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8", newline="")
    return path


def scan(check: Any, root: Path, *, env: list[Path] | None = None, allow: Path | None = None,
         terms: tuple[str, ...] = ("Doevilla",)) -> Any:
    identity = check.Identity(username=USER, hostname=HOST, home="C:" + "\\Users\\" + USER,
                              machine_ips={MACHINE_IP}, terms=list(terms))
    scanner = check.Scanner(root, identity=identity, env=check.EnvSecrets(env or []),
                            allow=check.load_allowlist(allow), ignore_case=True,
                            allowlist_rel=allow.relative_to(root).as_posix() if allow and allow.is_relative_to(root)
                            else None)
    scanner.run()
    return scanner


def found(scanner: Any) -> set[tuple[str, str]]:
    return {(f.path, f.kind) for f in scanner.findings}


def run_main(check: Any, capsys: Any, *args: str) -> tuple[int, str]:
    code = check.main(list(args))
    out = capsys.readouterr()
    return code, out.out + out.err


# ===================================================================================================== secrets
def test_planted_secrets_are_found_masked_and_never_printed(check, tmp_path, capsys):
    gh = "ghp_" + rand(36)
    aws = "AKIA" + rand(16, string.ascii_uppercase + string.digits)
    password = rand(14)
    db_password = rand(12)
    env_secret = rand(40)
    env_password = rand(12)
    write(tmp_path, ".gitignore", ".env\n")
    write(tmp_path, ".env", f"SECRET_KEY={env_secret}\nADMIN_PASSWORD='{env_password}'\nPORT=8777\n"
                            "APP_NAME=Elvin Ace\nREDIS_URL=redis://127.0.0.1:6390/0\n")
    write(tmp_path, "README.md", f"token: {gh}\nkey id {aws}\n")
    write(tmp_path, "app/config.py", f'password = "{password}"\nREDIS_URL = "redis://127.0.0.1:6390/0"\n')
    write(tmp_path, "deploy/settings.yml", f"url: postgresql://app:{db_password}@db.internal:5432/app\n")
    write(tmp_path, "notes/key.md", "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIE...\n")
    write(tmp_path, "docs/howto.md", f"Paste {env_secret} here, then log in at https://admin:{env_password}{AT}"
                                     "intranet.example/login\n8777 and Elvin Ace are fine.\n")

    scanner = scan(check, tmp_path, env=[tmp_path / ".env"])
    assert found(scanner) == {
        ("README.md", "secret:github-token"), ("README.md", "secret:aws-access-key"),
        ("app/config.py", "secret:hardcoded-password"), ("deploy/settings.yml", "secret:url-password"),
        ("notes/key.md", "secret:private-key"), ("docs/howto.md", "secret:env-value")}
    env_hits = [f for f in scanner.findings if f.kind == "secret:env-value"]
    assert sorted(f.detail for f in env_hits) == ["equals the value of ADMIN_PASSWORD in .env",
                                                  "equals the value of SECRET_KEY in .env"]
    assert ".env" not in scanner.files  # ignored: never committed, never scanned

    planted = (gh, aws, password, db_password, env_secret, env_password)
    for args in (("--root", str(tmp_path)), ("--root", str(tmp_path), "--json", "--show-allowed")):
        code, out = run_main(check, capsys, *args)
        assert code == 1
        for value in planted:
            assert value not in out
            assert hashlib.sha256(value.encode()).hexdigest() not in out
    assert "[value of .env SECRET_KEY]" in out and "ghp_… (40 chars)" in out


def test_env_values_are_kept_as_digests_only(check, tmp_path):
    secret = rand(32)
    env = write(tmp_path, ".env", f"GATEWAY_API_KEY={secret}\nDATABASE_URL=postgresql+asyncpg://elvin:"
                                  f"{secret[:10]}{AT}127.0.0.1:5544/elvin\n")
    store = check.EnvSecrets([env])
    assert store.count == 2  # the API key and the password inside DATABASE_URL (the rest of the URL is no secret)
    dumped = repr(vars(store)) + json.dumps({str(k): v for k, v in store.by_length.items()})
    assert secret not in dumped and secret[:10] not in dumped
    assert hashlib.sha256(secret.encode()).hexdigest() in dumped


# =============================================================================================== personal data
def test_personal_data_is_found_and_masked(check, tmp_path):
    email = "jane.doe" + AT + "gmail.com"
    phone = "+61 412 " + "938 457"
    home = "C:" + "\\Users\\" + USER + "\\Desktop\\notes.txt"
    write(tmp_path, "docs/setup.md", "\n".join([
        f"Copy {home} first.",
        f"On Linux: /home/{USER}/elvin",
        f"Host {HOST} serves it.",
        f"Mail {email} or call {phone}.",
        "Open http://192.168.7.23:8777 on your phone.",
        f"Tailscale: {MACHINE_IP}",
        "Thanks to the Doevilla family.",
        "Placeholders are fine: C:\\Users\\<you>\\x, someone" + AT + "example.com, (415) 555-0142, 10.0.0.0/8.",
    ]))
    write(tmp_path, "tests/test_lan.py", 'CLIENT = "192.168.7.23"\n')
    scanner = scan(check, tmp_path, allow=ROOT / "scripts" / "publish_allowlist.json")
    by_line = {(f.line, f.kind) for f in scanner.findings if f.path == "docs/setup.md"}
    assert by_line == {(1, "personal:home-path"), (2, "personal:home-path"), (3, "personal:hostname"),
                       (4, "personal:email"), (4, "personal:phone"), (5, "personal:lan-ip"),
                       (6, "personal:machine-ip"), (7, "personal:term")}
    assert not [f for f in scanner.findings if f.path.startswith("tests/")]  # RFC 1918 in tests: allow-listed
    text = "\n".join(f.excerpt for f in scanner.findings)
    for raw in (email, phone, USER, HOST, "192.168.7.23", MACHINE_IP, "Doevilla"):
        assert raw.lower() not in text.lower(), raw
    assert "j******e" + AT + "gmail.com" in text and "192.168.*.*" in text


# ================================================================================================ .gitignore
GITIGNORE = """# comment
*.log
!keep.log
/build/
docs/**/draft.md
secret_dir/
!secret_dir/allowed.txt
**/cache/
foo/*.tmp
\\#literal.txt
trailing.txt
"""


def _ignore_tree(root: Path, token: str) -> None:
    write(root, ".gitignore", GITIGNORE)
    write(root, "sub/.gitignore", "*.txt\n!keep.txt\n")
    for rel in ("a.log", "deep/b.log", "keep.log", "build/x.py", "src/build/y.py", "docs/draft.md",
                "docs/a/b/draft.md", "docs/readme.md", "secret_dir/allowed.txt", "x/cache/y.txt", "foo/a.tmp",
                "foo/b/a.tmp", "#literal.txt", "trailing.txt", "sub/local.txt", "sub/keep.txt", "sub/code.py",
                "Upper.LOG"):
        write(root, rel, f"token {token}\n" if rel.endswith(".log") else "x\n")


KEPT = [".gitignore", "docs/readme.md", "foo/b/a.tmp", "keep.log", "src/build/y.py", "sub/.gitignore",
        "sub/code.py", "sub/keep.txt"]


def test_gitignore_is_honoured(check, tmp_path):
    token = "ghp_" + rand(36)
    _ignore_tree(tmp_path, token)
    assert check.publishable_files(tmp_path, ignore_case=True) == KEPT
    scanner = scan(check, tmp_path)
    # keep.log is committed (re-included) and holds the token; the ignored logs are never read
    assert found(scanner) == {("keep.log", "secret:github-token"), ("keep.log", "file:log")}


@pytest.mark.skipif(GIT is None, reason="git is not installed")
def test_gitignore_matches_git_itself(check, tmp_path):
    _ignore_tree(tmp_path, "nothing")
    subprocess.run([GIT, "init", "-q"], cwd=tmp_path, check=True)  # noqa: S603
    subprocess.run([GIT, "config", "core.ignorecase", "true"], cwd=tmp_path, check=True)  # noqa: S603
    listed = subprocess.run([GIT, "ls-files", "--others", "--exclude-standard"], cwd=tmp_path,  # noqa: S603
                            capture_output=True, text=True, check=True).stdout.split()
    assert sorted(listed) == check.publishable_files(tmp_path, ignore_case=True) == KEPT


def test_glob_and_wildmatch_rules(check):
    g = check.GitIgnore(Path("."), ignore_case=False)
    g.rules[""] = check.parse_gitignore("a/**/b\n**/c\nd/**\n[ab]x\n!keep.d\n", "")
    assert g.ignored("a/b") and g.ignored("a/x/y/b") and not g.ignored("z/a/b")
    assert g.ignored("c") and g.ignored("p/q/c")
    assert g.ignored("d/e/f") and not g.ignored("d", is_dir=True)
    assert g.ignored("ax") and g.ignored("q/bx") and not g.ignored("cx")
    assert check.glob_match("tests/sub/test_x.py", "tests/**") and not check.glob_match("app/x.py", "tests/**")
    assert check.glob_match("docs/models/RUNTIMES.md", "**/*.md")


# ================================================================================================= allow-list
def test_allow_list_lets_documented_fixtures_through_but_never_env_values(check, tmp_path, capsys):
    secret = rand(24)
    fixture = "promo" + AT + "spam-sender.net"
    write(tmp_path, ".gitignore", ".env\n")
    write(tmp_path, ".env", f"API_TOKEN={secret}\n")
    write(tmp_path, "tests/test_mail.py", f'SENDER = "{fixture}"\nTOKEN = "{secret}"\n')
    write(tmp_path, "docs/mail.md", f"Write to {fixture}.\n")
    allow = write(tmp_path, "scripts/publish_allowlist.json", json.dumps({"rules": [
        {"kinds": ["personal:email"], "paths": ["tests/**"], "values": [fixture],
         "reason": "made-up spam sender of a test"},
        {"kinds": ["secret:*"], "paths": ["tests/**"], "reason": "tries to hide every secret in tests"}]}))
    scanner = scan(check, tmp_path, env=[tmp_path / ".env"], allow=allow)
    assert found(scanner) == {("docs/mail.md", "personal:email"), ("tests/test_mail.py", "secret:env-value")}
    allowed = {(f.path, f.kind) for f in scanner.allowed}
    assert ("tests/test_mail.py", "personal:email") in allowed
    assert all(f.allowed_by for f in scanner.allowed)
    # a rule without a reason is refused
    bad = write(tmp_path, "bad.json", json.dumps({"rules": [{"kinds": ["personal:email"]}]}))
    with pytest.raises(ValueError):
        check.load_allowlist(bad)
    code, out = run_main(check, capsys, "--root", str(tmp_path), "--allowlist", str(bad))
    assert code == 2 and "reason" in out


def test_repository_allow_list_is_narrow_and_documented(check):
    rules = check.load_allowlist(ROOT / "scripts" / "publish_allowlist.json")
    assert rules
    for rule in rules:
        assert len(rule.reason) >= 20
        assert not any(k in check.NEVER_ALLOWED for k in rule.kinds)
        if not rule.paths or "**" in rule.paths:  # repository-wide rules name the values they allow
            assert rule.values or rule.value_globs, rule.reason
        if not (rule.values or rule.value_globs or rule.sha256s):  # whole-kind rules only inside tests
            assert rule.paths and all(p.startswith("tests/") for p in rule.paths), rule.reason


# ============================================================================================== file checks
def test_files_that_must_not_be_committed(check, tmp_path, monkeypatch):
    monkeypatch.setattr(check, "WARN_BYTES", 1000)
    monkeypatch.setattr(check, "LIMIT_BYTES", 2000)
    write(tmp_path, ".gitignore", "")
    png_with_metadata = b"\x89PNG\r\n\x1a\n\x00\x00tEXtSource\x00C:" + b"\\Users\\" + USER.encode() + b"\\pic.psd"
    for rel, content in {
        "big.txt": "a" * 1500, "huge.txt": "a" * 2500, "tools/tool.exe": b"MZ\x90\x00" + b"\x00" * 64,
        "bin/runme": b"\x7fELF\x02\x01" + b"\x00" * 64, "models/m.gguf": b"GGUF", "app.db": b"SQLite format 3\x00",
        "server.log": "started\n", "PROMPT.md": "my prompts\n", "data/state.json": "{}\n",
        ".env.local": "X=1\n", "keys/id_rsa": "x\n", "release.zip": b"PK\x03\x04", "blob.dat": b"\x00\x01\x02",
        "img/logo.png": png_with_metadata, "img/ok.png": b"\x89PNG\r\n\x1a\n\x00\x00", "app/x.py": "x = 1\n",
        "docs/media/demo.webm": b"\x1aE\xdf\xa3\x00\x00", "docs/media/mine.webm": b"\x1aE\xdf\xa3" + png_with_metadata,
        ".github/dependabot.yml": "version: 2\n", ".github/workflows/no-dependabot.yml": "name: No Dependabot\n",
    }.items():
        write(tmp_path, rel, content)
    kinds = found(scan(check, tmp_path))
    assert kinds == {
        ("big.txt", "file:large"), ("huge.txt", "file:too-large"), ("tools/tool.exe", "file:executable"),
        ("bin/runme", "file:executable"), ("models/m.gguf", "file:model"), ("app.db", "file:database"),
        ("server.log", "file:log"), ("PROMPT.md", "file:private"), ("data/state.json", "file:runtime-data"),
        (".env.local", "file:secret-file"), ("keys/id_rsa", "file:secret-file"), ("release.zip", "file:archive"),
        ("blob.dat", "file:binary"), ("img/logo.png", "personal:home-path"),
        ("docs/media/mine.webm", "personal:home-path"),  # a demo video may stay, but never with this PC in it
        (".github/dependabot.yml", "file:dependabot")}  # Dependabot is switched off for this project


def test_training_folder_rules(check, tmp_path):
    write(tmp_path, "training/crlf.json", '{"a": 1}\r\n')
    write(tmp_path, "training/broken.json", '{"a": ')
    write(tmp_path, "training/paths.json", json.dumps({"items": [{"file": "C:" + "\\tmp\\x.txt"},
                                                                 {"regex": "\\bword\\s+\\d"}]}, indent=2))
    write(tmp_path, "training/bom.md", "\ufeff# Title\n")
    write(tmp_path, "training/latin.md", "caf\xe9 au lait\n".encode("latin-1"))
    write(tmp_path, "training/good.json", json.dumps({"regex": "\\bok\\b", "url": "https://example.org/a"}) + "\n")
    kinds = found(scan(check, tmp_path))
    assert kinds == {("training/crlf.json", "training:line-endings"), ("training/broken.json", "training:json"),
                     ("training/paths.json", "training:absolute-path"), ("training/bom.md", "training:encoding"),
                     ("training/latin.md", "training:encoding")}
    [path_finding] = [f for f in scan(check, tmp_path).findings if f.kind == "training:absolute-path"]
    assert path_finding.line == 4  # the line of the "file" value in the indented JSON


def test_exit_codes_and_clean_report(check, tmp_path, capsys):
    write(tmp_path, "README.md", "# A clean project\n\nNothing personal here.\n")
    code, out = run_main(check, capsys, "--root", str(tmp_path), "--list")
    assert code == 0 and "OK: nothing to fix" in out and "  README.md" in out
    write(tmp_path, "PROMPT.md", "private\n")
    code, out = run_main(check, capsys, "--root", str(tmp_path))
    assert code == 1 and "PROMPT.md" in out and "file:private" in out
    code, _ = run_main(check, capsys, "--root", str(tmp_path / "missing"))
    assert code == 2


def test_dependabot_stays_switched_off():
    """The user: "make sure Dependabot doesn't run on this project at all" (2026-12-22). No config file switches its
    version updates on, and the workflow that closes its pull requests is there."""
    assert not list((ROOT / ".github").glob("dependabot.y*ml"))
    workflow = (ROOT / ".github" / "workflows" / "no-dependabot.yml").read_text(encoding="utf-8")
    assert "github.actor == 'dependabot[bot]'" in workflow and "gh pr close" in workflow
