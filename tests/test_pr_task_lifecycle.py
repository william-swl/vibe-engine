from __future__ import annotations

import json
import os
import shlex
import shutil
from importlib.util import find_spec
from pathlib import Path

import pytest
from conftest import Repo
from test_git_workflow import engine

BRANCH = "feat/deferred"
URL = "https://github.example/demo/repo/pull/42"


def fake_platform(base: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tools = Repo(base / "bin")
    git = shutil.which("git")
    assert git
    tools.write("git", f'''#!/bin/sh
if [ "$1 $2" = 'remote get-url' ]; then
    printf '%s\\n' 'git@github.example:demo/repo.git'
else
    exec {shlex.quote(git)} "$@"
fi
''').chmod(0o755)
    tools.write("gh", f'''#!/bin/sh
case "$1 $2" in
'auth status') exit 0 ;;
'pr list') printf '%s\\n' '[]' ;;
'pr create') printf '%s\\n' '{URL}' ;;
'pr view') [ "$3 $4 $5" = '42 --repo github.example/demo/repo' ] && cat "$PR_STATE" ;;
*) exit 2 ;;
esac
''').chmod(0o755)
    state = base / "platform.json"
    monkeypatch.setenv("PR_STATE", str(state))
    monkeypatch.setenv("PATH", str(tools.root) + os.pathsep + os.environ["PATH"])
    return state


def repositories(base: Path) -> tuple[Repo, Repo]:
    seed, developer = Repo(base / "upstream"), Repo(base / "developer")
    seed.configure('[ruff]\nenabled = false\n[git_workflow]\nmode = "pr"\n')
    seed.write("feature.txt", "before")
    seed.commit_all()
    engine(seed, "init", "--yes", "--agents", "codex", "--no-baseline", "--no-commands")
    seed.git("config", "core.hooksPath", "/dev/null")
    config = seed.root / "engine.toml"
    with config.open("a") as handle:
        handle.write('\n[[command]]\nname="delivery-check"\nfeature="delivery"\nrun="test -s feature.txt"\n'
                     'files=["feature.txt"]\nverify=true\n')
    seed.write(".gitignore", ".env\n")
    seed.commit_all("configure delivery")
    remote = base / "remote.git"
    seed.git("init", "--bare", "-b", "main", str(remote))
    seed.git("remote", "add", "origin", str(remote))
    seed.git("push", "origin", "main")
    seed.git("clone", str(remote), str(developer.root))
    return seed, developer


def publish(seed: Repo, developer: Repo, task: Repo, state: Path, squash: bool) -> tuple[str, dict]:
    base = developer.git("rev-parse", "main")
    engine(developer, "git", "start", BRANCH, "--path", str(task.root))
    task.write("feature.txt", "published")
    task.commit_all("implement feature")
    sha = task.git("rev-parse", "HEAD")
    assert "已写验证记录" in engine(task, "verify", "delivery-check")
    receipt, = task.root.glob(".engine/evidence/delivery-check-*.json")
    original = receipt.read_bytes()
    assert URL in engine(task, "git", "finish", "--push")
    assert receipt.read_bytes() == original
    record = {"state": "OPEN", "url": URL, "headRefOid": sha, "headRefName": BRANCH,
              "baseRefName": "main", "isCrossRepository": False}
    state.write_text(json.dumps(record))
    assert "尚未合并" in engine(developer, "git", "sync")
    seed.git("fetch", "origin", BRANCH)
    assert seed.git("rev-parse", "FETCH_HEAD") == sha
    if squash:
        seed.git("merge", "--squash", "FETCH_HEAD")
        seed.commit_all("squashed: feature")
        assert seed.git("merge-base", "main", sha) != sha
    else:
        seed.git("merge", "--no-ff", "-m", "platform merge", "FETCH_HEAD")
    seed.git("push", "origin", "main")
    assert developer.git("rev-parse", "main") == base
    assert task.root.is_dir() and developer.git("rev-parse", BRANCH) == sha
    return seed.git("rev-parse", "main"), {**record, "state": "MERGED"}


def test_check_caches_do_not_block_worktree_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RUFF_NO_CACHE", raising=False)
    seed, repo = repositories(tmp_path)
    config = '[git_workflow]\nmode = "local"\n'
    caches = ["ruff"]
    if find_spec("mypy") is not None:
        config += '[mypy]\nenabled = true\ntargets = ["feature.py"]\n'
        caches.append("mypy")
    seed.configure(config)
    seed.write("feature.py", "value: int = 1\n")
    seed.commit_all("enable checks")
    seed.git("push", "origin", "main")
    task = Repo(tmp_path / "checked task")
    repo.git("pull", "--ff-only")
    engine(repo, "git", "start", BRANCH, "--path", str(task.root))
    task.write("feature.py", "value: int = 2\n")
    engine(task, "check")
    admin = Path(task.git("rev-parse", "--absolute-git-dir"))
    for tool in caches:
        assert (admin / f"vibe-engine-{tool}-cache").is_dir()
        assert not (task.root / f".{tool}_cache").exists()
    task.commit_all("change a typed value")
    assert "已回收" in engine(repo, "git", "finish", BRANCH)
    assert not task.root.exists()


@pytest.mark.parametrize(("trigger", "squash"), [("sync", False), ("start", True)])
def test_deferred_pr_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str, squash: bool) -> None:
    state = fake_platform(tmp_path, monkeypatch)
    seed, repo = repositories(tmp_path)
    task = Repo(tmp_path / "feature worktree")
    merged, record = publish(seed, repo, task, state, squash)
    state.write_text(json.dumps(record))
    args = ["start", "feat/next"] if trigger == "start" else ["sync"]
    assert "已回收" in engine(repo, "git", *args)
    assert repo.git("rev-parse", "main", "origin/main").splitlines() == [merged, merged]
    if trigger == "start":
        assert repo.git("rev-parse", "feat/next") == merged
    assert not task.root.exists() and repo.git("branch", "--list", BRANCH) == ""
    assert str(task.root) not in repo.git("worktree", "list", "--porcelain")
    engine(repo, "git", "sync")
    assert repo.git("branch", "--show-current") == "main"


@pytest.mark.parametrize("pending", ["offline", "ignored", "dirty", "new-sha", "edited-evidence", "extra-evidence"])
def test_sync_advances_without_unsafe_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pending: str) -> None:
    state = fake_platform(tmp_path, monkeypatch)
    seed, repo = repositories(tmp_path)
    task = Repo(tmp_path / "retained")
    merged, record = publish(seed, repo, task, state, squash=True)
    state.write_text(json.dumps(record))
    if pending == "offline":
        state.unlink()
    elif pending == "new-sha":
        task.git("commit", "--allow-empty", "-m", "next feature")
    elif pending == "edited-evidence":
        next(task.root.glob(".engine/evidence/*.json")).write_text("private note")
    else:
        task.write({"extra-evidence": ".engine/evidence/user.json", "ignored": ".env", "dirty": "feature.txt"}[pending], "keep")
    expected = task.git("rev-parse", "HEAD")
    assert "暂缓回收" in engine(repo, "git", "sync")
    assert repo.git("rev-parse", "main") == merged
    assert task.root.exists() and repo.git("rev-parse", BRANCH) == expected
    if pending == "offline":
        state.write_text(json.dumps(record))
        assert "已回收" in engine(repo, "git", "cleanup", BRANCH)
        assert not task.root.exists()
