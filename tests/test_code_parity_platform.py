# ruff: noqa: F811 - pytest fixtures imported from tests/test_code_support.py
"""Platform-aware commands: executables (python/python3, npm/npm.cmd), path separators and shell quoting for the
Linux sandbox, Windows (PowerShell), macOS (zsh) and Linux (bash); Windows commands converted before they run in
the sandbox; real executables for local runs; the editor's suggested commands."""

from __future__ import annotations

import sys

import pytest

from tests.conftest import api_headers
from tests.test_code_support import (  # noqa: F401 - fixtures
    _restore_legal_acceptance,
    code_client,
    make_project,
    run,
)


@pytest.mark.parametrize(("platform", "target"), [("win32", "windows"), ("cygwin", "windows"), ("darwin", "macos"),
                                                  ("linux", "linux"), ("freebsd14", "linux")])
def test_host_target(platform, target):
    from app.services.code import platforms

    assert platforms.host_target(platform) == target


@pytest.mark.parametrize(("target", "python", "npm", "npx"), [
    ("sandbox", "python", "npm", "npx"), ("windows", "python", "npm.cmd", "npx.cmd"),
    ("macos", "python3", "npm", "npx"), ("linux", "python3", "npm", "npx")])
def test_executables_per_target(target, python, npm, npx):
    from app.services.code import platforms

    assert platforms.python_exe(target) == python
    assert platforms.npm_exe(target) == npm and platforms.npx_exe(target) == npx
    assert platforms.pip_argv(target) == [python, "-m", "pip"]
    with pytest.raises(ValueError):
        platforms.python_exe("amiga")


def test_quoting_posix_and_powershell():
    from app.services.code import platforms as pl

    assert pl.quote("app.py", "linux") == "app.py"
    assert pl.quote("my app.py", "sandbox") == "'my app.py'"
    assert pl.quote("it's.py", "macos") == "'it'\"'\"'s.py'"
    assert pl.quote("$(rm -rf ~)", "linux") == "'$(rm -rf ~)'"
    assert pl.quote("src\\app.py", "windows") == "src\\app.py"
    assert pl.quote("my app.py", "windows") == "'my app.py'"
    assert pl.quote("it's.py", "windows") == "'it''s.py'"
    for risky in ("a$b", "a,b", "a;b", "a`b", "@args", "(x)", "a&b", "a|b", "#x"):
        assert pl.quote(risky, "windows").startswith("'"), risky
    assert pl.quote("", "windows") == "''" and pl.quote("", "linux") == "''"
    assert pl.join(["python", "my app.py", "--x=1"], "windows") == "python 'my app.py' --x=1"


def test_chaining_and_paths():
    from app.services.code import platforms as pl

    assert pl.chain(["pip install -r requirements.txt", "pytest -q"], "linux") == \
        "pip install -r requirements.txt && pytest -q"
    assert pl.chain(["a", "b", "c"], "windows") == "a; if ($?) { b; if ($?) { c } }"
    assert pl.chain(["", " "], "sandbox") == ""
    assert pl.native_path("src/pkg/app.py", "windows") == "src\\pkg\\app.py"
    assert pl.native_path("src\\pkg\\app.py", "macos") == "src/pkg/app.py"


@pytest.mark.parametrize(("rel", "target", "command"), [
    ("src/app.py", "sandbox", "python src/app.py"),
    ("src/app.py", "windows", "python src\\app.py"),
    ("src/app.py", "macos", "python3 src/app.py"),
    ("my app/main.py", "sandbox", "python 'my app/main.py'"),
    ("my app/main.py", "windows", "python 'my app\\main.py'"),
    ("tests/test_api.py", "linux", "python3 -m pytest -q tests/test_api.py"),
    ("pkg/api_test.py", "sandbox", "python -m pytest -q pkg/api_test.py"),
    ("web/server.js", "windows", "node web\\server.js"),
    ("web/app.test.mjs", "sandbox", "node --test web/app.test.mjs"),
    ("package.json", "windows", "npm.cmd test"),
    ("package.json", "linux", "npm test"),
    ("scripts/build.sh", "sandbox", "sh scripts/build.sh"),
    ("scripts/build.sh", "windows", ""),
    ("README.md", "sandbox", ""),
])
def test_run_file_commands(rel, target, command):
    from app.services.code import platforms

    assert platforms.run_file(rel, target) == command


def test_test_and_install_commands():
    from app.services.code import platforms as pl

    assert pl.test_command("python", "macos") == "python3 -m pytest -q"
    assert pl.test_command("node", "windows") == "npm.cmd test"
    assert pl.install_command("node", ["left pad"], "windows") == "npm.cmd install 'left pad'"
    assert pl.install_command("python", ["flask==3.0.3"], "linux") == "python3 -m pip install flask==3.0.3"


