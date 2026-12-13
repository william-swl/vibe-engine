from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import Repo

from vibe_engine import agents, install_state, scaffold
from vibe_engine.cli import main
from vibe_engine.files import git


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def test_uninstall_previews_then_removes_setup_and_purges_data(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q")
    repo.write("a.py", "x = 1\n")
    assert cli(repo, "init", "--no-baseline") == 0
    assert cli(repo, "baseline") == 0
    paths = [install_state.STATE, install_state.WORKFLOW, install_state.SHARED_HOOK, *install_state.DATA]
    before = {name: (repo.root / name).read_bytes() for name in paths}
    capsys.readouterr()
    assert cli(repo, "uninstall", "--purge") == 0
    preview = capsys.readouterr().out
    assert "添加 --yes 执行" in preview
    assert all(name in preview for name in paths if name != install_state.STATE)
    assert repo.git("config", "core.hooksPath") == ".githooks"
    assert {name: (repo.root / name).read_bytes() for name in paths} == before

    assert cli(repo, "uninstall", "--yes") == 0
    assert git(repo.root, "config", "--get", "core.hooksPath").returncode == 1
    assert all((repo.root / name).read_bytes() == before[name] for name in install_state.DATA)
    for name in (*install_state.HOOKS, *install_state.SKILLS, install_state.WORKFLOW, install_state.SHARED_HOOK):
        assert not (repo.root / name).exists()

    assert cli(repo, "uninstall", "--purge", "--yes") == 0
    assert not any((repo.root / name).exists() for name in paths)
    assert not (repo.root / ".engine").exists()
    assert cli(repo, "uninstall", "--purge", "--yes") == 0
    assert (repo.root / "a.py").read_text(encoding="utf-8") == "x = 1\n"


def test_purge_preserves_edits_to_generated_data(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli(repo, "init", "--baseline") == 0
    paths = [repo.root / key for key in install_state.DATA]
    edited = {path: path.read_bytes() + b"\r\n" for path in paths}
    for path, content in edited.items():
        path.write_bytes(content)
    for args in ((), ("--yes",), ("--yes",)):
        assert cli(repo, "uninstall", "--purge", *args) == 0
        output = capsys.readouterr().out
        assert all(f"保留 {key}：接入之后有修改" in output for key in install_state.DATA)
        assert {path: path.read_bytes() for path in paths} == edited


def test_purge_restores_user_baseline_after_reset(repo: Repo) -> None:
    assert cli(repo, "init", "--baseline") == 0
    path = repo.root / ".engine/baseline.json"
    edited = path.read_bytes() + b"\r\n"
    path.write_bytes(edited)
    assert cli(repo, "baseline", "--reset") == 0
    assert path.read_bytes() != edited
    for _ in range(2):
        assert cli(repo, "uninstall", "--purge", "--yes") == 0
        assert path.read_bytes() == edited


def test_uninstall_preserves_unrelated_settings_and_restores_overwritten_files(repo: Repo) -> None:
    before = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "first"}]}], "SessionStart": []}}
    path = repo.write(".claude/settings.json", json.dumps(before))
    workflow = repo.write(install_state.WORKFLOW, "name: my-existing-workflow\n")
    old_skill = repo.write(agents.skill_path(agents.CLAUDE, "correction-to-rule"), "My original skill\n")
    old_skill.chmod(0o600)
    config = repo.write("engine.toml", scaffold.render_config("minimal"))
    own_config = config.read_bytes()
    feature_map = repo.write(install_state.FEATURE_MAP, "# My features\n")
    assert cli(repo, "init", "--agents", "claude", "--force") == 0
    settings = json.loads(path.read_text(encoding="utf-8"))
    local = {"type": "command", "command": "second"}
    settings["hooks"]["Stop"][1]["hooks"].append(local)
    settings["permissions"] = {"allow": ["Read"]}
    path.write_text(json.dumps(settings), encoding="utf-8")
    assert cli(repo, "init", "--agents", "claude") == 0

    assert cli(repo, "uninstall", "--purge", "--yes") == 0
    before["hooks"]["Stop"].append({"hooks": [local]})
    before["permissions"] = {"allow": ["Read"]}
    assert json.loads(path.read_text(encoding="utf-8")) == before
    assert workflow.read_text(encoding="utf-8") == "name: my-existing-workflow\n"
    assert old_skill.read_text(encoding="utf-8") == "My original skill\n"
    assert old_skill.stat().st_mode & 0o777 == 0o600
    assert cli(repo, "uninstall", "--purge", "--yes") == 0
    assert config.read_bytes() == own_config
    assert feature_map.read_text(encoding="utf-8") == "# My features\n"


