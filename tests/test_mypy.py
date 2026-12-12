from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import Repo

from vibe_engine import baseline, detect, loosening
from vibe_engine.checks import mypy
from vibe_engine.cli import main
from vibe_engine.config import Config, ConfigError, load_config
from vibe_engine.guard import run_guard
from vibe_engine.model import Violation
from vibe_engine.runner import run_check, run_files

GOOD = 'value: int = 1\n'
BAD = 'value: int = "wrong"\n'


def configure(repo: Repo, command: str, extra: str = "") -> None:
    repo.configure(f'[ruff]\nenabled = false\n[mypy]\nenabled = true\ncommand = {json.dumps(command)}\n{extra}')


def fake(repo: Repo, body: str) -> str:
    path = repo.write("fake_mypy.py", body)
    return shlex.join([sys.executable, str(path)])


def real_mypy() -> str:
    project = Path(__file__).resolve().parents[1]
    for installed in (Path(sys.executable).with_name("mypy"), project / "venv/bin/mypy"):
        if installed.is_file():
            return str(installed)
    command = shutil.which("mypy")
    if command is None:
        pytest.skip("Mypy is not installed")
    return command


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


@pytest.mark.parametrize("body, phrase", [
    ('raise SystemExit(2)\n', "退出码 2"),
    ('print("broken JSON")\n', "输出无法解析"),
    ('raise SystemExit(1)\n', "诊断与退出码"),
    ('import time\ntime.sleep(3)\n', "超过 1 秒"),
])
def test_tool_failure_does_not_clear_baseline(repo: Repo, body: str, phrase: str) -> None:
    configure(repo, fake(repo, body), 'targets = ["a.py"]\ngates = ["hook", "commit", "ci"]\ntimeout = 1')
    repo.write("a.py", BAD)
    entries = baseline.count([Violation("mypy:assignment", "a.py", 1, "error", BAD.strip())])
    baseline.save(repo.root, entries, mypy_version="2.4.1")
    result = run_check(load_config(repo.root), "commit")
    assert not result.ok and phrase in result.errors[0]
    assert baseline.load(repo.root) == entries


def test_skipped_mypy_gate_and_edit_keep_existing_entries(repo: Repo) -> None:
    configure(repo, "missing-mypy-test-command", 'targets = ["a.py"]')
    repo.write("a.py", BAD)
    config = load_config(repo.root)
    entries = baseline.count([Violation("mypy:assignment", "a.py", 1, "error", BAD.strip())])
    baseline.save(repo.root, entries)
    assert run_check(config, "hook", only={"a.py"}).ok
    assert run_files(config, {"a.py"}).ok
    assert baseline.load(repo.root) == entries
    assert "无法运行" in run_check(config, "ci").errors[0]


def test_parse_legacy_diagnostics_and_ignore_notes() -> None:
    assert mypy._parse(
        "some path.py:4:2: error: wrong [arg-type]\nsome path.py:4:2: note: detail\n",
        True,
    ) == [("some path.py", 4, "wrong", "arg-type")]


def test_invalid_config_and_discovery(repo: Repo) -> None:
    configure(repo, "mypy", 'targets = ["../outside"]')
    with pytest.raises(ConfigError, match="targets"):
        load_config(repo.root)
    repo.configure()
    repo.write("mypy.ini", "[mypy]\n")
    assert any("启用 [mypy]" in line for line in detect.run(load_config(repo.root), apply=True))
    assert "[[command]]" not in (repo.root / "engine.toml").read_text()