@pytest.mark.parametrize(("typed", "converted"), [
    ("npm.cmd test", "npm test"),
    ("npx.cmd vitest run", "npx vitest run"),
    ("py -3 .\\src\\app.py", "python ./src/app.py"),
    ("python.exe -m pytest tests\\unit -q", "python -m pytest tests/unit -q"),
    ("pytest -q && npm.cmd run build", "pytest -q && npm run build"),
    ("node ..\\shared\\tool.js; python app.py", "node ../shared/tool.js; python app.py"),
])
def test_windows_commands_are_converted_for_the_sandbox(typed, converted):
    from app.services.code import platforms

    out, notes = platforms.to_sandbox(typed)
    assert out == converted and notes and converted in notes[0]


@pytest.mark.parametrize("posix", ["python -m pytest -q", "npm test", "python3 app.py --name 'a b'",
                                   "python -c \"print('a\\\\b')\"", "echo x\\ y"])
def test_posix_commands_are_left_alone(posix):
    from app.services.code import platforms

    assert platforms.to_sandbox(posix) == (posix, [])


def test_local_argv_resolves_real_executables(monkeypatch):
    from app.services.code import platforms

    assert platforms.local_argv("python", "-m", "pip") == [sys.executable, "-m", "pip"]
    found = {"npm.cmd": "C:\\nodejs\\npm.cmd"}
    monkeypatch.setattr(platforms.shutil, "which", lambda name: found.get(name))
    monkeypatch.setattr(platforms, "host_target", lambda platform=None: "windows")
    assert platforms.local_argv("npm", "test") == ["C:\\nodejs\\npm.cmd", "test"]  # Popen cannot start "npm"
    with pytest.raises(FileNotFoundError):
        platforms.local_argv("cargo", "build")


def test_prompt_note_names_the_host_shell():
    from app.services.code import platforms

    assert "PowerShell" not in platforms.prompt_note(host="linux") and "bash" in platforms.prompt_note(host="linux")
    note = platforms.prompt_note(host="windows")
    assert "Linux sandbox" in note and "powershell" in note and "npm.cmd" in note
    assert "zsh" in platforms.prompt_note(host="macos")


def test_sandbox_runs_the_converted_command(monkeypatch, tmp_path):
    from app.services.code import sandbox
    from app.services.code.procs import ProcResult

    base = tmp_path / "proj"
    (base / "src").mkdir(parents=True)
    (base / "src" / "app.py").write_text("print('hi')\n")
    seen: list[list[str]] = []
    lines: list[str] = []

    async def fake_run(args, **kw):
        seen.append(list(args))
        if args[1:3] == ["image", "inspect"]:
            return ProcResult(0, "sha256:abc")
        return ProcResult(0, "hi", duration_ms=5)

    async def up(force=False):
        return True, ""

    async def on_line(text):
        lines.append(text)

    monkeypatch.setattr(sandbox, "run_process", fake_run)
    monkeypatch.setattr(sandbox, "docker_status", up)
    monkeypatch.setattr(sandbox, "_runs_root", lambda: tmp_path / "runs")
    (tmp_path / "runs").mkdir()
    res = run(sandbox.run_command(base, "py -3 .\\src\\app.py", on_line=on_line))
    assert res.status == "ok" and res.command == "python ./src/app.py"
    assert seen[-1][-1].endswith("python ./src/app.py")  # what ran in the Linux container
    assert res.output.startswith("(converted for the Linux sandbox:") and res.output.endswith("hi")
    assert any("converted" in n for n in res.notes) and lines and "converted" in lines[0]


def test_editor_file_api_suggests_platform_commands(code_client, make_project, monkeypatch):
    from app.services.code import platforms

    p = make_project("Cmds", {"src/app.py": "print(1)\n", "tests/test_app.py": "def test_x():\n    pass\n"})
    monkeypatch.setattr(platforms, "host_target", lambda platform=None: "windows")
    h = api_headers(code_client)
    f = code_client.get(f"/api/code/projects/{p['id']}/file?path=src/app.py", headers=h).json()
    assert f["run"] == {"sandbox": "python src/app.py", "local": "python src\\app.py", "os": "Windows",
                        "shell": "powershell"}
    t = code_client.get(f"/api/code/projects/{p['id']}/file?path=tests/test_app.py", headers=h).json()
    assert t["run"]["sandbox"] == "python -m pytest -q tests/test_app.py"
