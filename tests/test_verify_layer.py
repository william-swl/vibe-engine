from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import evidence, hook
from vibe_engine.cli import main
from vibe_engine.config import ConfigError, load_config
from vibe_engine.runner import run_check

SLOW = """
[[command]]
name = "export"
feature = "report export"
run = "test -f out.txt"
gates = ["commit", "ci"]
files = ["scripts/export.py", "src/report/**"]
verify = true
"""


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def payload(repo: Repo, session: str, event: str) -> str:
    return json.dumps({"cwd": str(repo.root), "session_id": session, "hook_event_name": event})


def project(repo: Repo, extra: str = SLOW) -> None:
    repo.configure(NO_RUFF + extra)
    repo.write("scripts/export.py", "print(1)\n")
    repo.write("src/report/a.py", "x = 1\n")
    repo.write("out.txt", "ok\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()


def test_verify_true_needs_files(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[[command]]\nname = "a"\nrun = "true"\nverify = true\n')
    with pytest.raises(ConfigError):
        load_config(repo.root)


def test_verify_writes_a_record_that_goes_stale_when_a_covered_file_changes(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project(repo)
    config = load_config(repo.root)
    command = config.commands[0]
    assert not evidence.is_fresh(config, command)
    assert cli(repo, "verify", "export") == 0
    assert evidence.is_fresh(config, command)
    repo.write("src/report/a.py", "x = 2\n")
    assert not evidence.is_fresh(config, command)
    repo.write("src/report/a.py", "x = 1\n")
    assert evidence.is_fresh(config, command)
    repo.write("unrelated.txt", "no\n")
    assert evidence.is_fresh(config, command)


@pytest.mark.parametrize("change", ["unstaged", "staged", "untracked", "deleted"])
def test_verify_needed_lists_only_pending_commands_for_git_changes(
    repo: Repo, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    batch = '\n[[command]]\nname = "tests"\nrun = "sh scripts/run-tests.sh"\nfiles = ["src/**"]\n'
    repo.write("scripts/run-tests.sh", 'test "$#" -gt 0 || touch ran\n')
    member = SLOW.replace("test -f out.txt", "sh scripts/run-tests.sh tests/test_export.py")
    project(repo, member.replace("files =", 'pytest_batch = "tests"\nfiles =') + batch)
    capsys.readouterr()
    assert cli(repo, "verify", "--needed") == 0
    empty = "当前改动没有待验证的功能命令。"
    assert capsys.readouterr().out.splitlines() == [empty]
    assert cli(repo, "verify", "export") == 0
    capsys.readouterr()
    if change == "deleted":
        (repo.root / "src/report/a.py").unlink()
    else:
        name = "src/report/new.py" if change == "untracked" else "src/report/a.py"
        repo.write(name, "x = 2\n")
        if change == "staged":
            repo.git("add", name)
    assert cli(repo, "verify", "--needed") == 0
    assert capsys.readouterr().out.splitlines() == ["export（report export）：待验证 → vibe-engine verify export"]
    assert not (repo.root / "ran").exists()
    config = load_config(repo.root)
    assert not evidence.is_fresh(config, config.commands[0])
    assert cli(repo, "verify", "export") == 0
    capsys.readouterr()
    assert cli(repo, "verify", "--needed") == 0
    assert capsys.readouterr().out.splitlines() == [empty]
    assert cli(repo, "verify", "--needed", "--verbose") == 0
    assert capsys.readouterr().out.splitlines() == ["export（report export）：已覆盖且有效", empty]


def test_verify_needed_explicit_paths_replace_git_changes(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    project(repo)
    monkeypatch.chdir(repo.root)
    repo.write("unrelated.txt", "untracked\n")
    capsys.readouterr()
    assert cli(repo, "verify", "--needed", "--path", "unrelated.txt", "--path", "./src/report/removed.py") == 0
    assert capsys.readouterr().out.splitlines() == ["export（report export）：待验证 → vibe-engine verify export"]
    path = repo.write("src/report/a.py", "x = 2\n")
    assert cli(repo, "verify", "--needed", "--path", str(path)) == 0
    assert "待验证 → vibe-engine verify export" in capsys.readouterr().out
    assert cli(repo, "verify", "--needed", "--path", "unrelated.txt") == 0
    assert capsys.readouterr().out.splitlines() == ["当前改动没有待验证的功能命令。"]


def test_verify_needed_without_git_queries_all_verifications_without_running_them(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    target = repo.configure(NO_RUFF + SLOW.replace("test -f out.txt", "touch ran"))
    before = target.read_bytes()
    assert cli(repo, "verify", "--needed") == 0
    assert capsys.readouterr().out.splitlines() == ["export（report export）：待验证 → vibe-engine verify export"]
    assert not (repo.root / "ran").exists()
    assert not (repo.root / ".engine").exists()
    assert target.read_bytes() == before


def test_a_failing_verify_writes_no_record(repo: Repo) -> None:
    project(repo, SLOW.replace("test -f out.txt", "false"))
    assert cli(repo, "verify", "export") == 1
    assert evidence.load(repo.root, "export") is None


def test_the_record_is_ignored_by_git(repo: Repo) -> None:
    project(repo)
    cli(repo, "verify", "export")
    assert list((repo.root / ".engine/evidence").glob("export-*.json"))
    assert "evidence/" in (repo.root / ".engine/.gitignore").read_text(encoding="utf-8")
    assert ".engine/evidence" not in repo.git("status", "--porcelain")


def test_stop_hook_blocks_covered_edits_until_verified_and_again_after_another_edit(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project(repo)
    hook.prompt(payload(repo, "v1", "UserPromptSubmit"))
    repo.write("src/report/a.py", "x = 2\n")
    assert hook.stop(payload(repo, "v1", "Stop")) == hook.BLOCK
    assert "vibe-engine verify export" in capsys.readouterr().err
    assert cli(repo, "verify", "export") == 0
    capsys.readouterr()
    assert hook.stop(payload(repo, "v1", "Stop")) == 0
    hook.prompt(payload(repo, "v2", "UserPromptSubmit"))
    repo.write("src/report/a.py", "x = 3\n")
    assert hook.stop(payload(repo, "v2", "Stop")) == hook.BLOCK


def test_stop_hook_ignores_edits_outside_the_covered_files(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    project(repo)
    hook.prompt(payload(repo, "v3", "UserPromptSubmit"))
    repo.write("docs/readme.md", "hi\n")
    capsys.readouterr()
    assert hook.stop(payload(repo, "v3", "Stop")) == 0


def test_fast_verify_commands_run_in_the_hook_and_leave_a_record(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project(repo, SLOW.replace('gates = ["commit", "ci"]', 'gates = ["hook", "commit", "ci"]'))
    hook.prompt(payload(repo, "v4", "UserPromptSubmit"))
    repo.write("src/report/a.py", "x = 9\n")
    assert hook.stop(payload(repo, "v4", "Stop")) == 0
    assert evidence.is_fresh(load_config(repo.root), load_config(repo.root).commands[0])


def test_verify_timeout_requires_current_evidence(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    command = SLOW.replace('gates = ["commit", "ci"]', 'gates = ["hook"]\ntimeout = 1')
    project(repo, command.replace("test -f out.txt", "sleep 5"))
    hook.prompt(payload(repo, "timeout", "UserPromptSubmit"))
    repo.write("src/report/a.py", "x = 9\n")
    assert hook.stop(payload(repo, "timeout", "Stop")) == hook.BLOCK
    assert "engine:unverified" in capsys.readouterr().err


def test_ci_gate_runs_a_verify_command_even_without_the_ci_gate_listed(repo: Repo) -> None:
    project(repo, SLOW.replace('gates = ["commit", "ci"]', 'gates = ["commit"]').replace("test -f out.txt", "false"))
    result = run_check(load_config(repo.root), "ci")
    assert not result.ok and result.commands[0].name == "export"


@pytest.mark.parametrize("gates", ['["hook", "commit", "ci"]', '["ci"]', '["commit"]'])
def test_deferred_verification_requires_commit_and_ci_without_stop(repo: Repo, gates: str) -> None:
    config = SLOW.replace('["commit", "ci"]', gates)
    repo.configure(NO_RUFF + config + "defer_to_commit = true\n")
    with pytest.raises(ConfigError, match="defer_to_commit"):
        load_config(repo.root)


def test_deferred_verification_runs_automatically_and_reuses_the_same_candidate(
    repo: Repo, capsys: pytest.CaptureFixture[str],
) -> None:
    command = SLOW.replace("test -f out.txt", "grep -q good src/report/a.py && echo ran")
    project(repo, command + "defer_to_commit = true\n")
    hook.prompt(payload(repo, "deferred", "UserPromptSubmit"))
    repo.write("src/report/a.py", "good\n")
    repo.git("add", "src/report/a.py")
    capsys.readouterr()
    assert hook.stop(payload(repo, "deferred", "Stop")) == 0
    assert evidence.load(repo.root, "export") is None
    capsys.readouterr()
    assert cli(repo, "verify", "--needed") == 0
    assert capsys.readouterr().out.splitlines() == ["export（report export）：提交时自动验证"]
    assert cli(repo, "verify", "export") == 0
    repo.write("src/report/a.py", "unstaged\n")
    capsys.readouterr()
    assert cli(repo, "check", "--gate", "commit", "--format", "json") == 0
    result = json.loads(capsys.readouterr().out)["summary"]["commands"][0]
    assert result["output"] == "ran"
    assert cli(repo, "check", "--gate", "commit", "--format", "json") == 0
    result = json.loads(capsys.readouterr().out)["summary"]["commands"][0]
    assert result["reused_evidence"]
    assert cli(repo, "check", "--gate", "ci") == 1
    repo.git("add", "src/report/a.py")
    assert cli(repo, "check", "--gate", "commit") == 1
    repo.write("src/report/a.py", "good = 2\n")
    repo.git("add", "src/report/a.py")
    capsys.readouterr()
    assert cli(repo, "check", "--gate", "commit", "--format", "json") == 0
    result = json.loads(capsys.readouterr().out)["summary"]["commands"][0]
    assert not result["reused_evidence"]
    assert result["output"] == "ran"


def test_commit_retry_runs_failed_command_and_reuses_successful_sibling(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    verified = SLOW.replace("test -f out.txt", "echo first")
    flaky = SLOW.replace('name = "export"', 'name = "second"').replace(
        'run = "test -f out.txt"', """run = 'test "$CHECK_RESULT" = ready'""",
    )
    project(repo, verified + "defer_to_commit = true\n" + flaky + "defer_to_commit = true\n")
    repo.write("src/report/a.py", "x = 2\n")
    repo.git("add", "src/report/a.py")
    repo.write("src/report/a.py", "x = 3\n")
    capsys.readouterr()
    monkeypatch.setenv("CHECK_RESULT", "failed")
    assert cli(repo, "check", "--gate", "commit", "--format", "json") == 1
    first, second = json.loads(capsys.readouterr().out)["summary"]["commands"]
    assert first["ok"] and not second["ok"]
    assert evidence.load(repo.root, "second") is None
    monkeypatch.setenv("CHECK_RESULT", "ready")
    assert cli(repo, "check", "--gate", "commit", "--format", "json") == 0
    first, second = json.loads(capsys.readouterr().out)["summary"]["commands"]
    assert first["reused_evidence"] and not second["reused_evidence"]
    assert evidence.load(repo.root, "second") is not None


def test_verify_add_runs_the_command_first_and_registers_it(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(NO_RUFF)
    repo.write("tool.py", "print(1)\n")
    assert cli(repo, "verify", "tool", "--add", "--run", "false", "--files", "tool.py") == 1
    assert "[[command]]" not in (repo.root / "engine.toml").read_text(encoding="utf-8")
    assert cli(repo, "verify", "tool", "--add", "--run", "true", "--files", "tool.py", "--feature", "tool") == 0
    command = load_config(repo.root).commands[0]
    assert command.verify and command.gates == ("hook", "commit", "ci") and command.feature == "tool"
    assert evidence.is_fresh(load_config(repo.root), command)
    assert cli(repo, "verify", "tool", "--add", "--run", "true", "--files", "tool.py") == 2


def test_add_rejects_empty_coverage_before_running(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    target = repo.configure(NO_RUFF)
    original = target.read_bytes()
    repo.write("actual.txt", "input")
    assert cli(repo, "verify", "tool", "--add", "--run", "touch ran", "--files", "actaul.txt") == 1
    message = capsys.readouterr().out
    assert "没有匹配到文件" in message and "actaul.txt" in message
    assert target.read_bytes() == original
    assert not (repo.root / "ran").exists()
    assert evidence.load(repo.root, "tool") is None


def test_coverage_requires_one_file_across_all_patterns(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    repo.write("actual.txt", "")
    assert cli(repo, "verify", "tool", "--add", "--run", "true", "--files", "future/**", "actual.txt") == 0
    config = load_config(repo.root)
    assert evidence.is_fresh(config, config.commands[0])
    (repo.root / "actual.txt").unlink()
    assert not evidence.is_fresh(config, config.commands[0])
    assert cli(repo, "verify", "tool") == 1
    result = run_check(config, "ci")
    assert not result.ok and "没有匹配到文件" in result.commands[0].output
    assert not evidence.is_fresh(config, config.commands[0])
    repo.write("future/input.txt", "new")
    assert cli(repo, "verify", "tool") == 0
    assert evidence.is_fresh(config, config.commands[0])


def test_verification_is_bound_to_content_not_time(repo: Repo) -> None:
    project(repo)
    cli(repo, "verify", "export")
    config = load_config(repo.root)
    path = repo.root / "src/report/a.py"
    later = time.time() + 1000
    import os

    os.utime(path, (later, later))
    assert evidence.is_fresh(config, config.commands[0])


def test_duplicate_command_names_are_rejected(repo: Repo) -> None:
    repo.configure(NO_RUFF + SLOW + SLOW)
    with pytest.raises(ConfigError, match="名称重复：export"):
        load_config(repo.root)


def test_verify_add_covers_config_and_accumulates_files(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    repo.write("tool.py", "print(1)\n")
    assert cli(repo, "verify", "tool", "--add", "--run", "true", "--files", "tool.py", "--files", "engine.toml") == 0
    config = load_config(repo.root)
    command = config.commands[0]
    assert command.files == ("tool.py", "engine.toml")
    assert evidence.is_fresh(config, command)


def test_verify_add_restores_config_if_final_configuration_fails(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    target = repo.root / "engine.toml"
    original = target.read_bytes()
    run = "! grep -q '^name = ' engine.toml"
    assert cli(repo, "verify", "tool", "--add", "--run", run, "--files", "engine.toml") == 1
    assert target.read_bytes() == original



def test_verify_needed_accepts_an_absolute_path_through_a_directory_symlink(
    repo: Repo, capsys: pytest.CaptureFixture[str],
) -> None:
    project(repo)
    alias = repo.root.parent / f"{repo.root.name}-alias"
    alias.symlink_to(repo.root / "src", target_is_directory=True)
    capsys.readouterr()
    assert cli(repo, "verify", "--needed", "--path", str(alias / "report/a.py")) == 0
    assert capsys.readouterr().out.splitlines() == ["export（report export）：待验证 → vibe-engine verify export"]


@pytest.fixture
def _batch5_managed_evidence(repo: Repo) -> tuple[Path, Path, Path]:
    project(repo)
    checkout = repo.root.parent / f"{repo.root.name}-linked"
    alias = checkout.with_name(f"{checkout.name}-alias")
    repo.git("worktree", "add", "--detach", str(checkout), "HEAD")
    alias.symlink_to(checkout, target_is_directory=True)
    admin = Path(Repo(checkout).git("rev-parse", "--absolute-git-dir"))
    (admin / "vibe-engine-task-id").touch()
    return checkout, alias, admin


def test_managed_evidence_from_a_symlinked_root_is_tracked_and_discarded_under_lock(
    _batch5_managed_evidence: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout, alias, admin = _batch5_managed_evidence
    config = load_config(checkout)
    command, = config.commands
    checked = evidence.digest(config, command)
    evidence.write(config, command, "ok", 0.0, checked, alias)
    manifest = admin / evidence.GENERATED_MANIFEST
    known = json.loads(manifest.read_text())
    assert len(known) == 1 and evidence.generated(alias, admin) == known
    name, = known
    load = evidence.load

    def load_under_lock(root: Path, command_name: str) -> dict | None:
        with pytest.raises(ConfigError, match="另一个项目操作"), evidence.locked(admin):
            pass
        return load(root, command_name)

    monkeypatch.setattr(evidence, "load", load_under_lock)
    assert evidence.settle(config, command, checked, False, False, "failed", 0.0, alias) is None
    assert not (checkout / evidence.EVIDENCE_DIR / name).exists()
    assert json.loads(manifest.read_text()) == {}


@pytest.mark.parametrize("missing", ["record", "manifest"])
def test_generated_evidence_tolerates_concurrent_deletion(
    _batch5_managed_evidence: tuple[Path, Path, Path], missing: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout, _, admin = _batch5_managed_evidence
    config = load_config(checkout)
    command, = config.commands
    evidence.write(config, command, "ok", 0.0, evidence.digest(config, command))
    name, = evidence.generated(checkout, admin)
    if missing == "record":
        target = checkout.resolve() / evidence.EVIDENCE_DIR / name
        read_bytes = Path.read_bytes

        def read_without_record(path: Path) -> bytes:
            if path == target:
                path.unlink()
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", read_without_record)
    else:
        target = admin / evidence.GENERATED_MANIFEST
        read_text = Path.read_text

        def read_without_manifest(path: Path, *args, **kwargs) -> str:
            if path == target:
                path.unlink()
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_without_manifest)
    assert evidence.generated(checkout, admin) == {}
    assert not target.exists()
