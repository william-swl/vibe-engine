from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from vibe_engine import worktree_tasks as tasks
from vibe_engine.config import ConfigError, GitWorkflow

NAME = "feat/reports"
LOCAL = GitWorkflow("local", "upstream", "trunk")
PR = GitWorkflow("pr", "upstream", "trunk")
URL = "https://example.test/team/project/pull/42"


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=path, capture_output=True, check=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    root.mkdir()
    git(root, "init", "-b", "trunk")
    git(root, "config", "user.email", "test@example.test")
    git(root, "config", "user.name", "Test")
    (root / ".gitignore").write_text(".env\n.venv/\n")
    git(root, "add", ".gitignore")
    git(root, "commit", "-m", "base")
    git(root, "remote", "add", "upstream", "git@example.test:team/project.git")
    return root


def start(root: Path, policy: GitWorkflow = LOCAL) -> tuple[Path, str]:
    path = tasks.create(root, NAME, None, git(root, "rev-parse", "trunk"), policy)
    (path / "report").write_text("content")
    git(path, "add", "report")
    git(path, "commit", "-m", "add report")
    return path, git(path, "rev-parse", "HEAD")


def test_register_private_and_shared(repo: Path) -> None:
    path, sha = start(repo)
    assert tasks.managed_path(path, NAME) == path != tasks.managed_path(repo, "feat-reports")
    assert tasks.lookup(path, NAME) == path
    receipt = next((repo / ".git/vibe-engine-tasks").glob("*.json"))
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o600
    assert stat.S_IMODE(receipt.parent.stat().st_mode) == 0o700
    assert tasks.lookup(repo, "not-registered") is None
    base = git(repo, "rev-parse", "trunk")
    assert tasks.create(repo, NAME, None, base, LOCAL) == path
    with pytest.raises(ConfigError, match="已登记"):
        tasks.create(repo, NAME, repo, base, LOCAL)
    with pytest.raises(ConfigError, match="SHA"):
        tasks.delivered(repo, NAME, sha[:7], LOCAL)
    with pytest.raises(ConfigError, match="SHA"):
        tasks.delivered(repo, NAME, git(repo, "rev-parse", "HEAD"), LOCAL)
    with pytest.raises(ConfigError, match="目标不符"):
        tasks.delivered(repo, NAME, sha, PR, URL)
    with pytest.raises(ConfigError, match="目标路径已存在"):
        tasks.create(repo, "other", repo, base, LOCAL)


def test_default_worktree_root_can_be_symlink(repo: Path) -> None:
    storage = repo.parent / "storage"
    storage.mkdir()
    (storage / "notes").write_text("keep")
    alias = repo.with_suffix(".worktrees")
    alias.symlink_to(storage, target_is_directory=True)

    path, sha = start(repo)
    assert path.parent == storage.resolve()
    assert tasks.create(repo, NAME, alias / path.name, git(repo, "rev-parse", "trunk"), LOCAL) == path
    assert "locked" not in git(repo, "worktree", "list", "--porcelain")
    git(repo, "merge", "--ff-only", NAME)
    tasks.delivered(repo, NAME, sha, LOCAL)
    assert tasks.reconcile(repo, LOCAL, NAME) == 0
    assert not path.exists()
    assert alias.is_symlink() and (storage / "notes").read_text() == "keep"


def test_default_worktree_root_cannot_point_inside_checkout(repo: Path) -> None:
    storage = repo / "storage"
    storage.mkdir()
    (storage / "notes").write_text("keep")
    repo.with_suffix(".worktrees").symlink_to(storage, target_is_directory=True)
    base = git(repo, "rev-parse", "trunk")
    worktrees = git(repo, "worktree", "list", "--porcelain")

    with pytest.raises(ConfigError, match="已有工作树之外"):
        tasks.create(repo, NAME, None, base, LOCAL)
    assert git(repo, "worktree", "list", "--porcelain") == worktrees
    assert not git(repo, "branch", "--list", NAME)
    assert tasks.lookup(repo, NAME) is None
    assert (storage / "notes").read_text() == "keep"


