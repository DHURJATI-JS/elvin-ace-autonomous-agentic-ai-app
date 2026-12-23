"""Pin the built-in skills shipped with this version of Elvin Ace: writes app/skills/builtin.lock.json.

    .venv\\Scripts\\python.exe scripts\\lock_builtin_skills.py          # rewrite the lock from skills/builtin
    .venv\\Scripts\\python.exe scripts\\lock_builtin_skills.py --check  # exit 1 when the lock is out of date

The app trusts a file in skills/builtin automatically ONLY when its name and SHA-256 are in this lock. A file
dropped into that folder by hand, or an edited built-in, is shown as "tampered" and never loads until the user
reviews it and re-trusts it with the password (Skills page). So after changing a built-in skill on purpose (raise
its version), run this script and ship the new lock with the change. Every file must pass the full integrity check
first: an invalid skill is never pinned.

Every built-in skill also needs a README.md in its own folder (skills/builtin/<name>/README.md, the template is in
docs/SKILL_CURATION_GUIDE.md). It is not part of the lock, but a skill without a valid one is not pinned. The version
number and the "Routing" section in it are written here from the skill file; describe changed behaviour yourself.

Last, every built-in skill is written to skills/standalone/<name>/ as a folder that works on its own (to upload to
GitHub by itself, or into another Elvin Ace): `--check` also fails when one of them is out of date.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

LOCK = ROOT / "app" / "skills" / "builtin.lock.json"
BUILTIN = ROOT / "skills" / "builtin"
STANDALONE = ROOT / "skills" / "standalone"
INDEX = """# Elvin Ace skills, each on its own

Every built-in skill of Elvin Ace as a folder that works by itself. Publish one as its own GitHub repository, or install
it in another Elvin Ace: zip the folder (or use GitHub's **Code → Download ZIP**) and choose **Upload skill** on the
Skills page. These folders are written by `scripts/lock_builtin_skills.py`: change the skill in `skills/builtin/`,
never here. How a skill states which Elvin Ace it needs: `docs/SKILL_CURATION_GUIDE.md`, "Versions".

| Skill | Version | Needs Elvin Ace | What it does |
|---|---|---|---|
"""


def build(*, write: bool) -> dict[str, dict[str, str]]:
    import app.main  # noqa: F401 - builds the app: autoload registers every tool the skills' checks look up
    from app.skills import integrity, readme

    skills: dict[str, dict[str, str]] = {}
    failed = []
    for path in readme.skill_files(BUILTIN):
        report = integrity.verify(path.read_bytes(), filename=path.name, builtin=True)
        if not report.ok:
            failed.append(f"{path.name}: " + "; ".join(f"{c.label}: {c.detail}" for c in report.errors())[:300])
            continue
        doc = readme.readme_path(path)
        if not doc.is_file():
            failed.append(f"{path.stem}/{readme.README_NAME} is missing (every skill ships one)")
            continue
        text = doc.read_text(encoding="utf-8")
        synced = readme.sync_routing(readme.sync_needs(readme.sync_version(text, str(report.manifest["version"])),
                                                       str(report.manifest["compatibility"]["min_app_version"])),
                                     report.manifest)
        if write and synced != text:
            doc.write_text(synced, encoding="utf-8", newline="\n")
            print(f"{path.stem}/{readme.README_NAME}: version {report.manifest['version']} and routing written")
        wrong = readme.problems(synced if write else text, report.manifest)
        if wrong:
            failed.append(f"{path.stem}/{readme.README_NAME}: " + "; ".join(wrong)[:400])
            continue
        skills[path.stem[:64]] = {"version": str(report.manifest["version"]), "sha256": report.checksum}
    if failed:
        sys.exit("Not pinned - fix these built-in skills first:\n  " + "\n  ".join(failed))
    return skills


def standalone(*, write: bool) -> list[str]:
    """skills/standalone/<name>/ for every built-in skill (written, or only compared). The names that were out of
    date; folders of skills that are gone are removed."""
    sys.path.insert(0, str(ROOT / "scripts"))
    from export_skill import package

    from app.skills import readme
    from app.skills.package import folder_matches, write_folder

    stale, rows, names = [], [], set()
    for path in readme.skill_files(BUILTIN):
        pkg = package(path)
        names.add(pkg.name)
        folder = STANDALONE / pkg.name
        if not folder_matches(pkg, folder):
            stale.append(pkg.name)
            if write:
                write_folder(pkg, folder)
        doc = json.loads(pkg.files["skill.json"])
        rows.append(f"| [{pkg.title}]({pkg.name}/) | {pkg.version} | {doc['requires']['min_app_version']} | "
                    f"{doc['description']} |")
    if STANDALONE.is_dir():
        for folder in sorted(p for p in STANDALONE.iterdir() if p.is_dir() and p.name not in names):
            if (folder / "skill.json").is_file():
                stale.append(folder.name)
                if write:
                    import shutil

                    shutil.rmtree(folder)
    index = INDEX + "\n".join(rows) + "\n"
    current = (STANDALONE / "README.md").read_text(encoding="utf-8") if (STANDALONE / "README.md").is_file() else ""
    if current != index:
        stale.append("README.md")
        if write:
            STANDALONE.mkdir(exist_ok=True)
            (STANDALONE / "README.md").write_text(index, encoding="utf-8", newline="\n")
    return stale


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="only compare; exit 1 when the lock is out of date")
    args = parser.parse_args()
    skills = build(write=not args.check)
    current = {}
    if LOCK.is_file():
        current = json.loads(LOCK.read_text(encoding="utf-8")).get("skills") or {}
    if args.check:
        if current != skills:
            changed = sorted(set(current) ^ set(skills) | {k for k in skills if current.get(k) != skills[k]})
            sys.exit(f"builtin.lock.json is out of date for: {', '.join(changed)} - run scripts/lock_builtin_skills.py")
        print(f"builtin.lock.json is up to date ({len(skills)} skills).")
        stale = standalone(write=False)
        if stale:
            sys.exit(f"skills/standalone is out of date for: {', '.join(stale)} - run scripts/lock_builtin_skills.py")
        print("skills/standalone is up to date.")
        return
    doc = {"_comment": "Built-in skills shipped with this app version (name -> version + SHA-256). Generated by "
                       "scripts/lock_builtin_skills.py - do not edit by hand.",
           "skills": skills}
    LOCK.write_text(json.dumps(doc, indent=2, sort_keys=False) + "\n", encoding="utf-8", newline="\n")
    print(f"Pinned {len(skills)} built-in skills in {LOCK.relative_to(ROOT)}.")
    stale = standalone(write=True)
    print(f"skills/standalone: {len(stale)} folder(s) written." if stale else "skills/standalone is up to date.")


if __name__ == "__main__":
    main()
