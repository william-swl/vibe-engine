from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import evidence, hook
from vibe_engine.cli import main
from vibe_engine.config import ConfigError, load_config, parse_config
from vibe_engine.runner import run_commands

FULL = '''
[[command]]
name = "suite"
run = "sh scripts/run-tests.sh"
gates = ["commit", "ci"]
'''
MEMBER = '''
[[command]]
name = "feature"
run = "sh scripts/run-tests.sh tests/test_member.py"
pytest_batch = "suite"
gates = ["commit", "ci"]
files = ["tests/test_member.py", "model.py"]
verify = true
'''


def _fixture(repo: Repo, *, member: str = "def test_member():\n    assert 1 + 1 == 2\n", setup: str = "") -> None:
    repo.write("tests/test_member.py", member)
    repo.write("model.py", "VALUE = 1\n")
    repo.write("scripts/run-tests.sh", "#!/bin/sh\nset -eu\nprintf 'invoked\\n' >> calls\n" + setup
               + f'exec {shlex.quote(sys.executable)} -m pytest -q "$@"\n')
    repo.configure(NO_RUFF + MEMBER + FULL)


def test_gate_shares_one_pytest_and_writes_per_feature_evidence(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    _fixture(repo)
    assert main(["check", "--root", str(repo.root), "--gate", "ci", "--format", "json"]) == 0
    summary = json.loads(capsys.readouterr().out)["summary"]
    member, suite = summary["commands"]
    assert member["name"] == "feature" and member["shared_from"] == "suite"
    assert "1 项通过" in member["output"] and not suite["shared_from"]
    assert summary["timing"]["command_seconds"] >= suite["seconds"] > 0
    assert (repo.root / "calls").read_text().splitlines() == ["invoked"]
    config = load_config(repo.root)
    assert evidence.is_fresh(config, config.commands[0])
    assert main(["verify", "--root", str(repo.root), "feature"]) == 0
    assert (repo.root / "calls").read_text().splitlines() == ["invoked", "invoked"]


def test_failure_of_an_unrelated_test_does_not_erase_a_passing_feature(repo: Repo) -> None:
    _fixture(repo)
    repo.write("tests/test_other.py", 'def test_other():\n    assert 1 == 0\n')
    config = load_config(repo.root)
    member, suite = run_commands(config, "ci")
    assert member.ok and not suite.ok
    assert evidence.is_fresh(config, config.commands[0])
    assert (repo.root / "calls").read_text().splitlines() == ["invoked"]


@pytest.mark.parametrize("scenario", ["failed", "missing", "mutated", "timeout", "no-report"])
def test_batch_does_not_grant_evidence_for_unproven_results(repo: Repo, scenario: str) -> None:
    _fixture(repo)
    if scenario == "failed":
        repo.write("tests/test_member.py", 'def test_member():\n    assert 1 == 0\n')
    elif scenario == "missing":
        repo.write("tests/test_member.py", "VALUE = 1\n")
        repo.write("tests/test_other.py", 'def test_other():\n    assert 1 == 1\n')
    elif scenario == "mutated":
        _fixture(repo, setup="printf 'VALUE = 2\\n' > model.py\n")
    elif scenario == "timeout":
        _fixture(repo, setup="sleep 5\n")
        repo.configure(NO_RUFF + MEMBER + FULL + "timeout = 1\n")
    else:
        _fixture(repo, setup="exit 0\n")
    config = load_config(repo.root)
    member, suite = run_commands(config, "ci")
    assert not member.ok and member.shared_from == "suite"
    assert not evidence.is_fresh(config, config.commands[0])
    assert suite.timed_out == member.timed_out == (scenario == "timeout")
    assert (repo.root / "calls").read_text().splitlines() == ["invoked"]


def test_inherited_failure_uses_the_collected_file(repo: Repo) -> None:
    _fixture(repo, member="from tests.helper import Base\n\nclass TestDerived(Base):\n    def test_passes(self):\n        assert True\n")
    repo.write("tests/__init__.py", "")
    repo.write("tests/helper.py", "class Base:\n    def test_fails(self):\n        assert False\n")
    config = load_config(repo.root)
    member, suite = run_commands(config, "ci")
    assert not member.ok and "功能组有用例失败" in member.output and not suite.ok
    assert not evidence.is_fresh(config, config.commands[0])


@pytest.mark.parametrize("interruption", ["early-exit", "collection-error"])
def test_incomplete_suite_preserves_existing_evidence(repo: Repo, interruption: str) -> None:
    _fixture(repo, member="def test_first():\n    assert True\n\ndef test_last():\n    assert True\n")
    assert main(["verify", "--root", str(repo.root), "feature"]) == 0
    if interruption == "early-exit":
        repo.write("pytest.ini", "[pytest]\naddopts = -x\n")
        repo.write("conftest.py", "def pytest_collection_modifyitems(items):\n    items.sort(key=lambda item: item.name)\n")
        repo.write("tests/test_other.py", "def test_halt():\n    assert False\n")
    else:
        repo.write("tests/test_other.py", "raise RuntimeError('collection stopped')\n")
    config = load_config(repo.root)
    member, suite = run_commands(config, "ci")
    assert not member.ok and not suite.ok
    assert evidence.is_fresh(config, config.commands[0])


def test_nonadjacent_member_keeps_its_execution_order(repo: Repo) -> None:
    _fixture(repo)
    repo.configure(NO_RUFF + MEMBER + '''
[[command]]
name = "consumer"
run = "ls .engine/evidence/feature-*.json"
''' + FULL)
    member, consumer, suite = run_commands(load_config(repo.root), "ci")
    assert member.ok and consumer.ok and suite.ok and not member.shared_from
    assert (repo.root / "calls").read_text().splitlines() == ["invoked", "invoked"]


def test_batch_preserves_project_junit_artifact(repo: Repo) -> None:
    _fixture(repo)
    repo.write("pytest.ini", "[pytest]\naddopts = --junitxml=project.xml\n")
    member, suite = run_commands(load_config(repo.root), "ci")
    assert member.ok and member.shared_from == "suite" and suite.ok
    assert 'name="test_member"' in (repo.root / "project.xml").read_text()


def test_batch_rechecks_when_wrapper_overhead_exceeds_member_budget(repo: Repo) -> None:
    _fixture(repo, setup="sleep 2\n")
    repo.configure(NO_RUFF + MEMBER + "timeout = 1\n" + FULL)
    config = load_config(repo.root)
    member, suite = run_commands(config, "ci")
    assert suite.ok and not member.ok and member.timed_out and not member.shared_from
    assert not evidence.is_fresh(config, config.commands[0])
    assert (repo.root / "calls").read_text().splitlines() == ["invoked", "invoked"]


def test_stop_defers_a_batched_commit_check_but_still_blocks_on_a_fast_failure(repo: Repo) -> None:
    _fixture(repo)
    fast = '''
[[command]]
name = "fast"
run = "test ! -f broken.txt"
gates = ["hook"]
'''
    repo.configure(NO_RUFF + MEMBER + FULL + fast)
    repo.commit_all()
    payload = json.dumps({"cwd": str(repo.root), "session_id": "batch-stop", "hook_event_name": "Stop"})
    assert hook.prompt(payload) == 0
    repo.write("model.py", "VALUE = 2\n")
    assert hook.stop(payload) == 0
    repo.write("broken.txt", "broken")
    assert hook.stop(payload) == 2
    assert not (repo.root / "calls").exists()
    assert evidence.load(repo.root, "feature") is None


def test_runs_only_the_member_when_its_batch_is_not_selected(repo: Repo) -> None:
    _fixture(repo)
    repo.configure(NO_RUFF + MEMBER.replace('["commit", "ci"]', '["hook", "commit", "ci"]') + FULL)
    member, = run_commands(load_config(repo.root), "hook")
    assert member.ok and not member.shared_from
    assert (repo.root / "calls").read_text().splitlines() == ["invoked"]


@pytest.mark.parametrize("text", [MEMBER, MEMBER + FULL.replace('sh scripts/run-tests.sh', 'true'),
                                  MEMBER.replace('tests/test_member.py"\npytest_batch', '-k match"\npytest_batch') + FULL])
def test_config_does_not_batch_arbitrary_shell_commands(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError, match="pytest_batch"):
        parse_config(text, tmp_path)


@pytest.mark.parametrize("paths", ["./tests/test_member.py", "tests/./test_member.py", "./tests/test_member.py tests/test_member.py"])
def test_config_rejects_noncanonical_batch_selectors(tmp_path: Path, paths: str) -> None:
    member = MEMBER.replace('sh scripts/run-tests.sh tests/test_member.py', f'sh scripts/run-tests.sh {paths}')
    with pytest.raises(ConfigError, match="pytest_batch"):
        parse_config(member + FULL, tmp_path)


def test_report_covers_every_case_when_pytest_runs_in_parallel(repo: Repo) -> None:
    import shutil
    import subprocess
    from vibe_engine import pytest_batch

    for name in ("a", "b", "c"):
        repo.write(f"tests/test_{name}.py", "import pytest\n\n@pytest.mark.parametrize('n', range(3))\ndef test_case(n):\n    assert n >= 0\n")
    shutil.copyfile(pytest_batch.__file__, repo.root / f"{pytest_batch.PLUGIN}.py")
    report = repo.root / "report.json"
    env = {**os.environ, pytest_batch.REPORT_ENV: str(report), "PYTHONPATH": str(repo.root)}
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-n", "2", "-p", pytest_batch.PLUGIN, "tests"],
                         cwd=repo.root, env=env, capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stdout
    suite = pytest_batch.SuiteReport.read(report)
    assert suite is not None
    assert {name: [case.outcome for case in cases] for name, cases in suite.files.items()} == {
        f"tests/test_{name}.py": ["passed"] * 3 for name in "abc"
    }
