"""Versions (the user, 2026-12-22: "from now on versions will be in effect ... upgrade the version +1, and when
importing a skill make sure it's compatible with the new and the old one"): one app version everywhere with its
CHANGELOG entry, a skill made for a newer app refused with that reason first, a new feature's first version required
as the skill's minimum, and skills made for older versions still importing."""

from __future__ import annotations

import itertools
import re

from app import __version__
from app.skills import integrity
from app.skills import schema as S
from tests.test_skills_support import ROOT, manifest, skill_bytes


def test_one_app_version_everywhere_with_its_changelog_entry():
    toml = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'(?m)^version = "([^"]+)"', toml).group(1) == __version__
    assert re.fullmatch(S.SEMVER_PATTERN, __version__)
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(rf"(?m)^## {re.escape(__version__)} ", changelog), "every version has its CHANGELOG entry"
    listed = re.findall(r"(?m)^## (\d+\.\d+\.\d+) ", changelog)
    assert listed[0] == __version__ and all(S.version_greater(a, b) for a, b in itertools.pairwise(listed))


def test_a_skill_made_for_a_newer_app_is_refused_with_that_reason_first():
    newer = manifest(compatibility={"min_app_version": "9.0.0", "requires_features": [], "platforms": ["any"]},
                     routing={"a_key_of_version_9": True})
    report = integrity.verify(skill_bytes(newer), filename="topic-brief.md", builtin=False)
    errors = report.errors()
    assert [c.id for c in errors] == ["compatibility"], [c.id for c in errors]
    assert f"made for Elvin Ace 9.0.0 or newer (this is {__version__})" in errors[0].detail


def test_a_feature_asks_for_the_version_that_brought_it(monkeypatch):
    monkeypatch.setitem(S.FEATURES_SINCE, "tool:knowledge.search", __version__)
    monkeypatch.setitem(S.FEATURES_SINCE, "tool:answer.compose", "0.5.0")
    old = manifest(compatibility={"min_app_version": "0.9.0", "requires_features": [], "platforms": ["any"]})
    detail = next(c.detail for c in integrity.verify(skill_bytes(old), filename="topic-brief.md", builtin=False).checks
                  if c.id == "compatibility")
    assert f"uses knowledge.search, which Elvin Ace has since {__version__}" in detail
    assert f"set compatibility.min_app_version to {__version__}" in detail
    assert S.needed_version(old) == (__version__, "tool:knowledge.search")
    fine = manifest(compatibility={"min_app_version": __version__, "requires_features": [], "platforms": ["any"]})
    assert integrity.verify(skill_bytes(fine), filename="topic-brief.md", builtin=False).ok


def test_skills_made_for_older_versions_still_import():
    for oldest in ("0.1.0", "1.0.0"):
        m = manifest(compatibility={"min_app_version": oldest, "requires_features": [], "platforms": ["any"]})
        assert integrity.verify(skill_bytes(m), filename="topic-brief.md", builtin=False).ok, oldest


def test_every_built_in_skill_declares_what_it_needs():
    """A built-in skill exported on its own (skills/standalone) states the oldest Elvin Ace it runs on."""
    from app.skills import readme

    for path in readme.skill_files(ROOT / "skills" / "builtin"):
        report = integrity.verify(path.read_bytes(), filename=path.name, builtin=True, dry=False)
        compat = next(c for c in report.checks if c.id == "compatibility")
        assert compat.ok, (path.name, compat.detail)


def test_a_standalone_copy_needs_only_what_its_own_steps_use():
    """device-controller 1.9.0 needs Elvin Ace 1.1.0 for its phone intent (routing); its standalone copy has no routing,
    so an Elvin Ace 1.0.0 takes it too - and both READMEs say which version they need."""
    import json

    from app.skills import package, readme
    from app.skills import schema as S_

    path = ROOT / "skills" / "builtin" / "device-controller.md"
    shipped = json.loads(S_.split_front_matter(path.read_text(encoding="utf-8"))[0])
    assert shipped["compatibility"]["min_app_version"] == "1.1.0"
    doc = readme.readme_path(path).read_text(encoding="utf-8")
    assert "needs Elvin Ace 1.1.0 or newer" in doc
    pkg = package.build(path.read_bytes(), doc)
    copy = json.loads(S_.split_front_matter(pkg.files["device-controller.md"].decode("utf-8"))[0])
    assert copy["compatibility"]["min_app_version"] == S_.FIRST_RELEASE == "1.0.0"
    assert json.loads(pkg.files["skill.json"])["requires"]["min_app_version"] == "1.0.0"
    assert "needs Elvin Ace 1.0.0 or newer" in pkg.files["README.md"].decode("utf-8")
    assert readme.sync_needs("## Version\n\nVersion **1.0.0** · needs Elvin Ace 1.0.0 or newer\n", "1.2.0").endswith(
        "needs Elvin Ace 1.2.0 or newer\n")
