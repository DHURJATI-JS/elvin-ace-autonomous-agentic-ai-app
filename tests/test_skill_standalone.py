"""Every skill has a folder of its own (the user, 2026-12-22: "the old skills including inbuilt ones should have a
standalone folder from where they can be uploaded to GitHub, and the same for new skills"): the built-in ones in
skills/standalone, kept current by scripts/lock_builtin_skills.py, a custom one in skills/custom/_standalone from the
moment it is installed until it is deleted."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_skills_support.py

from __future__ import annotations

import importlib.util
import json

from tests.conftest import ADMIN_PASS, api_headers
from tests.test_skill_packages import _custom, _upload, _zip
from tests.test_skills_support import ROOT, clamav, skills_dir  # noqa: F401  (fixtures)


def _lock_script():
    spec = importlib.util.spec_from_file_location("lock_builtin_skills", ROOT / "scripts" / "lock_builtin_skills.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_built_in_skill_has_a_current_folder_of_its_own():
    from app.skills import readme

    lock = _lock_script()
    assert lock.standalone(write=False) == [], "run scripts/lock_builtin_skills.py"
    names = {p.stem for p in readme.skill_files(ROOT / "skills" / "builtin")}
    folders = {p.name for p in (ROOT / "skills" / "standalone").iterdir() if p.is_dir()}
    assert folders == names
    for name in names:
        folder = ROOT / "skills" / "standalone" / name
        doc = json.loads((folder / "skill.json").read_text(encoding="utf-8"))
        assert doc["name"] == name and {f"{name}.md", "README.md"} <= set(doc["sha256"])
        assert (folder / "LICENSE").is_file() and (folder / ".gitattributes").is_file()
        assert f"| [{doc['title']}]({name}/) | {doc['version']} |" in (ROOT / "skills" / "standalone" / "README.md") \
            .read_text(encoding="utf-8")


def test_the_app_never_takes_a_standalone_copy_for_one_of_its_skills():
    from app.skills import readme

    assert readme.skill_files(ROOT / "skills" / "builtin") and not any(
        "standalone" in p.parts for p in readme.skill_files(ROOT / "skills" / "builtin"))


def test_a_new_skill_gets_its_folder_when_installed_and_loses_it_when_deleted(auth_client, skills_dir, clamav):
    pkg = _custom()
    assert _upload(auth_client, "topic-brief.zip", _zip({f"topic-brief/{n}": d for n, d in pkg.files.items()})) \
        .status_code == 200
    folder = skills_dir / "custom" / "_standalone" / "topic-brief"
    assert sorted(p.name for p in folder.iterdir()) == [".gitattributes", "README.md", "skill.json", "topic-brief.md"]
    assert (folder / "topic-brief.md").read_bytes() == pkg.files["topic-brief.md"]
    listed = auth_client.get("/api/skills", headers=api_headers(auth_client)).json()
    names = [s["name"] for s in (listed.get("items") if isinstance(listed, dict) else listed)]
    assert "_standalone" not in names and names.count("topic-brief") == 1
    asked = auth_client.post("/api/skills/topic-brief/delete", headers=api_headers(auth_client)).json()
    assert folder.is_dir()  # nothing goes before the password approval
    done = auth_client.post(f"/api/approvals/{asked['approval_id']}", json={"approve": True, "password": ADMIN_PASS},
                            headers=api_headers(auth_client))
    assert done.json()["status"] == "executed" and not folder.exists()
