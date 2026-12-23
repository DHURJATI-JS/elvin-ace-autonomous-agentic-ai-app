"""Standalone skill packages: every built-in skill and a custom one is exported, then installed through the normal
pipeline of another (empty) Elvin Ace; the SHA-256 of skill.json is enforced; zips from GitHub work and hostile ones are
refused; missing tools and features are named; a fresh clone of this repository keeps the built-in skills' hashes."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_skills_support.py

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import zipfile

import pytest

from tests.conftest import api_headers
from tests.test_skills_support import (  # noqa: F401  (fixtures)
    BUILTIN_SRC,
    ROOT,
    clamav,
    copy_builtin,
    manifest,
    run,
    skill_bytes,
    skills_dir,
)

NAMES = sorted(p.stem for p in BUILTIN_SRC.glob("*.md"))


def _package(name: str):
    from app.skills import package

    return package.build((BUILTIN_SRC / f"{name}.md").read_bytes(),
                         (BUILTIN_SRC / name / "README.md").read_text(encoding="utf-8"))


def _custom():
    from app.skills import package, readme

    return package.build(skill_bytes(), readme.render(manifest()))


def _upload(client, filename: str, data: bytes, **parts: bytes):
    files = {"file": (filename, data, "application/octet-stream")}
    names = {"readme": "README.md", "package": "skill.json"}
    files.update({k: (names[k], v, "application/octet-stream") for k, v in parts.items()})
    return client.post("/api/skills/upload", files=files, headers=api_headers(client))


def _errors(response) -> dict[str, str]:
    return {c["id"]: c["detail"] for c in response.json()["report"]["checks"]
            if not c["ok"] and c["severity"] == "error"}


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


# ------------------------------------------------------------------------------------------------ export -> import
@pytest.mark.parametrize("name", NAMES)
def test_every_builtin_exports_and_installs_in_an_elvin_ace_without_it(auth_client, skills_dir, clamav, name):
    from app.skills import registry

    pkg = _package(name)
    assert set(pkg.files) == {f"{name}.md", "README.md", "skill.json", ".gitattributes", "LICENSE"}
    doc = json.loads(pkg.files["skill.json"])
    assert doc["name"] == name and doc["version"] and doc["description"]
    assert isinstance(doc["requires"]["tools"], list)  # empty for a skill that only guides the answer
    assert doc["requires"]["min_app_version"] and isinstance(doc["requires"]["features"], list)
    assert doc["sha256"][f"{name}.md"] == hashlib.sha256(pkg.files[f"{name}.md"]).hexdigest()
    assert doc["origin"]["sha256"] == hashlib.sha256((BUILTIN_SRC / f"{name}.md").read_bytes()).hexdigest()
    assert b"## Install" in pkg.files["README.md"] and b"\r" not in pkg.files["README.md"]
    r = _upload(auth_client, pkg.zip_name, pkg.to_zip())
    assert r.status_code == 200, r.text
    assert r.json()["skill"]["status"] == "loaded" and r.json()["skill"]["source"] == "upload"
    assert (skills_dir / "custom" / f"{name}.md").read_bytes() == pkg.files[f"{name}.md"]
    assert (skills_dir / "custom" / name / "README.md").read_bytes() == pkg.files["README.md"]
    assert registry.get_loaded(name).handler is None  # the declarative copy never runs the app's Python handler
    checks = {c["id"]: c for c in r.json()["report"]["checks"]}
    assert checks["package"]["ok"] and checks["readme"]["ok"] and checks["readme_clamav"]["ok"]


def test_the_exported_readme_has_no_links_into_this_repository():
    import re

    for name in NAMES:
        text = _package(name).files["README.md"].decode("utf-8")
        for target in re.findall(r"\]\(([^)]+)\)", text):
            assert target.startswith(("https://", "#")), (name, target)


def test_custom_skill_export_is_byte_for_byte_and_round_trips(auth_client, skills_dir, clamav):
    from app.skills import loader

    run(loader.install(skill_bytes(), filename="topic-brief.md", source="upload"))
    info = auth_client.get("/api/skills/topic-brief/package", headers=api_headers(auth_client)).json()
    assert info["sha256"] == hashlib.sha256(skill_bytes()).hexdigest() and info["zip"] == "topic-brief-1.0.0.zip"
    r = auth_client.get("/api/skills/topic-brief/export", headers=api_headers(auth_client))
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert 'filename="topic-brief-1.0.0.zip"' in r.headers["content-disposition"]
    assert r.content == auth_client.get("/api/skills/topic-brief/export", headers=api_headers(auth_client)).content
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    assert set(files) == {f"topic-brief/{n}" for n in ("topic-brief.md", "README.md", "skill.json", ".gitattributes")}
    assert files["topic-brief/topic-brief.md"] == skill_bytes()
    run(loader.delete_custom("topic-brief"))
    again = _upload(auth_client, "topic-brief-1.0.0.zip", r.content)
    assert again.status_code == 200, again.text
    # ... and the files of the folder, sent one by one
    run(loader.delete_custom("topic-brief"))
    again = _upload(auth_client, "topic-brief.md", files["topic-brief/topic-brief.md"],
                    readme=files["topic-brief/README.md"], package=files["topic-brief/skill.json"])
    assert again.status_code == 200, again.text
    assert auth_client.get("/api/skills/nope-skill/export", headers=api_headers(auth_client)).status_code == 404


def test_the_export_script_writes_one_folder_per_skill(tmp_path, capsys):
    from scripts import export_skill

    assert export_skill.main(["web-navigator", "--out", str(tmp_path), "--zip"]) == 0
    folder = tmp_path / "web-navigator"
    assert {p.name for p in folder.iterdir()} == {"web-navigator.md", "README.md", "skill.json", ".gitattributes",
                                                  "LICENSE"}
    assert len(list(tmp_path.glob("web-navigator-*.zip"))) == 1
    assert export_skill.main(["no-such-skill", "--out", str(tmp_path)]) == 1
    assert "no such skill" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        export_skill.main(["web-navigator", "--out", str(ROOT / "skills" / "custom" / "x")])


# ------------------------------------------------------------------------------------------------ skill.json
def test_a_skill_file_changed_after_the_export_is_refused(auth_client, skills_dir, clamav):
    pkg = _custom()
    files = dict(pkg.files)
    files["topic-brief.md"] = files["topic-brief.md"].replace(b"short, friendly brief", b"long, boring brief")
    r = _upload(auth_client, "topic-brief.zip", _zip({f"topic-brief/{n}": d for n, d in files.items()}))
    assert r.status_code == 422 and "changed after the package was made" in _errors(r)["package"]
    assert not (skills_dir / "custom" / "topic-brief.md").exists()
    broken = {**pkg.files, "skill.json": b"{}"}
    r = _upload(auth_client, "topic-brief.zip", _zip({f"topic-brief/{n}": d for n, d in broken.items()}))
    assert r.status_code == 422 and "cannot be used" in _errors(r)["package"]


def test_a_windows_clone_with_crlf_still_installs_the_exported_bytes(auth_client, skills_dir, clamav):
    pkg = _custom()
    files = {n: d.replace(b"\n", b"\r\n") for n, d in pkg.files.items()}
    r = _upload(auth_client, "topic-brief.zip", _zip(files))
    assert r.status_code == 200, r.text
    assert (skills_dir / "custom" / "topic-brief.md").read_bytes() == skill_bytes()


# ------------------------------------------------------------------------------------------------ zips
def test_github_download_zip_is_accepted_and_other_files_are_ignored(auth_client, skills_dir, clamav):
    pkg = _custom()
    extra = {"setup.exe": b"MZ", ".github/workflows/ci.yml": b"on: push", "docs/notes.md": b"# Notes"}
    files = {f"my-repo-main/{n}": d for n, d in {**pkg.files, **extra}.items()}
    r = _upload(auth_client, "my-repo-main.zip", _zip(files))
    assert r.status_code == 200, r.text
    stored = {p.relative_to(skills_dir).as_posix() for p in (skills_dir / "custom").rglob("*") if p.is_file()}
    assert {p for p in stored if "/_standalone/" not in p} == {"custom/topic-brief.md", "custom/topic-brief/README.md"}
    assert {p.rsplit("/", 1)[1] for p in stored if "/_standalone/topic-brief/" in p} == {
        "topic-brief.md", "README.md", "skill.json", ".gitattributes"}  # its ready-to-publish folder, nothing else


@pytest.mark.parametrize("files,reason", [
    ({"../topic-brief.md": skill_bytes()}, "unsafe file path"),
    ({"C:/topic-brief.md": skill_bytes()}, "unsafe file path"),
    ({"README.md": b"# Nothing here"}, "no skill file"),
    ({"a/topic-brief.md": skill_bytes(), "b/other.md": skill_bytes()}, "one skill at a time"),
])
def test_unusable_zips_are_refused_with_a_reason(auth_client, skills_dir, clamav, files, reason):
    r = _upload(auth_client, "x.zip", _zip(files))
    assert r.status_code == 400 and reason in r.json()["detail"]
    assert not list((skills_dir / "custom").iterdir()) and not clamav.scanned
    assert _upload(auth_client, "x.zip", b"not a zip").status_code == 400


def test_a_zip_bomb_is_never_unpacked(auth_client, skills_dir, clamav):
    from app.skills.schema import MAX_FILE_BYTES

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("topic-brief.md", b"---json" + b" " * (50 * 1024 * 1024))
    r = _upload(auth_client, "bomb.zip", buf.getvalue())
    assert r.status_code == 422 and "size" in _errors(r)
    assert all(size <= MAX_FILE_BYTES + 1 for size in clamav.scanned)


# ------------------------------------------------------------------------------------------------ what is missing
def test_a_missing_tool_is_named(auth_client, skills_dir, clamav):
    m = manifest(tools=["knowledge.search", "answer.compose", "hologram.project"])
    r = _upload(auth_client, "topic-brief.md", skill_bytes(m))
    assert r.status_code == 422
    assert "hologram.project" in _errors(r)["tools_exist"] and "does not have them" in _errors(r)["tools_exist"]


def test_a_missing_feature_is_a_clear_warning(auth_client, skills_dir, clamav):
    m = manifest(compatibility={"min_app_version": "1.0.0", "requires_features": ["image"], "platforms": ["any"]})
    r = _upload(auth_client, "topic-brief.md", skill_bytes(m))  # image generation is off in the tests
    assert r.status_code == 200, r.text
    check = next(c for c in r.json()["report"]["checks"] if c["id"] == "features")
    assert not check["ok"] and check["severity"] == "warn" and "image" in check["detail"]


def test_secrets_are_never_exported_and_personal_data_is_pointed_out():
    from app.skills import package, readme

    m = manifest()
    m["examples"][0]["prompt"] = "Brief jordan" + "@" + "mailbox.io on phishing"  # split: not a real address to find
    pkg = package.build(skill_bytes(m), readme.render(m))
    assert any("e-mail address" in n for n in pkg.notes)
    m["examples"][0]["prompt"] = "Use ghp_" + "a1B2" * 10
    with pytest.raises(package.PackageError, match="secret"):
        package.build(skill_bytes(m), readme.render(manifest()))


# ------------------------------------------------------------------------------------------------ a fresh clone
def test_gitattributes_keeps_lf_for_everything_the_lock_pins():
    rules = [line.split() for line in (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.startswith("#")]
    assert ["skills/**", "text", "eol=lf"] in rules
    assert ["app/skills/builtin.lock.json", "text", "eol=lf"] in rules
    for path in [*BUILTIN_SRC.glob("*.md"), *BUILTIN_SRC.glob("*/README.md"),
                 ROOT / "app" / "skills" / "builtin.lock.json"]:
        assert b"\r" not in path.read_bytes(), f"{path.name} has CRLF line endings"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_a_fresh_windows_clone_keeps_every_builtin_hash(tmp_path):
    """Commit the skills and clone them the way Git for Windows does (core.autocrlf=true): the hashes must hold."""
    source, clone = tmp_path / "source", tmp_path / "clone"
    shutil.copytree(BUILTIN_SRC, source / "skills" / "builtin")
    (source / "app" / "skills").mkdir(parents=True)
    shutil.copyfile(ROOT / "app" / "skills" / "builtin.lock.json", source / "app" / "skills" / "builtin.lock.json")
    shutil.copyfile(ROOT / ".gitattributes", source / ".gitattributes")

    def git(*args: str) -> None:
        subprocess.run([shutil.which("git"), "-c", "core.autocrlf=true", "-c", "user.name=test",  # noqa: S603
                        "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false", *args],
                       check=True, capture_output=True, timeout=60)

    git("init", "-q", str(source))
    git("-C", str(source), "add", "-A")
    git("-C", str(source), "commit", "-q", "-m", "skills")
    git("clone", "-q", "-c", "core.autocrlf=true", str(source), str(clone))
    lock = json.loads((clone / "app" / "skills" / "builtin.lock.json").read_text(encoding="utf-8"))["skills"]
    files = {p.stem: hashlib.sha256(p.read_bytes()).hexdigest() for p in (clone / "skills" / "builtin").glob("*.md")}
    assert {k: v["sha256"] for k, v in lock.items()} == files and len(files) == len(NAMES)
    assert all((clone / "skills" / "builtin" / n / "README.md").is_file() for n in NAMES)