@pytest.mark.parametrize("kind", ["dangling-root", "loop", "dangling-destination"])
def test_invalid_worktree_symlink_leaves_no_git_state(repo: Path, kind: str) -> None:
    base = git(repo, "rev-parse", "trunk")
    worktrees = git(repo, "worktree", "list", "--porcelain")
    target = repo.parent / "missing"
    alias = repo.with_suffix(".worktrees")
    if kind == "dangling-destination":
        alias.mkdir()
        tasks.managed_path(repo, NAME).symlink_to(target)
    else:
        alias.symlink_to(alias if kind == "loop" else target, target_is_directory=True)

    with pytest.raises(ConfigError):
        tasks.create(repo, NAME, None, base, LOCAL)
    assert git(repo, "worktree", "list", "--porcelain") == worktrees
    assert not git(repo, "branch", "--list", NAME)
    assert tasks.lookup(repo, NAME) is None
    assert not target.exists()


def test_failed_creation_can_retry_at_another_path(repo: Path) -> None:
    parent = repo.parent / "read-only"
    parent.mkdir()
    parent.chmod(0o500)
    try:
        if os.access(parent, os.W_OK):
            pytest.skip("current user can write to a read-only directory")
        base = git(repo, "rev-parse", "trunk")
        worktrees = git(repo, "worktree", "list", "--porcelain")
        with pytest.raises(ConfigError, match="Permission denied"):
            tasks.create(repo, NAME, parent / "task", base, LOCAL)
    finally:
        parent.chmod(0o700)

    assert git(repo, "worktree", "list", "--porcelain") == worktrees
    assert not git(repo, "branch", "--list", NAME)
    assert tasks.lookup(repo, NAME) is None
    retry = repo.parent / "writable"
    assert tasks.create(repo, NAME, retry, base, LOCAL) == retry
    assert git(retry, "rev-parse", "HEAD") == base


@pytest.mark.parametrize("custom_path", [False, True])
def test_retry_interrupted_creation_uses_current_base_path_and_policy(repo: Path, custom_path: bool) -> None:
    first_base = git(repo, "rev-parse", "trunk")
    file = tasks._file(repo, NAME)
    file.parent.mkdir()
    old_path = repo.parent / "old"
    tasks._save(file, tasks._Task(NAME, str(old_path), "a" * 32, LOCAL.mode, LOCAL.remote, LOCAL.base,
                                 creating=first_base))
    git(repo, "commit", "--allow-empty", "-m", "advance base")
    current_base = git(repo, "rev-parse", "trunk")
    destination = repo.parent / "new" if custom_path else None

    path = tasks.create(repo, NAME, destination, current_base, PR)

    assert path == (destination or tasks.managed_path(repo, NAME))
    assert tasks.lookup(repo, NAME) == path
    assert git(path, "rev-parse", "HEAD") == current_base
    tasks.delivered(repo, NAME, current_base, PR, URL)
    assert not old_path.exists()