def test_real_type_contracts_guard_and_moving_baselined_lines(repo: Repo) -> None:
    exe = real_mypy()
    repo.configure()
    repo.write("src/contracts.py", '''
        from enum import Enum
        from typing import Literal, Optional, Protocol, TypedDict

        class Status(Enum):
            OK = 1

        class Record(TypedDict):
            label: str

        class Reader(Protocol):
            def read(self) -> str: ...

        def name(value: Optional[Status]) -> str:
            return value.name

        def consume(mode: Literal["read"], status: Status, reader: Reader) -> None: ...

        consume("write", 1, object())
        item: Record = {"misspelled": "bad"}
    ''')
    assert cli(repo, "baseline") == 0
    repo.commit_all()
    configure(repo, shlex.quote(exe), 'targets = ["src"]\ngates = ["hook", "commit", "ci"]')
    config = load_config(repo.root)
    assert {item.rule for item in run_check(config, "ci").new} >= {
        "mypy:union-attr", "mypy:arg-type", "mypy:typeddict-item", "mypy:typeddict-unknown-key",
    }
    assert cli(repo, "baseline", "--rule", "mypy:") == 0
    assert run_guard(repo.root, "HEAD")[0]
    repo.commit_all("enable mypy")
    path = repo.root / "src/contracts.py"
    path.write_text("\n\n" + path.read_text())
    assert run_check(config, "ci").ok
    repo.write("src/new.py", BAD)
    result = run_check(config, "hook", only={"src/new.py"})
    assert [item.path for item in result.new] == ["src/new.py"]
    assert run_check(config, "hook", only={"README.md"}).ok
    configure(repo, shlex.quote(exe), 'targets = ["src/contracts.py"]\ngates = ["commit", "ci"]')
    assert set(loosening.diff(config, load_config(repo.root))) == {
        "mypy.targets no longer covers src", "mypy.gates reduced",
    }
    repo.configure()
    ok, lines = run_guard(repo.root, "HEAD")
    assert not ok and any("mypy.enabled off" in line for line in lines)


