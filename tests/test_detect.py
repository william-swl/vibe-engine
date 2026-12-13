from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import detect
from vibe_engine.cli import main
from vibe_engine.config import load_config

OFF = NO_RUFF + "[shellcheck]\nenabled = false\n"


@pytest.fixture
def pytest_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "bin" / "python3"
    target.parent.mkdir()
    target.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{target.parent}{os.pathsep}{os.environ['PATH']}")


def fake_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, code: int = 0) -> None:
    folder = tmp_path / "fakebin"
    folder.mkdir(exist_ok=True)
    tool = folder / name
    tool.write_text(f"#!/bin/sh\nexit {code}\n", encoding="utf-8")
    tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


def test_nothing_is_suggested_for_a_repo_without_tests(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(OFF)
    repo.write("a.py", "x = 1\n")
    assert "没有检测到测试或类型检查" in "\n".join(detect.run(load_config(repo.root)))


def test_markdown_hint_ignores_files_generated_by_init(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q")
    repo.write("src/app.py", "x = 1\n")
    assert main(["init", "--yes", "--no-baseline", "--root", str(repo.root)]) == 0
    assert (repo.root / "docs/feature-map.md").is_file()
    assert "检测到 Markdown" not in capsys.readouterr().out
    repo.write("README.md", "# app\n")
    assert any("检测到 Markdown" in line for line in detect.run(load_config(repo.root)))


def test_pytest_is_validated_before_its_portable_command_is_written(repo: Repo, pytest_on_path: None) -> None:
    repo.configure(OFF)
    repo.write(".venv/bin/python", "#!/bin/sh\nexit 99\n")
    repo.write("tests/test_ok.py", "def test_ok():\n    assert True\n")
    lines = detect.run(load_config(repo.root))
    assert any("可用：通过" in line for line in lines) and any("没有写入" in line for line in lines)
    assert any("CI 里先激活" in line for line in lines)
    assert "[[command]]" not in (repo.root / "engine.toml").read_text(encoding="utf-8")
    detect.run(load_config(repo.root), apply=True)
    config = load_config(repo.root)
    [command] = config.commands
    assert command.name == "pytest" and command.run == "python3 -m pytest -x -q"
    assert command.gates == ("hook", "commit", "ci") and command.files == ("**/*.py",) and command.timeout >= 60
    (repo.root / ".venv/bin/python").unlink()
    assert main(["check", "--gate", "ci", "--root", str(repo.root)]) == 0
    assert any("已配置" in line for line in detect.run(config))


def test_a_command_that_fails_today_is_not_added(repo: Repo, pytest_on_path: None) -> None:
    repo.configure(OFF)
    repo.write("tests/test_bad.py", "def test_bad():\n    assert False\n")
    lines = detect.run(load_config(repo.root), apply=True)
    assert any("不加：现在就不通过" in line for line in lines)
    assert load_config(repo.root).commands == ()


def test_package_scripts_use_the_lockfile_package_manager(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo.configure(OFF)
    fake_tool(tmp_path, monkeypatch, "pnpm")
    repo.write("package.json", json.dumps({"scripts": {"typecheck": "tsc --noEmit", "test": "vitest run"}}))
    repo.write("pnpm-lock.yaml", "lockfileVersion: 9\n")
    found = detect.candidates(repo.root)
    assert [(item.name, item.run) for item in found] == [("typecheck", "pnpm run typecheck"), ("test", "pnpm test")]
    detect.run(load_config(repo.root), apply=True)
    assert {command.name for command in load_config(repo.root).commands} == {"typecheck", "test"}


def test_eslint_detection_prefers_a_read_only_lint_script(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_tool(tmp_path, monkeypatch, "npm")
    repo.write("package.json", json.dumps({"scripts": {"lint": "eslint --fix .", "lint:check": "eslint ."}}))
    assert [(item.name, item.run) for item in detect.candidates(repo.root)] == [("eslint", "npm run lint:check")]
    repo.write("package.json", json.dumps({"scripts": {"lint": "eslint --fix ."}}))
    assert detect.candidates(repo.root) == []


def test_placeholder_test_scripts_and_missing_package_managers_are_ignored(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo.configure(OFF)
    repo.write("package.json", json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}))
    fake_tool(tmp_path, monkeypatch, "npm")
    assert detect.candidates(repo.root) == []
    repo.write("yarn.lock", "")
    repo.write("package.json", json.dumps({"scripts": {"typecheck": "tsc"}}))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert detect.candidates(repo.root) == []


def test_slow_commands_stay_out_of_the_agent_gate(repo: Repo) -> None:
    block = detect.render_block(detect.Checked(detect.Candidate("slow", "make test", ("**/*.py",), "x"), True, 90.0, ""))
    assert 'gates = ["commit", "ci"]' in block and "timeout = 300" in block


def test_probe_timeout_can_be_retried_without_registering_a_timeout(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    original = repo.configure(OFF).read_bytes()
    repo.write("tests/test_ok.py", "def test_ok(): return None")
    calls: list[int] = []

    def probe(command: str, root: Path, timeout: int) -> tuple[int, str, bool]:
        calls.append(timeout)
        return (-1, "", True) if timeout == 180 else (0, "", False)

    monkeypatch.setattr(detect, "_run_shell", probe)
    args = ["commands", "--root", str(repo.root), "--apply"]
    assert main(args) == 0
    assert "--probe-timeout" in capsys.readouterr().out
    assert (repo.root / "engine.toml").read_bytes() == original
    for _ in range(2):
        assert main([*args, "--probe-timeout", "900"]) == 0
    assert calls == [180, 900]
    command, = load_config(repo.root).commands
    assert command.pytest_select is True
    assert "本地按改动选测" in capsys.readouterr().out


def test_init_applies_custom_timeout_to_command_probe(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.git("init", "-q")
    repo.write("package.json", '{"scripts":{"test":"echo ok"}}')
    fake_tool(repo.root, monkeypatch, "npm")
    monkeypatch.setattr(detect, "_run_shell", lambda command, root, timeout: (0, "", False) if timeout == 900 else (-1, "", True))
    assert main(["init", "--root", str(repo.root), "--yes", "--agents", "claude", "--probe-timeout", "900"]) == 0
    assert [command.name for command in load_config(repo.root).commands] == ["test"]


@pytest.mark.parametrize("entry", ["init", "commands"])
def test_invalid_probe_timeout_fails_before_setup(repo: Repo, entry: str) -> None:
    with pytest.raises(SystemExit) as error:
        main([entry, "--root", str(repo.root), "--probe-timeout", "0"])
    assert error.value.code == 2
    assert not (repo.root / "engine.toml").exists()


def test_long_verified_suite_has_time_to_run_again() -> None:
    block = detect.render_block(detect.Checked(detect.Candidate("pytest", "pytest", ("**/*.py",), ""), True, 730, ""))
    assert 'gates = ["commit", "ci"]' in block and "timeout = 2220" in block


@pytest.mark.parametrize(("elapsed", "gates"), [(5.0, ("hook", "commit", "ci")), (5.01, ("commit", "ci"))])
def test_detected_pytest_config_uses_selection_and_measured_gates(repo: Repo, elapsed: float, gates: tuple[str, ...]) -> None:
    candidate = detect.Candidate("pytest", "pytest", detect.PYTHON_FILES, "")
    repo.configure("\n".join(detect.render_block(detect.Checked(candidate, True, elapsed, ""))))
    command, = load_config(repo.root).commands
    assert command.gates == gates
    assert command.pytest_select is True


def test_commands_cli(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(OFF)
    assert main(["commands", "--root", str(repo.root)]) == 0
    assert "没有检测到" in capsys.readouterr().out


def test_command_timeout_and_files_config_are_validated(repo: Repo) -> None:
    repo.configure(OFF + '[[command]]\nname = "t"\nrun = "true"\ntimeout = 0\n')
    from vibe_engine.config import ConfigError

    with pytest.raises(ConfigError):
        load_config(repo.root)
    repo.configure(OFF + '[[command]]\nname = "t"\nrun = "true"\ntimeout = 30\nfiles = ["**/*.py"]\n')
    assert load_config(repo.root).commands[0].timeout == 30


def test_a_hung_command_is_killed_with_its_children(repo: Repo) -> None:
    from vibe_engine.runner import _run_shell

    code, output, timed_out = _run_shell("sleep 30 & sleep 30", repo.root, 1)
    assert timed_out and code == -1
