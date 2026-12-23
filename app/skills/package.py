"""Standalone skill packages: one skill as a self-contained folder (or zip) that works outside this app, e.g. as its own
GitHub repository, and the way back in through the Skills page.

A package holds::

    <name>/<name>.md        the skill file (the JSON manifest + its document)
    <name>/README.md        what it does, its inputs, approvals, limits and how to install it
    <name>/skill.json       machine-readable: name, version, description, tools, features, minimum app version, SHA-256
    <name>/.gitattributes   keeps LF line endings, so the SHA-256 still matches after a git clone on Windows
    <name>/LICENSE          only for skills shipped with Elvin Ace (its MIT licence)

* A **custom** skill is exported byte for byte. A **built-in** one is exported as its declarative version
  (:func:`standalone`): the built-in flags and the Python handler only exist inside the app, and every step that can
  need an approval asks each time, as the rules for custom skills demand.
* :func:`read_zip` reads an uploaded zip in memory (a package, or GitHub's "Download ZIP" of one): nothing is
  extracted to disk, sizes are capped and everything but the skill file, its README and skill.json is ignored.
* :func:`check_package` compares the skill file with the SHA-256 in skill.json. The skill then goes through the same
  pipeline as every upload (app/skills/loader.py).
"""

from __future__ import annotations

import copy
import io
import json
import textwrap
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import regex

from app.core.config import BASE_DIR
from app.services.code import secrets_scan
from app.skills import integrity, readme
from app.skills import schema as S
from app.skills.integrity import Check

__all__ = ["FORMAT", "MANIFEST_NAME", "MAX_ZIP_BYTES", "Incoming", "Package", "PackageError", "build", "check_package",
           "privacy_notes", "read_zip", "standalone"]

FORMAT = "elvin-ace-skill/1"
MANIFEST_NAME = "skill.json"
GITATTRIBUTES = ("# Keep LF line endings: the SHA-256 in skill.json is checked when the skill is installed.\n"
                 "* text eol=lf\n")
MAX_ZIP_BYTES = 4 * 1024 * 1024  # a package is far smaller; GitHub's "Download ZIP" may add pictures
MAX_ZIP_ENTRIES = 500
MAX_JSON_BYTES = 64 * 1024
_ZIP_TIME = (2020, 1, 1, 0, 0, 0)  # fixed: exporting the same skill twice gives the same zip
_SHA = regex.compile(r"^[0-9a-f]{64}$")

INSTALL = """## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.
"""
ABOUT = "## About this copy"


class PackageError(ValueError):
    """The package cannot be used; the message is safe to show."""


