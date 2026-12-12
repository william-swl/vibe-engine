from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import evidence, git_workflow, hook, loosening, onboarding
from vibe_engine.checks.ruff import selector_covers
from vibe_engine.cli import main
from vibe_engine.config import load_config, parse_config
from vibe_engine.guard import run_guard
from vibe_engine.runner import run_commands


@pytest.mark.parametrize(("selector", "code", "covered"), [
    ("B", "BLE001", False), ("S", "SIM", False), ("A", "ANN001", False),
    ("E", "EM101", False), ("F", "FBT001", False), ("B", "B9", True),
    ("BLE", "BLE001", True), ("PLE", "PLE1205", True), ("E9", "E999", True),
    ("ALL", "ANN201", True),
])
def test_ruff_selector_respects_the_letter_boundary(selector: str, code: str, covered: bool) -> None:
    assert selector_covers(selector, code) is covered


def test_wizard_enables_ble_even_when_b_is_selected(repo: Repo) -> None:
    repo.write("example.py", "value = 1\n")
    assert main(["init", "--root", str(repo.root), "--agents", "claude", "--yes"]) == 0
    assert "BLE001" in load_config(repo.root).ruff_extend_select


@pytest.mark.parametrize(("selector", "enabled"), [("A", False), ("ALL", True)])
def test_onboarding_uses_ruff_selectors(repo: Repo, selector: str, enabled: bool) -> None:
    repo.configure(f'[ruff]\nselect = ["{selector}"]\n[mypy]\nenabled = true\n')
    config = load_config(repo.root)
    assert onboarding.signature_checks_enabled(config) is enabled
    tasks = onboarding.tasks(config, has_baseline=True, python_files=True, include_ci=False)
    assert any("ANN001" in task.text for task in tasks) is not enabled


def test_guard_and_stop_accept_a_new_ble_baseline(repo: Repo) -> None:
    text = '[ruff]\nselect = ["F", "E9", "B", "PLE"]\n'
    repo.configure(text)
    repo.write("example.py", "try:\n    int('x')\nexcept Exception:\n    pass\n")
    assert main(["baseline", "--root", str(repo.root)]) == 0
    repo.commit_all()
    repo.configure(text + 'extend_select = ["BLE001"]\n')
    assert main(["baseline", "--root", str(repo.root), "--rule", "ruff:BLE001"]) == 0
    assert run_guard(repo.root, "HEAD")[0]
    assert hook.stop(json.dumps({"cwd": str(repo.root), "session_id": "ble"})) == 0


@pytest.mark.parametrize("worktree", [False, True])
def test_edit_checks_the_target_repository(tmp_path: Path, capsys: pytest.CaptureFixture[str], worktree: bool) -> None:
    main_repo = Repo(tmp_path / "main")
    target = Repo(tmp_path / "target")
    config = NO_RUFF + '\n[hook]\non_edit = "hard"\n[[banned]]\napi = "print"\nwhy = "use logging"\ninstead = "logging"\n'
    config += '[[frozen]]\npaths = ["locked.py"]\nwhy = "stable"\ninstead = "add a file"\n'
    if worktree:
        main_repo.configure(config)
        assert main(["baseline", "--root", str(main_repo.root)]) == 0
        main_repo.commit_all()
        main_repo.git("worktree", "add", "--detach", str(target.root))
        cwd = main_repo.root
    else:
        target.configure(config)
        assert main(["baseline", "--root", str(target.root)]) == 0
        cwd = tmp_path
    changed = target.write("example.py", 'print("sample")\n')
    payload = {"cwd": str(cwd), "session_id": "cross-edit", "tool_input": {"file_path": str(changed)}}
    assert hook.edit(json.dumps(payload)) == hook.BLOCK
    assert "banned:print" in capsys.readouterr().err
    frozen = target.write("locked.py", "value = 1\n")
    payload["tool_input"] = {"file_path": str(frozen)}
    assert hook.edit(json.dumps(payload)) == hook.BLOCK
    assert "frozen:locked.py" in capsys.readouterr().err


@pytest.mark.parametrize("ignore", [None, "events.jsonl\n"])
def test_delivery_validation_does_not_modify_engine_ignore(repo: Repo, ignore: str | None) -> None:
    repo.configure(NO_RUFF + '\n[[command]]\nname = "proof"\nrun = "test -f sample.txt"\ngates = ["ci"]\nverify = true\nfiles = ["sample.txt"]\n')
    repo.write("sample.txt", "tracked\n")
    if ignore is not None:
        repo.write(".engine/.gitignore", ignore)
    repo.commit_all()
    head = repo.git("rev-parse", "HEAD")
    git_workflow._validate(repo.root, head, head)
    assert not repo.git("status", "--porcelain")


@pytest.mark.parametrize(("command", "files", "message"), [
    ("true", "absent.txt", "没有"),
    ("printf updated > sample.txt", "sample.txt", "验证期间"),
])
def test_validation_without_evidence_still_checks_inputs(repo: Repo, command: str, files: str, message: str) -> None:
    config = repo.configure(NO_RUFF + f'\n[[command]]\nname = "proof"\nrun = "{command}"\nverify = true\nfiles = ["{files}"]\n')
    repo.write("sample.txt", "original\n")
    repo.commit_all()
    result, = run_commands(load_config(config.parent), None, record_evidence=False)
    assert not result.ok
    assert message in result.output
    assert not (repo.root / ".engine").exists()


def test_loosening_detects_narrower_commands_and_source_roots(repo: Repo) -> None:
    command = '[[command]]\nname = "test"\nrun = "true"\ngates = ["commit", "ci"]\n'
    original = parse_config('source_roots = ["src", "."]\n' + command, repo.root)
    narrower = parse_config('source_roots = ["."]\n' + command + 'files = ["absent/**"]\n', repo.root)
    empty = parse_config('source_roots = []\n' + command, repo.root)
    reversed_roots = parse_config('source_roots = [".", "src"]\n' + command, repo.root)
    added = parse_config('source_roots = ["lib", "src", "."]\n' + command, repo.root)
    assert loosening.diff(original, narrower) == ["source_roots dropped src", "command:test restricted files"]
    assert loosening.diff(original, empty) == ["source_roots dropped src", "source_roots dropped ."]
    assert loosening.diff(original, reversed_roots) == ["source_roots changed"]
    assert loosening.diff(original, added) == []
    scoped = parse_config(command + 'files = ["src/**", "tests/**"]\n', repo.root)
    reduced = parse_config(command + 'files = ["src/**"]\n', repo.root)
    assert loosening.diff(scoped, reduced) == ["command:test restricted files"]
    recorded = parse_config(
        'source_roots = ["."]\n' + command + '[[loosened]]\nwhat = "source_roots dropped src"\n'
        'why = "moved the application"\ndate = 2026-12-03\n', repo.root
    )
    assert not loosening.unrecorded(loosening.diff(original, recorded), original, recorded)


def test_validation_without_evidence_keeps_the_previous_record(repo: Repo) -> None:
    repo.configure(NO_RUFF + '\n[[command]]\nname = "proof"\nrun = "test -f pass.flag"\n'
                   'verify = true\nfiles = ["sample.txt"]\n')
    repo.write("sample.txt", "tracked\n")
    flag = repo.write("pass.flag", "")
    repo.commit_all()
    config = load_config(repo.root)
    assert run_commands(config, None)[0].ok
    before = evidence.load(repo.root, "proof")
    assert before is not None
    flag.unlink()
    assert not run_commands(config, None, record_evidence=False)[0].ok
    assert evidence.load(repo.root, "proof") == before