@pytest.mark.parametrize("outcome", ["new-branch", "changed-branch", "registered-worktree"])
def test_failed_creation_rolls_back_only_unoccupied_branch_at_base(
    repo: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    base = git(repo, "rev-parse", "trunk")
    git(repo, "commit", "--allow-empty", "-m", "advance base")
    path = tasks.managed_path(repo, NAME)
    run = tasks.wf._run

    def fail(root: Path, *args: str) -> str:
        if args[:2] == ("worktree", "add"):
            if outcome == "registered-worktree":
                run(root, *args)
            else:
                git(root, "branch", NAME, "trunk" if outcome == "changed-branch" else base)
            raise ConfigError("worktree add failed")
        return run(root, *args)

    with monkeypatch.context() as patch:
        patch.setattr(tasks.wf, "_run", fail)
        with pytest.raises(ConfigError, match="worktree add failed"):
            tasks.create(repo, NAME, None, base, LOCAL)

    if outcome == "new-branch":
        assert not git(repo, "branch", "--list", NAME)
        assert tasks.lookup(repo, NAME) is None
    elif outcome == "changed-branch":
        assert git(repo, "rev-parse", NAME) == git(repo, "rev-parse", "trunk")
        assert tasks._load(tasks._file(repo, NAME)).creating == base
    else:
        assert git(path, "rev-parse", "HEAD") == base
        assert tasks.create(repo, NAME, None, base, LOCAL) == path
        assert tasks.lookup(repo, NAME) == path


@pytest.mark.parametrize("ours", [True, False])
def test_resume_creation_through_old_symlink_receipt(repo: Path, ours: bool) -> None:
    storage = repo.parent / "storage"
    storage.mkdir()
    alias = repo.with_suffix(".worktrees")
    alias.symlink_to(storage, target_is_directory=True)
    old_path = alias / tasks.managed_path(repo, NAME).name
    base = git(repo, "rev-parse", "trunk")
    file = tasks._file(repo, NAME)
    file.parent.mkdir()
    token = "a" * 32
    tasks._save(file, tasks._Task(NAME, str(old_path), token, LOCAL.mode, LOCAL.remote, LOCAL.base, creating=base))
    reason = f"vibe-engine: {token}" if ours else "user-owned"
    git(repo, "worktree", "add", "--lock", "--reason", reason, "-b", NAME, "--", str(old_path), base)

    if ours:
        path = tasks.create(repo, NAME, None, base, LOCAL)
        assert path == old_path.resolve() == tasks.lookup(repo, NAME)
        assert "locked" not in git(repo, "worktree", "list", "--porcelain")
    else:
        with pytest.raises(ConfigError):
            tasks.create(repo, NAME, None, base, LOCAL)
        assert "locked user-owned" in git(repo, "worktree", "list", "--porcelain")
        assert tasks._load(file).path == str(old_path)


def test_local_checks_base_and_cleanup_is_idempotent(repo: Path) -> None:
    path, sha = start(repo)
    tasks.delivered(repo, NAME, sha, LOCAL)
    assert tasks.reconcile(repo, LOCAL, NAME) == 1
    assert path.exists()
    git(repo, "merge", "--no-ff", "-m", "integrate", NAME)
    assert tasks.reconcile(repo, LOCAL) == 0
    assert not path.exists()
    assert not git(repo, "branch", "--list", NAME)
    assert tasks.lookup(repo, NAME) is None
    git(repo, "branch", NAME, sha)
    assert tasks.reconcile(repo, LOCAL, NAME) == 0
    assert git(repo, "rev-parse", NAME) == sha


@pytest.mark.parametrize("occupied", [None, "directory", "dangling-symlink", "git-registration", "other-worktree"])
def test_cleanup_manually_removed_delivered_task(repo: Path, occupied: str | None) -> None:
    path, sha = start(repo)
    git(repo, "merge", "--ff-only", NAME)
    tasks.delivered(repo, NAME, sha, LOCAL)
    if occupied == "git-registration":
        moved = path.with_name("moved")
        path.rename(moved)
        git(repo, "update-ref", "-d", f"refs/heads/{NAME}", sha)
    else:
        git(repo, "worktree", "remove", str(path))
        git(repo, "branch", "-d", NAME)
    if occupied == "directory":
        path.mkdir()
        (path / "notes").write_text("keep")
    elif occupied == "dangling-symlink":
        path.symlink_to(path.with_name("missing"))
    elif occupied == "other-worktree":
        git(repo, "worktree", "add", "--detach", str(path), sha)

    receipt = tasks._file(repo, NAME)
    if occupied is None:
        assert tasks.reconcile(repo, LOCAL, NAME) == 0
        assert not receipt.exists()
        assert tasks.create(repo, NAME, None, sha, LOCAL) == path
    else:
        assert tasks.reconcile(repo, LOCAL, NAME) == 1
        assert receipt.is_file()
        if occupied == "directory":
            assert (path / "notes").read_text() == "keep"
        elif occupied == "dangling-symlink":
            assert path.is_symlink()
        elif occupied == "git-registration":
            assert str(path) in git(repo, "worktree", "list", "--porcelain")
            assert (moved / "report").read_text() == "content"
        else:
            assert git(path, "rev-parse", "HEAD") == sha


def test_cleanup_does_not_leave_branch_settings_for_reuse(repo: Path) -> None:
    path, sha = start(repo)
    git(repo, "merge", "--ff-only", NAME)
    tasks.delivered(repo, NAME, sha, LOCAL)
    git(repo, "config", f"branch.{NAME}.remote", "upstream")
    git(repo, "config", "--add", f"branch.{NAME}.merge", "refs/heads/trunk")
    git(repo, "config", "--add", f"branch.{NAME}.merge", "refs/heads/other")
    git(repo, "config", f"branch.{NAME}.mergeOptions", "--squash")
    git(repo, "config", f"branch.{NAME}.draft.remote", "elsewhere")

    assert tasks.reconcile(repo, LOCAL, NAME) == 0
    assert tasks.create(repo, NAME, None, sha, LOCAL) == path
    keys = git(repo, "config", "--local", "--name-only", "--list").splitlines()
    assert [key for key in keys if key.rpartition(".")[0] == f"branch.{NAME}"] == []
    assert git(repo, "config", "--get", f"branch.{NAME}.draft.remote") == "elsewhere"


@pytest.mark.parametrize("reuse", [False, True])
def test_cleanup_retries_branch_config_when_git_config_is_locked(repo: Path, reuse: bool) -> None:
    path, sha = start(repo)
    git(repo, "merge", "--ff-only", NAME)
    tasks.delivered(repo, NAME, sha, LOCAL)
    git(repo, "config", f"branch.{NAME}.remote", "upstream")

    lock = repo / ".git/config.lock"
    lock.touch()
    try:
        assert tasks.reconcile(repo, LOCAL, NAME) == 1
        assert tasks._file(repo, NAME).is_file()
        assert git(repo, "config", "--get", f"branch.{NAME}.remote") == "upstream"
    finally:
        lock.unlink()
    if reuse:
        git(repo, "branch", NAME, sha)
        git(repo, "config", f"branch.{NAME}.remote", "new-owner")
        assert tasks.reconcile(repo, LOCAL, NAME) == 1
        assert git(repo, "rev-parse", NAME) == sha
        assert git(repo, "config", "--get", f"branch.{NAME}.remote") == "new-owner"
    else:
        assert tasks.reconcile(repo, LOCAL, NAME) == 0
        assert tasks.create(repo, NAME, None, sha, LOCAL) == path
        assert f"branch.{NAME}.remote" not in git(repo, "config", "--local", "--name-only", "--list").splitlines()


@pytest.mark.parametrize("reason", ["cwd", "untracked", "modified", "ignored", "unknown-env", "new-tip", "locked", "assume"])
def test_local_protects_task(repo: Path, reason: str, monkeypatch: pytest.MonkeyPatch) -> None:
    path, sha = start(repo)
    tasks.delivered(repo, NAME, sha, LOCAL)
    git(repo, "merge", "--ff-only", NAME)
    if reason == "cwd":
        (path / "child").mkdir()
        monkeypatch.chdir(path / "child")
    elif reason == "new-tip":
        git(path, "commit", "--allow-empty", "-m", "new")
    elif reason == "locked":
        git(repo, "worktree", "lock", str(path))
    elif reason == "unknown-env":
        (path / ".venv").mkdir()
        (path / ".venv/private").write_text("keep")
    else:
        relative = {"assume": "report", "modified": "report", "ignored": ".env", "untracked": "notes"}[reason]
        if reason == "assume":
            git(path, "update-index", "--assume-unchanged", "report")
        (path / relative).write_text("keep")
    assert tasks.reconcile(repo, LOCAL, NAME) == 1
    assert path.exists() and tasks.lookup(repo, NAME) == path


def test_recognized_environment_can_be_removed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vibe_engine import worktree_deps

    path, sha = start(repo)
    git(repo, "merge", "--ff-only", NAME)
    tasks.delivered(repo, NAME, sha, LOCAL)
    env = path / ".venv"
    env.mkdir()
    (env / "package").write_text("installed")
    monkeypatch.setattr(worktree_deps, "regenerable_dirs", lambda root: (env,))
    assert tasks.reconcile(repo, LOCAL, NAME) == 0
    assert not path.exists()


def test_active_preparation_lock_postpones_cleanup(repo: Path) -> None:
    from vibe_engine.install_state import locked

    path, sha = start(repo)
    git(repo, "merge", "--ff-only", NAME)
    tasks.delivered(repo, NAME, sha, LOCAL)
    lock = Path(git(path, "rev-parse", "--absolute-git-dir")) / "vibe-engine-operation"
    lock.mkdir()
    with locked(lock):
        assert tasks.reconcile(repo, LOCAL, NAME) == 1
        assert tasks.lookup(repo, NAME) == path
    assert tasks.reconcile(repo, LOCAL, NAME) == 0


def test_bad_receipt_does_not_block_other_tasks(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path, sha = start(repo)
    git(repo, "merge", "--ff-only", NAME)
    tasks.delivered(repo, NAME, sha, LOCAL)
    (repo / ".git/vibe-engine-tasks/000.json").write_text("bad")
    assert tasks.reconcile(repo, LOCAL) == 0
    message = capsys.readouterr().out
    assert "无法读取工作树登记" in message and "已回收" in message
    assert not path.exists()


def test_replaced_worktree_never_adopted(repo: Path) -> None:
    path, sha = start(repo)
    tasks.delivered(repo, NAME, sha, LOCAL)
    git(repo, "merge", "--ff-only", NAME)
    git(repo, "worktree", "remove", str(path))
    git(repo, "worktree", "add", str(path), NAME)
    assert tasks.reconcile(repo, LOCAL, NAME) == 1
    assert path.exists() and git(path, "rev-parse", "HEAD") == sha


@pytest.mark.parametrize("outcome", ["merged", "squash", "open", "closed", "query-error", "bad-json", "fork", "wrong-repo", "wrong-base", "wrong-tip", "wrong-branch"])
def test_deferred_pr(repo: Path, outcome: str, monkeypatch: pytest.MonkeyPatch) -> None:
    path, sha = start(repo, PR)
    with pytest.raises(ConfigError, match="仓库"):
        tasks.delivered(repo, NAME, sha, PR, URL.replace("team/", "other/"))
    tasks.delivered(repo, NAME, sha, PR, URL)
    if outcome == "merged":
        git(repo, "merge", "--no-ff", "-m", "platform merge", NAME)
    elif outcome == "squash":
        git(repo, "merge", "--squash", NAME)
        git(repo, "commit", "-m", "platform squash")
        assert git(repo, "merge-base", "trunk", sha) != sha
    data = {"url": URL, "state": "MERGED", "headRefOid": sha, "headRefName": NAME,
            "baseRefName": "trunk", "isCrossRepository": False}
    changes = {"open": {"state": "OPEN"}, "closed": {"state": "CLOSED"}, "fork": {"isCrossRepository": True},
               "wrong-base": {"baseRefName": "main"}, "wrong-tip": {"headRefOid": "0" * 40},
               "wrong-repo": {"url": URL.replace("team/", "other/")}, "wrong-branch": {"headRefName": "other"}}

    def query(root: Path, *args: str) -> str:
        assert args[:6] == ("gh", "pr", "view", "42", "--repo", "example.test/team/project")
        if outcome == "query-error":
            raise ConfigError("offline")
        return "invalid JSON" if outcome == "bad-json" else json.dumps({**data, **changes.get(outcome, {})})

    monkeypatch.setattr(tasks.wf, "_network", query)
    assert path.is_dir() and git(repo, "rev-parse", NAME) == sha
    assert tasks.reconcile(repo, PR) == 0
    kept = outcome not in {"merged", "squash"}
    assert path.exists() == kept
    assert bool(git(repo, "branch", "--list", NAME)) == kept
    assert tasks.reconcile(repo, PR) == 0


@pytest.mark.parametrize("reuse", [False, True])
def test_interrupted_ref_deletion(repo: Path, monkeypatch: pytest.MonkeyPatch, reuse: bool) -> None:
    path, sha = start(repo)
    git(repo, "merge", "--ff-only", NAME)
    tasks.delivered(repo, NAME, sha, LOCAL)
    run = tasks.wf._run

    def interrupt(root: Path, *args: str) -> str:
        if args[0] == "update-ref":
            raise ConfigError("interrupted")
        return run(root, *args)

    with monkeypatch.context() as patch:
        patch.setattr(tasks.wf, "_run", interrupt)
        assert tasks.reconcile(repo, LOCAL, NAME) == 1
    assert not path.exists() and git(repo, "rev-parse", NAME) == sha
    if reuse:
        git(repo, "branch", "-D", NAME)
        git(repo, "branch", NAME, sha)
        git(repo, "config", f"branch.{NAME}.remote", "new-owner")
    assert tasks.reconcile(repo, LOCAL, NAME) == int(reuse)
    assert bool(git(repo, "branch", "--list", NAME)) == reuse
    if reuse:
        assert git(repo, "config", "--get", f"branch.{NAME}.remote") == "new-owner"