def test_uninstall_preserves_new_workflow_edits_and_new_git_hooks(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.git("init", "-q")
    assert cli(repo, "init") == 0
    workflow = repo.write(install_state.WORKFLOW, "name: custom\n")
    new_hook = repo.write(".githooks/pre-push", "#!/bin/sh\nexit 0\n")
    new_hook.chmod(0o755)
    assert cli(repo, "uninstall", "--yes") == 0
    output = capsys.readouterr().out
    assert f"保留 {install_state.WORKFLOW}" in output
    assert "保留 core.hooksPath" in output
    assert repo.git("config", "core.hooksPath") == ".githooks"
    assert workflow.read_text(encoding="utf-8") == "name: custom\n"
    assert new_hook.is_file()
    assert not (repo.root / install_state.SHARED_HOOK).exists()


def test_uninstall_removes_local_pre_commit_without_disabling_other_hooks(repo: Repo) -> None:
    repo.git("init", "-q")
    custom = repo.write(".git/hooks/pre-push", "#!/bin/sh\nexit 0\n")
    custom.chmod(0o755)
    assert cli(repo, "init") == 0
    managed = repo.root / ".git/hooks/pre-commit"
    assert managed.read_text(encoding="utf-8") == scaffold.GIT_HOOK
    assert cli(repo, "uninstall", "--yes") == 0
    assert not managed.exists()
    assert custom.is_file()
    assert git(repo.root, "config", "--get", "core.hooksPath").returncode == 1


@pytest.mark.parametrize("mypy_enabled", [False, True])
def test_uninstall_without_receipt_removes_only_recognizable_setup(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mypy_enabled: bool,
) -> None:
    repo.git("init", "-q")
    if mypy_enabled:
        repo.configure('[mypy]\nenabled = true\n')
        repo.write("requirements-dev.txt", "mypy\n")
    assert cli(repo, "init", "--advanced", "--agents", "claude,codex") == 0
    (repo.root / install_state.STATE).unlink()
    settings = repo.root / ".claude/settings.json"
    value = json.loads(settings.read_text(encoding="utf-8"))
    value["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "echo vibe-engine hook stop"}]})
    settings.write_text(json.dumps(value), encoding="utf-8")
    unrelated = repo.write(".github/workflows/ci.yml", "name: ci\n")
    user = tmp_path / "user"
    user.mkdir()
    global_hooks = user / "settings.json"
    global_hooks.write_bytes(settings.read_bytes())
    original = global_hooks.read_bytes()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(user))
    assert cli(repo, "uninstall", "--yes") == 0
    assert json.loads(settings.read_text(encoding="utf-8"))["hooks"] == {
        "Stop": [{"hooks": [{"type": "command", "command": "echo vibe-engine hook stop"}]}],
    }
    assert global_hooks.read_bytes() == original
    assert not (repo.root / agents.HOOK_FILES[agents.CODEX]).exists()
    assert unrelated.read_text(encoding="utf-8") == "name: ci\n"
    assert not (repo.root / install_state.WORKFLOW).exists()
    assert repo.git("config", "core.hooksPath") == ".githooks"


@pytest.mark.parametrize("edited", [False, True])
def test_uninstall_in_fresh_clone_recognizes_generated_dependency_workflow(repo: Repo, edited: bool) -> None:
    repo.git("init", "-b", "main")
    repo.configure('[git_workflow]\nmode = "pr"\n')
    repo.write("uv.lock", "")
    assert cli(repo, "init", "--advanced", "--no-baseline") == 0
    workflow = repo.root / install_state.WORKFLOW
    assert "astral-sh/setup-uv@" in workflow.read_text()
    assert "vibe-engine deps prepare" in workflow.read_text()
    if edited:
        workflow.write_text(workflow.read_text().replace("vibe-engine deps prepare", "vibe-engine deps prepare --root backend"))
    original = workflow.read_bytes()
    repo.git("-c", "core.hooksPath=/dev/null", "add", ".")
    repo.git("-c", "core.hooksPath=/dev/null", "commit", "-m", "add workflow")
    destination = repo.root.with_name(repo.root.name + "-fresh")
    repo.git("clone", str(repo.root), str(destination))
    assert not (destination / install_state.STATE).exists()
    assert cli(Repo(destination), "uninstall", "--yes") == 0
    copied = destination / install_state.WORKFLOW
    if edited:
        assert copied.read_bytes() == original
    else:
        assert not copied.exists()


@pytest.mark.parametrize("local_generated", [True, False])
def test_legacy_uninstall_previews_generated_commit_msg_and_preserves_custom_data(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    local_generated: bool,
) -> None:
    repo.git("init", "-q")
    generated = scaffold._template("commit-msg")
    shared = repo.write(install_state.SHARED_COMMIT_MSG, "my hook\n" if local_generated else generated)
    local = repo.write(".git/hooks/commit-msg", generated if local_generated else "my hook\n")
    owned, custom = (local, shared) if local_generated else (shared, local)
    value = {"description": "custom text", "other": 1, "hooks": agents.project_groups(agents.CODEX)}
    settings = repo.write(agents.HOOK_FILES[agents.CODEX], json.dumps(value))
    assert cli(repo, "uninstall") == 0
    label = str(local) if local_generated else install_state.SHARED_COMMIT_MSG
    assert f"删除 {label}" in capsys.readouterr().out
    assert owned.read_text() == generated and json.loads(settings.read_text()) == value
    assert cli(repo, "uninstall", "--yes") == 0
    assert not owned.exists() and custom.read_text() == "my hook\n"
    assert json.loads(settings.read_text()) == {"description": "custom text", "other": 1}


def test_uninstall_does_not_follow_linked_workflow(repo: Repo) -> None:
    repo.git("init", "-q")
    assert cli(repo, "init") == 0
    other = repo.write("other.yml", "name: keep\n")
    managed = repo.root / install_state.WORKFLOW
    managed.unlink()
    managed.symlink_to(other)
    assert cli(repo, "uninstall", "--purge", "--yes") == 0
    assert managed.is_symlink()
    assert other.read_text(encoding="utf-8") == "name: keep\n"


def test_legacy_purge_keeps_data_with_unknown_origin(repo: Repo) -> None:
    repo.git("init", "-q")
    feature_map = repo.write(install_state.FEATURE_MAP, "# Unrelated project feature map\n")
    assert cli(repo, "uninstall", "--purge", "--yes") == 0
    assert feature_map.read_text(encoding="utf-8") == "# Unrelated project feature map\n"


def test_purge_does_not_claim_baseline_that_init_did_not_write(repo: Repo) -> None:
    assert cli(repo, "init", "--no-baseline") == 0
    assert not (repo.root / ".engine/baseline.json").exists()
    baseline = repo.write(".engine/baseline.json", "copied baseline\n")
    assert cli(repo, "uninstall", "--purge", "--yes") == 0
    assert baseline.read_text(encoding="utf-8") == "copied baseline\n"


def test_uninstall_preserves_hook_path_for_a_custom_symlink(repo: Repo) -> None:
    repo.git("init", "-q")
    assert cli(repo, "init") == 0
    custom = repo.write("custom-hook", "#!/bin/sh\nexit 0\n")
    custom.chmod(0o755)
    managed = repo.root / install_state.SHARED_HOOK
    managed.unlink()
    managed.symlink_to(custom)
    assert cli(repo, "uninstall", "--yes") == 0
    assert repo.git("config", "core.hooksPath") == ".githooks"
    assert managed.resolve() == custom.resolve()


def test_uninstall_after_staging_setup_removes_hook_and_index_entries(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q", "-b", "main")
    repo.write("a.py", "x = 1\n")
    repo.commit_all()
    assert cli(repo, "init", "--yes", "--no-commands", "--no-baseline", "--agents", "claude") == 0
    repo.git("add", "-A")
    capsys.readouterr()
    assert cli(repo, "uninstall", "--yes") == 0
    out = capsys.readouterr().out
    assert "已由 Git 跟踪" not in out
    assert not (repo.root / install_state.SHARED_HOOK).exists()
    assert git(repo.root, "config", "--get", "core.hooksPath").returncode == 1
    staged = repo.git("status", "--porcelain").splitlines()
    assert staged and not [line for line in staged if not (repo.root / line[3:]).exists()], staged


def test_uninstall_keeps_a_committed_shared_hook(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q", "-b", "main")
    repo.write("a.py", "x = 1\n")
    assert cli(repo, "init", "--yes", "--no-commands", "--no-baseline", "--agents", "claude") == 0
    repo.git("add", "-A")
    repo.git("-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "base")
    capsys.readouterr()
    assert cli(repo, "uninstall", "--yes") == 0
    assert "保留 .githooks/pre-commit：已由 Git 跟踪。" in capsys.readouterr().out
    assert (repo.root / install_state.SHARED_HOOK).is_file()
