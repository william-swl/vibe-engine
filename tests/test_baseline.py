from __future__ import annotations

import json

import pytest

from conftest import NO_RUFF, Repo
from vibe_engine.cli import main
from vibe_engine.config import BASELINE_NAME, load_config
from vibe_engine.runner import Result, run_check

BAN_PRINT = ["rule", "ban", "print", "--why", "stdout is not collected", "--instead", "use logging"]


def check(repo: Repo, gate: str | None = None) -> Result:
    return run_check(load_config(repo.root), gate)


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def stored(repo: Repo) -> dict[str, dict[str, dict[str, int]]]:
    return json.loads((repo.root / BASELINE_NAME).read_text(encoding="utf-8"))["entries"]


def test_only_violations_outside_the_baseline_fail(repo: Repo) -> None:
    repo.configure()
    repo.write("a.py", "x = 1  # old\n")
    assert not check(repo).ok
    assert cli(repo, "baseline") == 0
    assert check(repo).ok
    repo.write("a.py", "x = 1  # old\ny = 2  # new\n")
    result = check(repo)
    assert not result.ok
    assert [violation.line for violation in result.new] == [2]


def test_fixing_a_violation_tightens_the_baseline_for_good(repo: Repo) -> None:
    repo.configure()
    repo.write("a.py", "x = 1  # one\ny = 2  # two\n")
    cli(repo, "baseline")
    repo.write("a.py", "x = 1  # one\ny = 2\n")
    result = check(repo)
    assert result.ok and result.rewrote and result.loose == 1
    assert stored(repo) == {"engine:comment-ban": {"a.py": {"x = 1  # one": 1}}}
    repo.write("a.py", "x = 1  # one\ny = 2  # two\n")
    assert not check(repo).ok


def test_ci_gate_never_rewrites_and_fails_on_a_loose_baseline(repo: Repo) -> None:
    repo.configure()
    repo.write("a.py", "x = 1  # one\ny = 2  # two\n")
    cli(repo, "baseline")
    before = (repo.root / BASELINE_NAME).read_text(encoding="utf-8")
    repo.write("a.py", "x = 1  # one\n")
    result = check(repo, "ci")
    assert not result.ok and not result.rewrote and result.new == []
    assert (repo.root / BASELINE_NAME).read_text(encoding="utf-8") == before


def test_renaming_a_file_keeps_its_baselined_violations(repo: Repo) -> None:
    repo.configure()
    original = repo.write("a.py", "x = 1  # old\n")
    cli(repo, "baseline")
    original.rename(repo.root / "b.py")
    assert check(repo, "ci").ok
    assert check(repo).ok
    assert stored(repo) == {"engine:comment-ban": {"b.py": {"x = 1  # old": 1}}}


def test_repeating_a_baselined_line_is_still_new(repo: Repo) -> None:
    repo.configure()
    repo.write("a.py", "x = 1  # same\nx = 1  # same\n")
    cli(repo, "baseline")
    repo.write("a.py", "x = 1  # same\nx = 1  # same\nx = 1  # same\n")
    assert len(check(repo).new) == 3


def test_baseline_is_not_rebuilt_without_reset(repo: Repo) -> None:
    repo.configure()
    repo.write("a.py", "x = 1  # old\n")
    assert cli(repo, "baseline") == 0
    repo.write("a.py", "x = 1  # old\ny = 2  # new\n")
    assert cli(repo, "baseline") == 1
    assert not check(repo).ok
    assert cli(repo, "baseline", "--reset") == 0
    assert check(repo).ok


def test_new_rule_can_baseline_only_its_own_backlog(repo: Repo) -> None:
    repo.configure()
    repo.write("a.py", 'print("legacy")\n')
    cli(repo, "baseline")
    assert cli(repo, *BAN_PRINT) == 0
    repo.write("b.py", "x = 1  # unrelated new comment\n")
    assert cli(repo, "baseline", "--rule", "banned:print") == 0
    result = check(repo)
    assert [violation.rule for violation in result.new] == ["engine:comment-ban"]
    assert stored(repo) == {"banned:print": {"a.py": {'print("legacy")': 1}}}


def test_commands_run_by_gate(repo: Repo) -> None:
    repo.configure(
        NO_RUFF
        + '[[command]]\nname = "slow"\nrun = "exit 3"\n'
        + '[[command]]\nname = "quick"\nrun = "true"\ngates = ["hook"]\n'
    )
    repo.write("a.py", "x = 1\n")
    assert [command.name for command in check(repo, "hook").commands] == ["quick"]
    assert check(repo, "hook").ok
    assert [command.ok for command in check(repo, "commit").commands] == [False]
    assert [command.name for command in check(repo).commands] == ["slow", "quick"]
    assert cli(repo, "check") == 1
    assert cli(repo, "check", "--gate", "hook") == 0


def test_cli_reports_config_errors_with_exit_code_two(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure("surprise = 1\n")
    assert cli(repo, "check") == 2
    assert "surprise" in capsys.readouterr().err
