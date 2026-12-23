r"""Export skills as standalone packages: one folder per skill that works outside this project, e.g. as its own GitHub
repository (docs/SKILL_CURATION_GUIDE.md, "Publish a skill on its own").

    .venv\Scripts\python.exe scripts\export_skill.py web-navigator --out C:\exports     # one skill
    .venv\Scripts\python.exe scripts\export_skill.py my-skill other-skill --out exports --zip
    .venv\Scripts\python.exe scripts\export_skill.py --all --out exports             # every built-in and custom one
    .venv\Scripts\python.exe scripts\export_skill.py --builtin --out skills\standalone   # what the lock script does
    .venv\Scripts\python.exe scripts\export_skill.py drafts\my-skill\my-skill.md --out exports   # check a draft

Each folder holds <name>.md (the skill), README.md, skill.json (name, version, description, tools, features, minimum app
version and SHA-256), .gitattributes and, for skills shipped with Elvin Ace, the LICENSE. Somebody else installs it on
their Skills page ("Upload skill"): the zip, or the files of the folder.

It reads only the files in skills/ (no database, no network) and checks every skill first: a built-in must match
app/skills/builtin.lock.json, a custom one must pass the same checks as an upload. A skill that holds a secret is
refused, and anything that looks like personal data is reported so you can review it before publishing. Files already in
the target folder are only overwritten when they belong to the package (a .git folder next to them stays).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SKILLS = ROOT / "skills"
LOCK = ROOT / "app" / "skills" / "builtin.lock.json"
#: The built-in skills as folders of their own, in the repository (scripts/lock_builtin_skills.py keeps them current)
STANDALONE = SKILLS / "standalone"


def find(name: str) -> Path | None:
    return next((p for p in (SKILLS / "builtin" / f"{name}.md", SKILLS / "custom" / f"{name}.md") if p.is_file()), None)


def package(path: Path):
    """The checked package of one skill file. Raises ValueError with the reason when it may not be exported."""
    from app.skills import integrity, readme
    from app.skills import package as packages

    data = path.read_bytes()
    builtin = path.parent.name == "builtin"
    if builtin:
        pinned = json.loads(LOCK.read_text(encoding="utf-8"))["skills"].get(path.stem, {}).get("sha256")
        if integrity.sha256(data) != pinned:
            raise ValueError("it is not the version pinned in app/skills/builtin.lock.json (run "
                             "scripts/lock_builtin_skills.py after changing a built-in skill)")
    report = integrity.verify(data, filename=path.name, builtin=builtin)
    if not report.ok:
        raise ValueError("; ".join(f"{c.label}: {c.detail}" for c in report.errors())[:500])
    places = [readme.readme_path(path)] + ([] if SKILLS in path.resolve().parents else [path.with_name("README.md")])
    doc = next((p for p in places if p.is_file()), None)
    text = doc.read_text(encoding="utf-8") if doc else readme.render(report.manifest)
    broken = readme.problems(text, report.manifest)
    if broken:
        raise ValueError(f"{path.stem}/{readme.README_NAME}: " + "; ".join(broken)[:500])
    return packages.build(data, text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("names", nargs="*", metavar="name", help="skill name(s), e.g. web-navigator, or the path of "
                                                                 "a draft (.md)")
    parser.add_argument("--all", action="store_true", help="every built-in and custom skill")
    parser.add_argument("--builtin", action="store_true", help="every built-in skill")
    parser.add_argument("--out", required=True, type=Path, help="folder that receives one sub-folder per skill")
    parser.add_argument("--zip", action="store_true", help="also write <name>-<version>.zip next to each folder")
    args = parser.parse_args(argv)
    if sum(map(bool, (args.names, args.all, args.builtin))) != 1:
        parser.error("give one or more skill names, --all or --builtin")
    out = args.out.resolve()
    if (out == SKILLS or SKILLS in out.parents) and out != STANDALONE:
        parser.error("choose a folder outside skills/ (or skills/standalone): the app would take the exported files "
                     "for its own skills")
    logging.disable(logging.INFO)
    import app.main  # noqa: F401 - builds the app: autoload registers every tool the skills' checks look up
    from app.skills import readme
    from app.skills.package import PackageError, write_folder

    if args.all or args.builtin:
        paths = [*readme.skill_files(SKILLS / "builtin"), *(readme.skill_files(SKILLS / "custom") if args.all else ())]
    else:
        paths = [find(n) or Path(n) for n in args.names]
    failed = 0
    for path in paths:
        try:
            if not path.is_file():
                raise ValueError("there is no such skill in skills/builtin or skills/custom")
            pkg = package(path)
        except (ValueError, PackageError) as exc:
            print(f"FAILED  {path.stem}: {exc}")
            failed += 1
            continue
        folder = out / pkg.name
        write_folder(pkg, folder)
        if args.zip:
            (out / pkg.zip_name).write_bytes(pkg.to_zip())
        print(f"ok      {pkg.name} {pkg.version} -> {folder}")
        for note in pkg.notes:
            print(f"        review: {note}")
    print(f"{len(paths) - failed} exported, {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