@dataclass
class Package:
    name: str
    version: str
    title: str
    files: dict[str, bytes]  # file name -> content, in display order
    notes: list[str] = field(default_factory=list)  # things to review before publishing

    @property
    def sha256(self) -> str:
        return integrity.sha256(self.files[f"{self.name}.md"])

    @property
    def zip_name(self) -> str:
        return f"{self.name}-{self.version}.zip"

    def to_zip(self) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for filename, data in self.files.items():
                info = zipfile.ZipInfo(f"{self.name}/{filename}", _ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                zf.writestr(info, data)
        return buf.getvalue()

    def info(self) -> dict[str, Any]:
        return {"name": self.name, "version": self.version, "title": self.title, "zip": self.zip_name,
                "sha256": self.sha256, "notes": self.notes,
                "files": [{"name": n, "size": len(d), "sha256": integrity.sha256(d)} for n, d in self.files.items()]}


@dataclass
class Incoming:
    """The parts of an uploaded package."""

    filename: str
    skill: bytes
    readme: bytes | None = None
    manifest: bytes | None = None  # skill.json


# --------------------------------------------------------------------------- export
def _about_copy(manifest: dict[str, Any]) -> str:
    """What differs in the exported copy of a built-in skill."""
    text = ("Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an "
            "Elvin Ace that does not have it, such as an older version. The copy runs the steps listed in "
            f"`{manifest['name']}.md`. ")
    if manifest.get("handler"):
        text += ("The version inside the app also has program code, so some of the behaviour described above is "
                 "simpler here. ")
    text += "Steps that can need your approval ask every time."
    return f"{ABOUT}\n\n{textwrap.fill(text, 118, break_long_words=False, break_on_hyphens=False)}\n"


def standalone(manifest: dict[str, Any]) -> dict[str, Any]:
    """The declarative version of a built-in skill: no built-in flags, no Python handler, no ``routing`` (its fields are
    for built-in skills; a copy is found by its trigger phrases) and a confirmation on every step whose tool can need an
    approval (custom skills may not rely on the tools' per-call rules)."""
    out = copy.deepcopy(manifest)
    out["builtin"] = out["permanent"] = False
    out.pop("handler", None)
    out.pop("routing", None)
    risky = [t for t in out["tools"] if integrity.risky_tool(t, builtin=False)]
    for step in out["procedure"]:
        if step["tool"] in risky:
            step["confirm"] = True
    safety = out["safety"]
    safety["confirm_actions"] = [*safety["confirm_actions"], *(t for t in risky if t not in safety["confirm_actions"])]
    if risky and safety["risk"] == "low":
        safety["risk"] = "medium"
    return out


def privacy_notes(*texts: str) -> list[str]:
    """What looks like personal data in a skill somebody is about to publish (it is never changed, only reported)."""
    import getpass
    import platform

    from app.services.training_data import Scrubber

    scrub = Scrubber(username=getpass.getuser(), hostname=platform.node())
    labels = {"[email]": "an e-mail address", "[phone]": "a phone number", "[ip]": "an IP address",
              "[path]": "a path on this PC", "[user]": "your Windows user name", "[host]": "this PC's name",
              "[secret]": "something that looks like a password or key"}
    found = []
    for text in texts:
        cleaned = scrub(text)
        found += [label for mark, label in labels.items() if cleaned.count(mark) > text.count(mark)]
    return [f"It seems to contain {label}: check it before you publish." for label in dict.fromkeys(found)]


def build(data: bytes, readme_text: str) -> Package:
    """The package of one skill (the bytes of its verified skill file + its README). Raises PackageError when it holds
    a secret."""
    text = data.decode("utf-8")
    json_text, body = S.split_front_matter(text)
    manifest = json.loads(json_text)
    name, builtin = manifest["name"], bool(manifest.get("builtin"))
    origin = None
    sections = [INSTALL.format(name=name)]
    if builtin:
        origin = {"builtin": True, "sha256": integrity.sha256(data)}
        sections.append(_about_copy(manifest))
        manifest = standalone(manifest)
        # the copy has no routing: it needs only what its own steps use, so an older Elvin Ace takes it too
        needed = S.needed_version(manifest)
        manifest["compatibility"]["min_app_version"] = needed[0] if needed else S.FIRST_RELEASE
        data = S.render_skill_markdown(manifest, body).encode("utf-8")
        readme_text = readme.sync_needs(readme_text, manifest["compatibility"]["min_app_version"])
    document = readme_text.rstrip()
    unnamed = [t for t in manifest["safety"]["confirm_actions"]
               if f"`{t}`" not in readme.section(document, "What needs approval")]
    if unnamed and builtin:
        head, mark, tail = document.partition("\n## Limits and safety")
        document = (f"{head.rstrip()}\n\nIn this copy these steps ask every time: "
                    f"{', '.join(f'`{t}`' for t in unnamed)}.\n{mark}{tail}")
    for block in sections:
        heading = block.split("\n", 1)[0]
        if heading not in document:
            document += "\n\n" + block.rstrip()
    readme_bytes = (document + "\n").encode("utf-8")
    leaks = secrets_scan.scan_text(data.decode("utf-8") + "\n" + document, max_findings=3)
    if leaks:
        raise PackageError(f"'{name}' is not exported: it contains a secret ({leaks[0]['title']}). Remove it from the "
                           "skill first.")
    compat = manifest["compatibility"]
    doc: dict[str, Any] = {
        "format": FORMAT, "name": name, "version": manifest["version"], "title": manifest["title"],
        "description": manifest["summary"], "category": manifest["category"], "author": manifest["author"],
        "requires": {"min_app_version": compat["min_app_version"], "platforms": compat["platforms"],
                     "features": compat["requires_features"], "tools": manifest["tools"]},
        "files": {"skill": f"{name}.md", "readme": readme.README_NAME},
        "sha256": {f"{name}.md": integrity.sha256(data), readme.README_NAME: integrity.sha256(readme_bytes)}}
    if origin:
        doc["origin"] = origin
    files = {f"{name}.md": data, readme.README_NAME: readme_bytes,
             MANIFEST_NAME: (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
             ".gitattributes": GITATTRIBUTES.encode("utf-8")}
    licence = BASE_DIR / "LICENSE"
    if builtin and licence.is_file():  # the app's own work is MIT: its notice travels with every copy
        files["LICENSE"] = licence.read_bytes().replace(b"\r\n", b"\n")
    notes = [] if builtin else privacy_notes(data.decode("utf-8"), document)
    return Package(name, manifest["version"], manifest["title"], files, notes)


#: Every skill has a folder of its own, ready to publish (the user, 2026-12-22): the built-in ones in skills/standalone
#: (scripts/lock_builtin_skills.py writes them), a custom one in skills/custom/_standalone (written when it is
#: installed). The app never loads a skill from a sub-folder, and no skill name starts with "_".
CUSTOM_STANDALONE = "_standalone"
PACKAGE_FILES = frozenset({readme.README_NAME, MANIFEST_NAME, ".gitattributes", "LICENSE"})


def write_folder(pkg: Package, folder: Path) -> bool:
    """The package's files in ``folder``; a package file it no longer has (a LICENSE) goes, anything else there stays
    (a .git folder, a CHANGELOG). True when a file changed."""
    folder.mkdir(parents=True, exist_ok=True)
    changed = False
    for filename, data in pkg.files.items():
        target = folder / filename
        if not target.is_file() or target.read_bytes() != data:
            target.write_bytes(data)
            changed = True
    for stale in PACKAGE_FILES - set(pkg.files):
        if (folder / stale).is_file():
            (folder / stale).unlink()
            changed = True
    return changed


def folder_matches(pkg: Package, folder: Path) -> bool:
    """Does ``folder`` hold exactly this package's files?"""
    if not folder.is_dir():
        return False
    held = {p.name for p in folder.iterdir() if p.is_file() and (p.name in PACKAGE_FILES or p.suffix == ".md")}
    return held == set(pkg.files) and all((folder / n).read_bytes() == d for n, d in pkg.files.items())


# --------------------------------------------------------------------------- import
def _parts(name: str) -> tuple[str, ...]:
    path = PurePosixPath(name.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts or ":" in name:
        raise PackageError("the zip holds an unsafe file path")
    return path.parts


def read_zip(data: bytes) -> Incoming:
    """The skill inside an uploaded zip: a package of :func:`build`, its folder zipped by hand, or the zip GitHub makes
    of such a repository. Raises PackageError with a plain explanation."""
    if len(data) > MAX_ZIP_BYTES:
        raise PackageError(f"the zip is larger than {MAX_ZIP_BYTES // (1024 * 1024)} MB")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        entries = [i for i in zf.infolist() if not i.is_dir()]
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        raise PackageError("the file is not a readable zip") from exc
    with zf:
        if len(entries) > MAX_ZIP_ENTRIES:
            raise PackageError(f"the zip holds more than {MAX_ZIP_ENTRIES} files: upload one skill at a time")
        files = {_parts(i.filename): i for i in entries}

        def read(info: zipfile.ZipInfo, cap: int) -> bytes:
            if info.flag_bits & 0x1:
                raise PackageError("the zip is password-protected")
            try:
                with zf.open(info) as fh:
                    content = fh.read(cap + 1)  # never trust the size in the header
            except (zipfile.BadZipFile, OSError, NotImplementedError, RuntimeError, EOFError) as exc:
                raise PackageError(f"'{info.filename}' in the zip cannot be read") from exc
            return content

        skills = {}
        for parts, info in files.items():
            if not parts[-1].lower().endswith(".md") or readme.is_readme(parts[-1]) or "__MACOSX" in parts:
                continue
            content = read(info, S.MAX_FILE_BYTES)
            if content.lstrip(b"\xef\xbb\xbf").startswith(b"---json"):
                skills[parts] = content
        if not skills:
            raise PackageError("the zip holds no skill file (<skill-name>.md starting with a '---json' line)")
        if len(skills) > 1:
            names = ", ".join(sorted(p[-1] for p in skills)[:6])
            raise PackageError(f"the zip holds {len(skills)} skills ({names}): upload one skill at a time")
        (parts, skill), = skills.items()
        folder, stem = parts[:-1], parts[-1][:-3]
        readme_info = next((i for p, i in files.items() if readme.is_readme(p[-1])
                            and p[:-1] in (folder, (*folder, stem))), None)
        manifest_info = files.get((*folder, MANIFEST_NAME))
        return Incoming(parts[-1], skill, read(readme_info, readme.max_bytes()) if readme_info else None,
                        read(manifest_info, MAX_JSON_BYTES) if manifest_info else None)


def check_package(incoming: Incoming) -> tuple[bytes, Check]:
    """Compare the skill file with the SHA-256 in its skill.json. Returns the skill's bytes (with the LF line endings
    it was exported with, when a Windows git clone turned them into CRLF) and the check for the report."""
    label = "Files match the package manifest (skill.json)"
    data = incoming.skill
    raw = incoming.manifest
    if raw is None:
        return data, Check("package", label, True, severity="info", detail="no skill.json - not a package")
    try:
        if len(raw) > MAX_JSON_BYTES:
            raise ValueError("it is too large")
        doc = json.loads(raw.decode("utf-8-sig"))
        hashes = doc["sha256"] if isinstance(doc, dict) else {}
        if not isinstance(doc, dict) or doc.get("format") != FORMAT or not isinstance(hashes, dict):
            raise ValueError(f"its format is not '{FORMAT}'")
        wanted = str(hashes.get(incoming.filename) or "")
        if not _SHA.match(wanted):
            raise ValueError(f"it has no SHA-256 for {incoming.filename}")
    except (ValueError, KeyError, UnicodeDecodeError) as exc:
        return data, Check("package", label, False, detail=f"skill.json cannot be used: {exc}"[:300])
    for candidate in (data, data.replace(b"\r\n", b"\n")):
        if integrity.sha256(candidate) == wanted:
            return candidate, Check("package", label, True, detail=f"SHA-256 {wanted[:12]}… matches")
    return data, Check("package", label, False, detail=(
        f"{incoming.filename} was changed after the package was made: its SHA-256 is not the one in skill.json. "
        "Download it again, or export it again if you changed it on purpose."))
