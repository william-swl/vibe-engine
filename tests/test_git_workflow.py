from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import GIT_IDENTITY, Repo
from vibe_engine.config import Config, GitWorkflow

ENGINE = (sys.executable, "-m", "vibe_engine.cli")


def run(repo: Repo, *args: str, input: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=repo.root, input=input, capture_output=True, text=True, check=False,
                          env={**os.environ, **GIT_IDENTITY, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"})


def engine(repo: Repo, *args: str, input: str | None = None, code: int = 0) -> str:
    result = run(repo, *ENGINE, *args, input=input)
    assert result.returncode == code, (result.stdout, result.stderr)
    return result.stdout + result.stderr


@pytest.fixture
def clones(tmp_path: Path) -> tuple[Repo, Repo, Repo]:
    remote = tmp_path / "remote.git"
    seed = Repo(tmp_path / "seed")
    seed.configure('[ruff]\nenabled = false\n[git_workflow]\nmode = "local"\n')
    seed.write("example.txt", "base\n")
    seed.commit_all()
    seed.git("init", "--bare", "-b", "main", str(remote))
    seed.git("remote", "add", "origin", str(remote))
    seed.git("push", "origin", "main")
    clone = tmp_path / "clone"
    seed.git("clone", str(remote), str(clone))
    return seed, Repo(clone), Repo(remote)


def advance(seed: Repo) -> str:
    seed.write("upstream.txt", "remote change\n")
    seed.commit_all("upstream")
    seed.git("push", "origin", "main")
    return seed.git("rev-parse", "HEAD")


def prepare(repo: Repo, target: Path, *, code: int = 0, session: str = "test-session") -> str:
    return engine(repo, "hook", "prepare", code=code, input=json.dumps({
        "session_id": session, "cwd": str(repo.root), "hook_event_name": "PreToolUse", "tool_name": "Edit",
        "tool_input": {"file_path": str(target)},
    }))


def start_feature(repo: Repo, name: str) -> Repo:
    path = repo.root.parent / name.replace("/", "-")
    engine(repo, "git", "start", name, "--path", str(path))
    return Repo(path)


def test_start_refreshes_remote_and_fast_forwards_main(clones: tuple[Repo, Repo, Repo]) -> None:
    seed, repo, _ = clones
    remote = advance(seed)
    assert repo.git("rev-parse", "main") != remote
    feature = start_feature(repo, "feat/new")
    assert repo.git("branch", "--show-current") == "main"
    assert feature.git("branch", "--show-current") == "feat/new"
    assert feature.git("rev-parse", "HEAD") == remote
    assert repo.git("rev-parse", "HEAD", "main", "origin/main").splitlines() == [remote] * 3
    assert (repo.root / "upstream.txt").read_text() == "remote change\n"


def test_sync_does_not_fetch_or_update_initialized_submodules(
    clones: tuple[Repo, Repo, Repo], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed, main, _ = clones
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    dep = Repo(tmp_path / "dependency")
    dep.write("number.txt", "42\n")
    dep.commit_all()
    old = dep.git("rev-parse", "HEAD")
    seed.git("submodule", "add", str(dep.root), "lib/dependency")
    seed.commit_all("add dependency")
    seed.git("push", "origin", "main")
    engine(main, "git", "sync")
    main.git("submodule", "update", "--init")
    main.git("config", "fetch.recurseSubmodules", "on-demand")
    main.git("config", "submodule.recurse", "true")
    dep.write("number.txt", "43\n")
    dep.commit_all("new dependency")
    pin = dep.git("rev-parse", "HEAD")
    Repo(seed.root / "lib/dependency").git("pull", "--ff-only")
    seed.commit_all("advance pin")
    seed.git("push", "origin", "main")
    installed = Repo(main.root / "lib/dependency")

    assert run(installed, "git", "cat-file", "-e", pin).returncode != 0
    engine(main, "git", "sync")
    assert main.git("rev-parse", "main") == seed.git("rev-parse", "HEAD")
    assert run(installed, "git", "cat-file", "-e", pin).returncode != 0
    assert installed.git("rev-parse", "HEAD") == old
    assert (installed.root / "number.txt").read_text() == "42\n"


def test_start_registers_the_policy_of_the_synced_base(clones: tuple[Repo, Repo, Repo]) -> None:
    seed, repo, _ = clones
    config = seed.root / "engine.toml"
    config.write_text(config.read_text().replace('mode = "local"', 'mode = "pr"'))
    seed.commit_all("switch remote to PR mode")
    seed.git("push", "origin", "main")

    task = start_feature(repo, "feat/switched-mode")
    task.write("new-feature.txt", "feature\n")
    task.commit_all("implement feature")

    assert "功能分支已验证" in engine(repo, "git", "finish", "feat/switched-mode")


@pytest.mark.parametrize("created", [False, True])
def test_start_recovers_only_its_own_interrupted_worktree(
    clones: tuple[Repo, Repo, Repo], monkeypatch: pytest.MonkeyPatch, created: bool,
) -> None:
    from vibe_engine import git_workflow, git_workflow_git
    from vibe_engine.config import load_config

    _, main, _ = clones
    name = "feat/interrupted"
    path = main.root.parent / "custom"
    original = git_workflow_git._run

    def interrupted(root: Path, *args: str) -> str:
        if args[:2] == ("worktree", "add"):
            if created:
                original(root, *args)
            raise KeyboardInterrupt("interrupted")
        return original(root, *args)

    with monkeypatch.context() as patch:
        patch.setattr(git_workflow_git, "_run", interrupted)
        with pytest.raises(KeyboardInterrupt, match="interrupted"):
            git_workflow.start(load_config(main.root), name, path)
    if not created:
        main.git("worktree", "add", "--lock", "--reason", "user lock", "-b", name, str(path), "main")
        assert "无法确认工作树" in engine(main, "git", "start", name, code=2)
        assert "locked user lock" in main.git("worktree", "list", "--porcelain")
    else:
        assert str(path) in engine(main, "git", "start", name)
        assert "locked" not in main.git("worktree", "list", "--porcelain")
    assert (path / "example.txt").read_text() == "base\n"


def test_deps_prepare_respects_worktree_operation_lock(clones: tuple[Repo, Repo, Repo]) -> None:
    from vibe_engine.git_workflow_git import worktree_lock

    _, main, _ = clones
    task = start_feature(main, "feat/lock")
    admin = Path(task.git("rev-parse", "--absolute-git-dir"))
    with worktree_lock(admin):
        assert "另一个项目操作" in engine(task, "deps", "prepare", code=2)
    engine(task, "deps", "prepare")


def test_parallel_features_integrate_validate_and_recover(clones: tuple[Repo, Repo, Repo]) -> None:
    _, main, _ = clones
    first = start_feature(main, "feat/first")
    second = start_feature(main, "feat/second")
    first.write("installed.txt", "installed\n")
    first.commit_all("enable feature A")
    config = second.root / "engine.toml"
    config.write_text(config.read_text() + '\n[[command]]\nname = "compatibility"\nrun = "test ! -f installed.txt || test -f adapter.txt"\n')
    second.commit_all("feature B before integration")
    installed = first.git("rev-parse", "HEAD")
    engine(main, "git", "finish", "feat/first")
    assert main.git("rev-parse", "HEAD") == installed
    assert not first.root.exists()
    assert "待交付提交未通过" in engine(main, "git", "finish", "feat/second", code=2)
    assert main.git("rev-parse", "HEAD") == installed
    assert (second.root / "installed.txt").exists()
    second.write("adapter.txt", "compatible\n")
    second.commit_all("adapt feature B")
    candidate = second.git("rev-parse", "HEAD")
    engine(main, "git", "finish", "feat/second")
    assert main.git("rev-parse", "HEAD") == candidate
    assert not second.root.exists()
    assert main.git("branch", "--list", "feat/*") == ""


def test_finish_rechecks_delivery_mode_after_integration(clones: tuple[Repo, Repo, Repo]) -> None:
    seed, main, _ = clones
    feature = start_feature(main, "feat/mode")
    feature.write("feature.txt", "feature\n")
    feature.commit_all()
    before = main.git("rev-parse", "HEAD")
    config = seed.root / "engine.toml"
    config.write_text(config.read_text().replace('mode = "local"', 'mode = "pr"'))
    seed.commit_all("require pull requests")
    seed.git("push", "origin", "main")
    assert "模式已变化" in engine(main, "git", "finish", "feat/mode", code=2)
    assert main.git("rev-parse", "HEAD") == before
    assert feature.git("branch", "--show-current") == "feat/mode"


def test_cleanup_can_retire_an_abandoned_task(clones: tuple[Repo, Repo, Repo]) -> None:
    _, main, _ = clones
    name = "feat/abandon"
    task = start_feature(main, name)
    base = task.git("rev-parse", "HEAD")
    assert "尚无已确认的交付" in engine(main, "git", "cleanup", name, code=1)
    assert task.root.is_dir()
    main.git("worktree", "remove", str(task.root))
    engine(main, "git", "cleanup", name, code=1)
    assert main.git("rev-parse", name) == base
    main.git("branch", "-d", name)
    private = task.write("notes.txt", "user-owned path")
    engine(main, "git", "cleanup", name, code=1)
    assert private.read_text() == "user-owned path"
    private.unlink()
    task.root.rmdir()
    assert "已清除孤立任务登记" in engine(main, "git", "cleanup", name)
    restarted = start_feature(main, name)
    assert restarted.git("rev-parse", "HEAD") == base


def test_local_finish_can_continue_without_pushing(clones: tuple[Repo, Repo, Repo]) -> None:
    _, main, remote = clones
    original = main.git("rev-parse", "main")
    first = start_feature(main, "feat/first-local")
    first.write("feature-a.txt", "first")
    first.commit_all("deliver first feature")
    delivered = first.git("rev-parse", "HEAD")
    engine(main, "git", "finish", "feat/first-local")
    assert "保留领先的本地" in engine(main, "git", "sync")
    second = start_feature(main, "feat/next-local")
    assert second.git("rev-parse", "HEAD") == delivered
    assert (second.root / "feature-a.txt").read_text() == "first"
    assert remote.git("rev-parse", "main") == original
    second.write("feature-b.txt", "second")
    second.commit_all("deliver second feature")
    tip = second.git("rev-parse", "HEAD")
    engine(main, "git", "finish", "feat/next-local", "--push")
    assert main.git("rev-parse", "main") == remote.git("rev-parse", "main") == tip
    assert not second.root.exists()


@pytest.mark.parametrize("mode", ["local", "pr"])
def test_finish_conflicts_allow_agent_to_edit_only_unmerged_files(
    clones: tuple[Repo, Repo, Repo], mode: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_EDITOR", "false")
    seed, main, remote = clones
    config = seed.root / "engine.toml"
    config.write_text(config.read_text().replace('mode = "local"', f'mode = "{mode}"') +
                      '\n[[command]]\nname = "resolution-check"\nrun = "grep -qx resolved example.txt"\n')
    seed.commit_all("configure workflow")
    seed.git("push", "origin", "main")
    main.git("pull", "--ff-only")
    feature = start_feature(main, "feat/conflict")
    feature.write("example.txt", "feature\n")
    feature.commit_all("feature change")
    before = feature.git("rev-parse", "HEAD")
    seed.write("example.txt", "upstream\n")
    seed.commit_all("upstream change")
    seed.git("push", "origin", "main")
    upstream = seed.git("rev-parse", "HEAD")

    message = engine(feature, "git", "finish", code=2)
    assert all(part in message for part in (str(feature.root), "example.txt", "git commit --no-edit", "git merge --abort"))
    assert feature.git("rev-parse", "HEAD") == before
    assert feature.git("rev-parse", "MERGE_HEAD") == upstream
    assert prepare(feature, feature.root / "example.txt") == ""
    assert "MERGE_HEAD" in prepare(feature, feature.root / "unrelated.txt", code=2)
    feature.write("example.txt", "resolved\n")
    feature.git("add", "example.txt")
    assert "MERGE_HEAD" in prepare(feature, feature.root / "example.txt", code=2)
    feature.git("commit", "--no-edit")
    assert "命令 1/1 通过" in engine(feature, "git", "finish", "--verbose")
    assert remote.git("rev-parse", "main") == upstream
    if mode == "local":
        candidate = feature.git("rev-parse", "HEAD")
        assert main.git("rev-parse", "main") == candidate
        engine(feature, "git", "finish", "--push")
        assert remote.git("rev-parse", "main") == candidate


def test_sync_preserves_dirty_and_divergent_main(clones: tuple[Repo, Repo, Repo]) -> None:
    seed, repo, _ = clones
    orig = repo.git("rev-parse", "HEAD")
    path = repo.write("example.txt", "local\n")
    remote = advance(seed)
    assert "未提交" in engine(repo, "git", "sync", code=2)
    assert repo.git("rev-parse", "HEAD") == orig
    assert path.read_text() == "local\n"
    repo.commit_all("local")
    local = repo.git("rev-parse", "HEAD")
    message = engine(repo, "git", "start", "feat/new", code=2)
    assert "已分叉" in message and remote in message and local in message
    assert repo.git("branch", "--show-current") == "main"


def test_concurrent_prepare_refreshes_once_and_rechecks_the_cached_base(
    clones: tuple[Repo, Repo, Repo],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from vibe_engine import git_workflow as workflow
    from vibe_engine.config import load_config

    _, repo, _ = clones
    repo.git("switch", "-c", "feat/parallel")
    config = load_config(repo.root)
    ready = Barrier(2)
    layout, fetch = workflow._layout, workflow._fetch
    refreshed = []

    def cold_start(config: Config) -> tuple[Path, GitWorkflow]:
        result = layout(config)
        ready.wait(timeout=5)
        return result

    def count(root: Path, policy: GitWorkflow, **kwargs: float) -> str:
        refreshed.append(policy.base_ref)
        return fetch(root, policy, **kwargs)

    monkeypatch.setattr(workflow, "_layout", cold_start)
    monkeypatch.setattr(workflow, "_fetch", count)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(workflow.prepare, config, "edit-session") for _ in range(2)]
        for job in jobs:
            job.result(timeout=10)
    assert refreshed == ["refs/heads/main"]


def test_prepare_times_out_when_another_operation_keeps_the_lock(
    clones: tuple[Repo, Repo, Repo],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe_engine import git_workflow as workflow
    from vibe_engine.config import ConfigError, load_config

    _, repo, _ = clones
    repo.git("switch", "-c", "feat/contended")
    monkeypatch.setattr(workflow, "PREPARE_BUDGET", 0.2)
    with workflow._operation(repo.root), pytest.raises(ConfigError, match="另一个项目操作"):
        workflow.prepare(load_config(repo.root), "edit-session")


def test_prepare_checks_actual_worktree_before_editing(clones: tuple[Repo, Repo, Repo], tmp_path: Path) -> None:
    seed, repo, _ = clones
    worktree = tmp_path / "desktop"
    repo.git("worktree", "add", "-b", "feat/desktop", str(worktree))
    target = worktree / "example.txt"
    remote = advance(seed)
    assert remote in prepare(repo, target, code=2)
    assert target.read_text() == "base\n"
    repo.git("switch", "-c", "feat/native", "origin/main")
    prepare(repo, repo.root / "example.txt")
    assert "未包含" in prepare(repo, target, code=2)
    engine(repo, "git", "sync")
    assert repo.git("rev-parse", "main") == remote


def test_finish_preserves_unchecked_base_with_squash_merge_options(clones: tuple[Repo, Repo, Repo]) -> None:
    _, repo, _ = clones
    feature = start_feature(repo, "feat/local")
    feature.write("feature.txt", "feature\n")
    feature.commit_all("feature")
    repo.git("commit", "--allow-empty", "-m", "chore: release marker")
    base = repo.git("rev-parse", "main")
    repo.git("switch", "--detach")
    feature.git("config", "branch.feat/local.mergeOptions", "--squash")

    engine(feature, "git", "finish")

    assert run(repo, "git", "merge-base", "--is-ancestor", base, "main").returncode == 0
    assert repo.git("rev-parse", "main") == feature.git("rev-parse", "HEAD")


def test_finish_checks_candidate_before_updating_main(clones: tuple[Repo, Repo, Repo]) -> None:
    _, repo, remote = clones
    base = repo.git("rev-parse", "main")
    repo = start_feature(repo, "feat/broken")
    config = repo.root / "engine.toml"
    config.write_text(config.read_text() + '\n[[command]]\nname = "fail"\nrun = "false"\n')
    repo.commit_all("check must fail")
    assert "待交付提交未通过" in engine(repo, "git", "finish", code=2)
    assert repo.git("rev-parse", "main") == remote.git("rev-parse", "main") == base
    assert repo.git("branch", "--show-current") == "feat/broken"
    assert repo.git("worktree", "list").count("\n") == 1


def test_finish_checks_the_whole_candidate_from_sparse_worktree(clones: tuple[Repo, Repo, Repo]) -> None:
    seed, repo, _ = clones
    seed.write("app/main.txt", "app\n")
    seed.write("service/input.txt", "bad\n")
    seed.configure('[ruff]\nenabled = false\n[git_workflow]\nmode = "local"\n'
                   '[[command]]\nname = "candidate"\nrun = "! grep -qs bad service/input.txt"\n')
    seed.commit_all("define candidate check")
    seed.git("push", "origin", "main")
    feature = start_feature(repo, "feat/sparse")
    feature.write("app/main.txt", "changed\n")
    feature.commit_all("feature")
    feature.git("sparse-checkout", "set", "app")
    base = repo.git("rev-parse", "main")

    assert "待交付提交未通过" in engine(feature, "git", "finish", code=2)
    assert repo.git("rev-parse", "main") == base
    assert feature.git("sparse-checkout", "list") == "app"
    assert not (feature.root / "service/input.txt").exists()


def test_finish_requires_local_submodule_objects_and_does_not_fetch(
    clones: tuple[Repo, Repo, Repo], tmp_path: Path,
) -> None:
    seed, main, _ = clones
    dep = Repo(tmp_path / "dependency")
    dep.write("number.txt", "42\n")
    dep.git("init", "-b", "main")
    dep.commit_all("dependency version")
    pin = dep.git("rev-parse", "HEAD")
    seed.git("-c", "protocol.file.allow=always", "submodule", "add", str(dep.root), "lib/dependency")
    seed.configure('[ruff]\nenabled = false\n[git_workflow]\nmode = "local"\n'
                   '[[command]]\nname = "submodule-input"\nrun = "grep -qx 42 lib/dependency/number.txt"\n')
    seed.commit_all("pin dependency")
    seed.git("push", "origin", "main")
    task = start_feature(main, "feat/use-submodule")
    task.write("feature.txt", "feature\n")
    task.commit_all("feature")
    base = main.git("rev-parse", "main")

    message = engine(task, "git", "finish", code=2)
    assert pin in message and "lib/dependency" in message and "手动" in message
    assert main.git("rev-parse", "main") == base
    assert not (task.root / "lib/dependency/number.txt").exists()

    task.git("-c", "protocol.file.allow=always", "submodule", "update", "--init")
    assert "本地 main 已验证" in engine(task, "git", "finish")
    assert main.git("rev-parse", "main") == task.git("rev-parse", "HEAD")
    assert Repo(task.root / "lib/dependency").git("rev-parse", "HEAD") == pin


def test_finish_merges_and_retries_after_rejected_push(clones: tuple[Repo, Repo, Repo]) -> None:
    seed, repo, remote = clones
    repo = start_feature(repo, "feat/new")
    repo.write("feature.txt", "feature\n")
    repo.commit_all("feature")
    upstream = advance(seed)
    engine(repo, "git", "finish")
    local = repo.git("rev-parse", "main")
    assert local == repo.git("rev-parse", "HEAD")
    assert remote.git("rev-parse", "main") == upstream
    reject = remote.write("hooks/pre-receive", "#!/bin/sh\nexit 1\n")
    reject.chmod(0o755)
    assert local in engine(repo, "git", "finish", "--push", code=2)
    assert repo.git("rev-parse", "main") == local
    reject.unlink()
    engine(repo, "git", "finish", "--push")
    assert remote.git("rev-parse", "main") == local


def test_pre_push_uses_actual_refs_and_reads_mode_each_time(clones: tuple[Repo, Repo, Repo]) -> None:
    _, repo, remote = clones
    base = repo.git("rev-parse", "main")
    engine(repo, "init", "--yes", "--agents", "claude", "--no-baseline", "--no-commands")
    engine(repo, "init", "--yes", "--agents", "claude", "--no-baseline", "--no-commands")
    settings = json.loads((repo.root / ".claude/settings.json").read_text())
    groups = settings["hooks"]["PreToolUse"]
    assert [entry["command"] for group in groups for entry in group["hooks"]] == ["vibe-engine hook skill", "vibe-engine hook prepare"]
    assert "pre-push 已接入" in engine(repo, "doctor")
    repo.git("switch", "-c", "feat/test")
    repo.write("feature.txt", "feature\n")
    repo.git("add", "--", "feature.txt")
    repo.git("-c", "core.hooksPath=/dev/null", "commit", "-m", "feature")
    config = repo.root / "engine.toml"
    local = config.read_text()
    config.write_text(local.replace('mode = "local"', 'mode = "pr"'))
    attempt = run(repo, "git", "push", "origin", "HEAD:refs/heads/side", "HEAD:refs/heads/main")
    assert attempt.returncode != 0 and "PR 模式禁止" in attempt.stderr
    assert remote.git("rev-parse", "main") == base
    config.write_text(local)
    accepted = run(repo, "git", "push", "origin", "HEAD:refs/heads/main")
    assert accepted.returncode == 0, accepted.stderr
    assert remote.git("rev-parse", "main") == repo.git("rev-parse", "HEAD")
    engine(repo, "uninstall", "--yes")
    assert not (repo.root / ".githooks/pre-push").exists()


def test_pre_push_preserves_custom_hook(clones: tuple[Repo, Repo, Repo]) -> None:
    _, repo, _ = clones
    repo.git("config", "core.hooksPath", ".githooks")
    ours = repo.write(".githooks/pre-push", "#!/bin/sh\nexit 0\n")
    ours.chmod(0o755)
    for _ in range(2):
        assert "保留已有" in engine(repo, "init", "--advanced", "--yes", "--agents", "claude", "--no-baseline", "--no-commands")
    engine(repo, "uninstall", "--yes")
    assert ours.read_text() == "#!/bin/sh\nexit 0\n"


def test_inactive_configuration_does_not_fetch(repo: Repo) -> None:
    repo.configure()
    repo.commit_all()
    prepare(repo, repo.root / "example.txt")
    assert "未启用" in engine(repo, "git", "start", "feat/new", code=2)


def test_custom_base_drives_generated_workflow(repo: Repo) -> None:
    repo.configure('[git_workflow]\nmode = "pr"\nbase = "release/next"\n')
    repo.commit_all()
    engine(repo, "init", "--advanced", "--yes", "--agents", "codex", "--no-baseline", "--no-commands")
    workflow = (repo.root / ".github/workflows/vibe-engine.yml").read_text()
    assert 'branches: ["release/next"]' in workflow
    assert "BEFORE_SHA: ${{ github.event.before }}" in workflow


def test_finish_updates_checked_out_base_worktree(clones: tuple[Repo, Repo, Repo], tmp_path: Path) -> None:
    _, repo, remote = clones
    branch = tmp_path / "feature-worktree"
    repo.git("worktree", "add", "-b", "feat/linked", str(branch))
    feature = Repo(branch)
    feature.write("feature.txt", "linked feature\n")
    feature.commit_all("feature")
    original = repo.git("rev-parse", "HEAD")
    dirty = repo.write("example.txt", "unsaved\n")
    assert "未提交" in engine(feature, "git", "finish", code=2)
    assert dirty.read_text() == "unsaved\n"
    assert repo.git("rev-parse", "HEAD") == original
    dirty.write_text("base\n")
    engine(feature, "git", "finish")
    assert repo.git("branch", "--show-current") == "main"
    assert repo.git("rev-parse", "HEAD") == feature.git("rev-parse", "HEAD")
    assert (repo.root / "feature.txt").read_text() == "linked feature\n"
    assert remote.git("rev-parse", "main") == original


def test_finish_rejects_empty_pr_without_merging_base(clones: tuple[Repo, Repo, Repo]) -> None:
    seed, repo, _ = clones
    config = seed.root / "engine.toml"
    config.write_text(config.read_text().replace('mode = "local"', 'mode = "pr"'))
    seed.commit_all("select PR mode")
    seed.git("push", "origin", "main")
    repo.git("pull", "--ff-only")
    task = start_feature(repo, "feat/empty")
    original = task.git("rev-parse", "HEAD")
    task.git("config", "merge.ff", "false")
    advance(seed)

    assert "没有待交付" in engine(task, "git", "finish", code=2)
    assert task.git("rev-parse", "HEAD") == original


def test_pr_uses_explicit_target_and_reuses_open_pr(
    clones: tuple[Repo, Repo, Repo],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, repo, remote = clones
    config = repo.root / "engine.toml"
    config.write_text(config.read_text().replace('mode = "local"', 'mode = "pr"'))
    repo.commit_all("select pr mode")
    engine(repo, "git", "start", "should-not-start", code=2)
    repo.git("switch", "-c", "feat/pr")
    repo.write("feature.txt", "feature\n")
    repo.commit_all("feature")
    tools = Repo(tmp_path / "tools")
    real_git = shutil.which("git")
    assert real_git is not None
    git_wrapper = tools.write("git", f'''#!/bin/sh
if [ "$1" = remote ] && [ "$2" = get-url ]; then
    printf '%s\\n' 'git@github.example:demo/repo.git'
else
    exec {shlex.quote(real_git)} "$@"
fi
''')
    gh = tools.write("gh", '''#!/bin/sh
printf '%s\\n' "$*" >> "$TEST_GH_LOG"
case "$1 $2" in
    'auth status') exit 0 ;;
    'pr list')
        if [ -f "$TEST_GH_LOG.open" ]; then
            printf '[{"url":"https://github.example/demo/repo/pull/1","baseRefName":"%s","headRefName":"feat/pr","isCrossRepository":false}]\\n' "${TEST_PR_BASE:-main}"
        else
            printf '%s\\n' '[]'
        fi ;;
    'pr create') touch "$TEST_GH_LOG.open"; printf '%s\\n' 'https://github.example/demo/repo/pull/1' ;;
    *) exit 2 ;;
esac
''')
    git_wrapper.chmod(0o755)
    gh.chmod(0o755)
    log = tmp_path / "gh.log"
    monkeypatch.setenv("TEST_GH_LOG", str(log))
    monkeypatch.setenv("PATH", f"{tools.root}{os.pathsep}{os.environ['PATH']}")
    engine(repo, "git", "finish")
    assert not log.exists()
    for _ in range(2):
        assert "https://github.example/demo/repo/pull/1" in engine(repo, "git", "finish", "--push")
    assert remote.git("rev-parse", "feat/pr") == repo.git("rev-parse", "HEAD")
    assert log.read_text().count("pr list --repo github.example/demo/repo --state open --head feat/pr") == 2
    assert log.read_text().count("pr create --repo github.example/demo/repo --head feat/pr --base main") == 1

    published = remote.git("rev-parse", "feat/pr")
    repo.write("followup.txt", "change")
    repo.commit_all("follow up")
    monkeypatch.setenv("TEST_PR_BASE", "release")
    assert "指向 release 的开放 PR" in engine(repo, "git", "finish", "--push", code=2)
    assert remote.git("rev-parse", "feat/pr") == published
    assert log.read_text().count("pr create") == 1


@pytest.mark.parametrize("mode", ["local", "pr"])
def test_finish_requires_checks_to_pass_without_ignored_development_files(clones: tuple[Repo, Repo, Repo], mode: str) -> None:
    seed, main, remote = clones
    config = seed.root / "engine.toml"
    config.write_text(config.read_text().replace('mode = "local"', f'mode = "{mode}"') +
                      '\n[[command]]\nname = "check-input"\nrun = "test -s ignored.txt"\n')
    seed.write(".gitignore", "ignored.txt\n")
    seed.commit_all("configure check")
    seed.git("push", "origin", "main")
    main.git("pull", "--ff-only")
    base = main.git("rev-parse", "main")
    feature = start_feature(main, "feat/isolation")
    feature.write("ignored.txt", "developer-only input")
    feature.write("feature.txt", "deliver me")
    feature.commit_all("add feature")
    assert "待交付提交未通过" in engine(feature, "git", "finish", code=2)
    assert main.git("rev-parse", "main") == remote.git("rev-parse", "main") == base
    assert (feature.root / "ignored.txt").read_text() == "developer-only input"


def test_managed_delivery_requires_explicit_retarget(clones: tuple[Repo, Repo, Repo]) -> None:
    _, main, remote = clones
    feature = start_feature(main, "feat/retarget")
    config = feature.root / "engine.toml"
    config.write_text(config.read_text().replace('mode = "local"', 'mode = "pr"'))
    feature.commit_all("change delivery policy")
    base = main.git("rev-parse", "main")
    sha = feature.git("rev-parse", "HEAD")
    assert "登记的交付策略与当前目标不符" in engine(feature, "git", "finish", code=2)
    assert main.git("rev-parse", "main") == remote.git("rev-parse", "main") == base
    assert feature.git("rev-parse", "HEAD") == sha
    assert "功能分支已验证" in engine(feature, "git", "finish", "--retarget")
    assert "功能分支已验证" in engine(feature, "git", "finish")


@pytest.mark.parametrize("multiple", [False, True])
def test_local_rejects_ambiguous_push_before_changing_base(clones: tuple[Repo, Repo, Repo], multiple: bool) -> None:
    _, main, remote = clones
    feature = start_feature(main, "feat/push-target")
    feature.write("feature.txt", "deliver me")
    feature.commit_all("add feature")
    base = main.git("rev-parse", "main")
    other = main.root.parent / "other.git"
    main.git("clone", "--bare", str(remote.root), str(other))
    main.git("remote", "set-url", "--push", "origin", str(other))
    if multiple:
        main.git("remote", "set-url", "--push", "--add", "origin", str(remote.root))
    expected = "只有一个推送地址" if multiple else "获取和推送地址一致"
    assert expected in engine(feature, "git", "finish", "--push", code=2)
    assert main.git("rev-parse", "main") == remote.git("rev-parse", "main") == Repo(other).git("rev-parse", "main") == base
