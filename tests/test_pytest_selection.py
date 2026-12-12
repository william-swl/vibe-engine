from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import evidence
from vibe_engine.cli import main
from vibe_engine.config import load_config
from vibe_engine.runner import run_commands

SUITE = '''
[[command]]
name = "pytest"
run = "python3 -m pytest -x -q"
gates = ["hook", "commit", "ci"]
files = ["**/*.py"]
'''


def _project(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=":")
    repo.configure(NO_RUFF + SUITE)
    repo.write("price.py", "VALUE = 2\n")
    repo.write("invoice.py", "from price import VALUE\nTOTAL = VALUE * 2\n")
    repo.write("tests/test_invoice.py", "from invoice import TOTAL\ndef test_total():\n    assert TOTAL == 4\n")
    repo.write("tests/test_other.py", "def test_other():\n    assert 0 == 1\n")


def test_staged_subset_uses_index_and_ci_detects_unrelated_failure(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _project(repo, monkeypatch)
    repo.commit_all()
    repo.write("price.py", "VALUE = 1 + 1\n")
    repo.git("add", "price.py")
    repo.write("price.py", "VALUE = 3\n")
    args = ["check", "--root", str(repo.root), "--format", "json", "--gate"]
    assert main([*args, "commit"]) == 0
    result = json.loads(capsys.readouterr().out)["summary"]["commands"][0]
    assert "pytest 选中 1/2" in result["output"] and "tests/test_invoice.py" in result["output"]
    config = load_config(repo.root)
    assert not run_commands(config, "hook", {"price.py"})[0].ok
    repo.write("price.py", "VALUE = 1 + 1\n")
    assert main([*args, "ci"]) == 1
    assert "test_other" in json.loads(capsys.readouterr().out)["summary"]["commands"][0]["output"]


@pytest.mark.parametrize("changed", ["conftest.py", "pyproject.toml", "uv.lock", "deleted.py", "unmapped.py"])
def test_uncertain_changes_run_original_suite(repo: Repo, monkeypatch: pytest.MonkeyPatch, changed: str) -> None:
    _project(repo, monkeypatch)
    repo.write("unmapped.py", "VALUE = 3\n")
    result, = run_commands(load_config(repo.root), "hook", {"price.py", changed} if changed == "unmapped.py" else {changed})
    assert not result.ok and "test_other" in result.output


def test_docs_and_changed_test_file(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(repo, monkeypatch)
    config = load_config(repo.root)
    assert not run_commands(config, "hook", {"README.md"})
    result, = run_commands(config, "hook", {"tests/test_invoice.py"})
    assert result.ok and "pytest 选中 1/2" in result.selection
    repo.write("pytest.ini", "[pytest]\naddopts = --doctest-modules\n")
    assert not run_commands(config, "hook", {"README.md"})[0].ok


def test_verified_command_and_custom_wrapper(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(repo, monkeypatch)
    repo.write("suite.sh", 'exec python3 -m pytest -q "$@"\n')
    repo.configure(NO_RUFF + SUITE.replace("python3 -m pytest -x -q", "sh suite.sh"))
    assert not run_commands(load_config(repo.root), "hook", {"price.py"})[0].ok
    with (repo.root / "engine.toml").open("a") as stream:
        stream.write("pytest_select = true\n")
    assert run_commands(load_config(repo.root), "hook", {"price.py"})[0].ok
    with (repo.root / "engine.toml").open("a") as stream:
        stream.write("verify = true\n")
    config = load_config(repo.root)
    assert not run_commands(config, "hook", {"price.py"})[0].ok
    assert not evidence.is_fresh(config, config.commands[0])


def test_dynamic_import_and_shared_fixture_stay_covered(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(repo, monkeypatch)
    repo.write("tests/test_dynamic.py", "from importlib import import_module\ndef test_price():\n    assert import_module('price').VALUE == 3\n")
    config = load_config(repo.root)
    result, = run_commands(config, "hook", {"price.py"})
    assert not result.ok and "pytest 选中 2/3" in result.selection
    assert "test_dynamic" in result.output
    repo.write("conftest.py", "from invoice import TOTAL as TOTAL\n")
    result, = run_commands(config, "hook", {"price.py"})
    assert not result.ok and not result.selection


def test_scoped_quick_check_runs_changed_test_outside_fallback(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(repo, monkeypatch)
    repo.write("scripts/run-tests.sh", 'exec python3 -m pytest -q "$@"\n')
    repo.configure(NO_RUFF + SUITE.replace("python3 -m pytest -x -q", "sh scripts/run-tests.sh tests/test_invoice.py") + "pytest_select = true\n")
    repo.write("tests/conftest.py", "import subprocess\n")
    repo.write("tests/__init__.py", "")
    repo.write("tests/test_consumer.py", "from tests import test_other\ndef test_consumer():\n    assert callable(test_other.test_other)\n")
    config = load_config(repo.root)
    changed = {"tests/test_other.py"}
    result, = run_commands(config, "hook", changed)
    assert not result.ok and "pytest 选中 2/3" in result.selection
    assert "tests/test_other.py::test_other" in result.output and "tests/test_consumer.py" in result.output
    for mixed in ("price.py", "tests/conftest.py"):
        result, = run_commands(config, "hook", changed | {mixed})
        assert not result.ok and "pytest 选中 3/3" in result.selection
    repo.write("tests/test_another_consumer.py", "from invoice import TOTAL\ndef test_consumer():\n    assert TOTAL == 4\n")
    repo.write("tests/test_price.py", "from price import VALUE\ndef test_price():\n    assert VALUE == 3\n")
    result, = run_commands(config, "hook", {"price.py"})
    assert not result.ok and "pytest 选中 2/5" in result.selection
    assert "tests/test_price.py::test_price" in result.output
    result, = run_commands(config, "hook", {"tests/conftest.py"})
    assert result.ok and not result.selection


def test_doctest_in_invocation_checks_staged_docs(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=":")
    repo.configure(NO_RUFF + SUITE.replace("-x -q", "-q --doctest-glob='*.md'").replace('files = ["**/*.py"]', 'pytest_select = true'))
    repo.write("example.md", ">>> 1 + 1\n2\n")
    repo.commit_all()
    repo.write("example.md", ">>> 1 + 1\n3\n")
    config = load_config(repo.root)
    for gate in ("hook", "ci"):
        result, = run_commands(config, gate, {"example.md"})
        assert not result.ok and "example.md" in result.output
    repo.git("add", "example.md")
    repo.write("example.md", ">>> 1 + 1\n2\n")
    assert main(["check", "--root", str(repo.root), "--gate", "commit"]) == 1