def test_commit_checks_staged_import_with_project_virtualenv(repo: Repo) -> None:
    exe = Path(real_mypy())
    installed = exe.parent.parent
    if (installed / "pyvenv.cfg").is_file():
        (repo.root / ".venv").symlink_to(installed, target_is_directory=True)
    repo.write(".gitignore", ".venv\n.mypy_cache/\n")
    repo.configure('[mypy]\nenabled = true\ntargets = ["src"]\n[ruff]\nenabled = false\n')
    repo.write("src/example/__init__.py", "")
    repo.write("src/example/data.py", GOOD)
    repo.write("src/example/consumer.py", "from pathspec import PathSpec\nfrom .data import value\n\nresult: int = value\n")
    repo.commit_all()
    hook = repo.write(".git/hooks/pre-commit", f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m vibe_engine.cli check --gate commit\n')
    hook.chmod(0o755)
    repo.git("config", "core.hooksPath", str(hook.parent))
    repo.write("src/example/data.py", 'value: str = "wrong"\n')
    repo.git("add", "src/example/data.py")
    repo.write("src/example/data.py", GOOD)
    failed = subprocess.run(
        ["git", "commit", "-m", "must block"], cwd=repo.root, env={**os.environ, "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com", "GIT_COMMITTER_NAME": "tester", "GIT_COMMITTER_EMAIL": "tester@example.com"},
        capture_output=True, text=True,
    )
    assert failed.returncode != 0
    output = failed.stdout + failed.stderr
    assert "mypy:assignment" in output and "src/example/consumer.py" in output, output
    repo.git("add", "src/example/data.py")
    repo.write("src/example/data.py", 'value: str = "wrong"\n')
    repo.git("commit", "--allow-empty", "-m", "must pass")
    assert repo.git("show", "HEAD:src/example/data.py") == GOOD.strip()


def test_mypy_stubs_and_diagnostics_outside_scope(repo: Repo) -> None:
    exe = real_mypy()
    repo.configure('exclude = ["excluded"]\n'
                   '[ruff]\nenabled = false\n[mypy]\nenabled = true\n'
                   f'command = {json.dumps(shlex.quote(exe))}\ntargets = ["src", "excluded"]\n')
    repo.write("src/faulty.pyi", BAD)
    repo.write("excluded/ignored.py", BAD)
    repo.write("elsewhere.py", BAD)
    result = run_check(load_config(repo.root), "ci")
    assert [(item.rule, item.path) for item in result.new] == [("mypy:assignment", "src/faulty.pyi")]
    assert not result.errors


@pytest.mark.parametrize("targets", [["scripts"], ["src", "scripts/tool.pyi"]])
def test_mypy_runs_explicit_targets_independently_of_diagnostic_scope(
    repo: Repo,
    targets: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo.configure('paths = ["src"]\n[ruff]\nenabled = false\n[mypy]\nenabled = true\n'
                   + f'targets = {json.dumps(targets)}\n')
    repo.write("src/app.py", GOOD)
    repo.write("scripts/tool.pyi", GOOD)
    calls = []

    def run(config: Config, env: dict[str, str], argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv[argv.index("--") + 1:])
        report = json.dumps(dict(file="scripts/tool.pyi", line=1, severity="error", message="type", code="misc"))
        return subprocess.CompletedProcess(argv, 1, report, "")

    monkeypatch.setattr(mypy, "_run", run)
    result = run_check(load_config(repo.root), "ci")
    assert result.ok and calls == [targets]


@pytest.mark.parametrize("targets", ["", 'targets = ["src", "web"]\n'])
def test_mypy_empty_targets_skip_non_python_directories(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    targets: str,
) -> None:
    repo.configure('paths = ["src", "web"]\n[ruff]\nenabled = false\n[mypy]\nenabled = true\n' + targets)
    repo.write("web/app.js", "const app = 1;\n")
    calls = []

    def run(config: Config, env: dict[str, str], argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv[argv.index("--") + 1:])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(mypy, "_run", run)
    assert run_check(load_config(repo.root), "ci").ok and calls == []
    repo.write("src/app.py", GOOD)
    assert run_check(load_config(repo.root), "ci").ok and calls == [["src"]]


def test_mypy_uses_indexed_inputs_for_explicit_targets_in_partial_commits(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo.configure('paths = ["src"]\n[ruff]\nenabled = false\n[mypy]\nenabled = true\ntargets = ["scripts"]\n')
    repo.write("src/app.py", GOOD)
    repo.commit_all()
    stub = repo.write("scripts/library.pyi", GOOD)
    calls = []

    def run(config: Config, env: dict[str, str], argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append((argv[argv.index("--") + 1:], (config.root / "scripts/library.pyi").read_text()))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(mypy, "_run", run)
    assert cli(repo, "check", "--gate", "commit") == 0 and calls == []
    repo.git("add", "scripts/library.pyi")
    stub.unlink()
    assert cli(repo, "check", "--gate", "commit") == 0 and calls == [(["scripts"], GOOD)]


def test_mypy_json_output_can_include_an_unused_config_note(repo: Repo) -> None:
    configure(repo, fake(repo, 'print("mypy.ini: note: unused section(s): [mypy-missing.*]")\n'), 'targets = ["a.py"]')
    repo.write("a.py", GOOD)
    assert run_check(load_config(repo.root), "ci").ok


@pytest.mark.parametrize("source, code", [(GOOD, None), (BAD, "mypy:assignment")])
def test_mypy_verbose_output_is_a_notice(repo: Repo, source: str, code: str | None) -> None:
    exe = real_mypy()
    configure(repo, shlex.join([exe, "-v"]), 'targets = ["a.py"]')
    repo.write("a.py", source)
    result = run_check(load_config(repo.root), "ci")
    assert not result.errors and result.ok == (code is None)
    assert [item.rule for item in result.new] == ([code] if code else [])
    assert any("Mypy" in note and "LOG:" in note for note in result.notices)


@pytest.mark.parametrize("line, legacy", [(-1, False), (0, False), (None, True)])
def test_mypy_file_level_diagnostics_on_empty_file(repo: Repo, line: int | None, legacy: bool) -> None:
    message = "file level problem"
    output = f"a.py: error: {message} [misc]" if legacy else json.dumps(
        {"file": "a.py", "line": line, "severity": "error", "message": message, "code": "misc"}
    )
    body = "import sys\n"
    if legacy:
        body += 'if "--output" in sys.argv:\n    print("unrecognized arguments: --output", file=sys.stderr)\n    raise SystemExit(2)\n'
    body += f"print({output!r})\nraise SystemExit(1)\n"
    configure(repo, fake(repo, body), 'targets = ["a.py"]')
    repo.write("a.py", "")
    result = run_check(load_config(repo.root), "ci")
    assert not result.errors
    assert result.new == [Violation("mypy:misc", "a.py", 1, message, message)]


def test_legacy_fallback_preserves_error_end_diagnostics(repo: Repo) -> None:
    diagnostic = "src/a.py:1:10:1:12: error: Incompatible types [assignment]"
    assert mypy._parse(diagnostic, True) == [("src/a.py", 1, "Incompatible types", "assignment")]
    command = fake(repo, f"""\
    import sys

    if "--output" in sys.argv:
        print("unrecognized arguments: --output json", file=sys.stderr)
        raise SystemExit(2)
    print({diagnostic!r})
    raise SystemExit(1)
    """)
    configure(repo, command, 'targets = ["src/a.py"]')
    repo.write("src/a.py", BAD)
    result = run_check(load_config(repo.root), "ci", with_commands=False)
    assert result.errors == []
    assert [(v.path, v.line, v.rule) for v in result.violations] == [("src/a.py", 1, "mypy:assignment")]
