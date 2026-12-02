from __future__ import annotations

import os

import pytest
from conftest import Repo

from vibe_engine import install_state, scaffold
from vibe_engine.cli import main
from vibe_engine.files import git


def _cli(repo: Repo, *args: str) -> None:
    assert main([*args, "--root", str(repo.root)]) == 0


def _linked(repo: Repo) -> Repo:
    repo.write("README.md", "# Test repo\n")
    repo.commit_all()
    linked = repo.root.with_name(repo.root.name + "-linked worktree")
    repo.git("worktree", "add", "-q", "-b", "linked", str(linked))
    return Repo(linked)


@pytest.fixture
def record_commit_hook(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = repo.root / ".bin/vibe-engine"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\nif [ "$*" = "check --gate commit" ]; then touch .hook-ran; fi\n')
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")


def _commit_runs_engine(repo: Repo) -> bool:
    marker = repo.root / ".hook-ran"
    marker.unlink(missing_ok=True)
    repo.git("commit", "--allow-empty", "-qm", "test: check active hooks")
    return marker.exists()


@pytest.mark.usefixtures("record_commit_hook")
@pytest.mark.parametrize("remove_installing_worktree_first", [False, True])
@pytest.mark.parametrize("custom_default_hook", [False, True])
def test_worktree_uninstall_leaves_other_installation_active(
    repo: Repo, remove_installing_worktree_first: bool, custom_default_hook: bool,
) -> None:
    linked = _linked(repo)
    custom = repo.root / ".git/hooks/post-commit"
    if custom_default_hook:
        custom.write_text("#!/bin/sh\ntouch .custom-hook-ran\n")
        custom.chmod(0o755)
    _cli(linked, "init", "--no-baseline")
    _cli(repo, "init", "--no-baseline")
    assert _commit_runs_engine(linked)
    assert _commit_runs_engine(repo)

    first, last = (linked, repo) if remove_installing_worktree_first else (repo, linked)
    _cli(first, "uninstall", "--yes")
    assert _commit_runs_engine(last)
    _cli(last, "uninstall", "--yes")
    assert not _commit_runs_engine(repo)
    assert not _commit_runs_engine(linked)
    assert git(repo.root, "config", "--get", "core.hooksPath").returncode == 1
    if custom_default_hook:
        for checkout in (repo, linked):
            (checkout.root / ".custom-hook-ran").unlink()
            assert not _commit_runs_engine(checkout)
            assert (checkout.root / ".custom-hook-ran").is_file()
        assert custom.read_text() == "#!/bin/sh\ntouch .custom-hook-ran\n"


@pytest.mark.usefixtures("record_commit_hook")
@pytest.mark.parametrize("custom_hook", [False, True])
@pytest.mark.parametrize("run_init", [False, True])
def test_fresh_clone_uninstall_preserves_tracked_engine_hooks(
    repo: Repo, custom_hook: bool, run_init: bool,
) -> None:
    repo.git("init", "-qb", "main")
    _cli(repo, "init", "--no-baseline")
    install = (install_state.SHARED_HOOK, install_state.SHARED_COMMIT_MSG, install_state.SHARED_PRE_PUSH)
    for name, text in zip(install, (scaffold.GIT_HOOK, scaffold._template("commit-msg"), scaffold.PRE_PUSH_HOOK)):
        repo.write(name, text).chmod(0o755)
    if custom_hook:
        repo.write(".githooks/post-commit", "#!/bin/sh\ntouch .custom-hook-ran\n").chmod(0o755)
    repo.git("add", "--", ".githooks")
    repo.git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "track engine hooks")
    clone = Repo(repo.root.with_name(repo.root.name + "-clone"))
    repo.git("clone", "-q", str(repo.root), str(clone.root))
    assert not (clone.root / install_state.STATE).exists()
    if run_init:
        _cli(clone, "init", "--no-baseline")
    else:
        clone.git("config", "--local", "core.hooksPath", ".githooks")
    assert _commit_runs_engine(clone)
    originals = {path.name: (path.read_bytes(), path.stat().st_mode) for path in (clone.root / ".githooks").iterdir()}

    _cli(clone, "uninstall")
    assert _commit_runs_engine(clone)
    _cli(clone, "uninstall", "--yes")
    assert clone.git("status", "--short", "--", ".githooks") == ""
    assert {path.name: (path.read_bytes(), path.stat().st_mode) for path in (clone.root / ".githooks").iterdir()} == originals
    if custom_hook:
        (clone.root / ".custom-hook-ran").unlink()
        assert _commit_runs_engine(clone)
        assert (clone.root / ".custom-hook-ran").is_file()
    else:
        assert git(clone.root, "config", "--local", "--get", "core.hooksPath").returncode == 1
        assert not _commit_runs_engine(clone)


@pytest.mark.usefixtures("record_commit_hook")
def test_last_worktree_restores_hooks_path_inherited_from_global_config(repo: Repo) -> None:
    linked = _linked(repo)
    _cli(linked, "init", "--no-baseline")
    _cli(repo, "init", "--no-baseline")
    custom = repo.write("user-hooks/post-commit", "#!/bin/sh\ntouch .custom-hook-ran\n")
    custom.chmod(0o755)
    repo.git("config", "--global", "core.hooksPath", str(custom.parent))

    _cli(linked, "uninstall", "--yes")
    assert _commit_runs_engine(repo)
    _cli(repo, "uninstall", "--yes")
    for checkout in (repo, linked):
        assert checkout.git("config", "--get", "core.hooksPath") == str(custom.parent)
        assert not _commit_runs_engine(checkout)
        assert (checkout.root / ".custom-hook-ran").is_file()


@pytest.mark.usefixtures("record_commit_hook")
def test_uninstall_keeps_hook_in_uninitialized_worktree(repo: Repo) -> None:
    linked = _linked(repo)
    _cli(repo, "init", "--no-baseline")
    custom = linked.write(".githooks/post-commit", "#!/bin/sh\ntouch .custom-hook-ran\n")
    custom.chmod(0o755)

    _cli(repo, "uninstall", "--yes")
    assert not _commit_runs_engine(linked)
    assert custom.is_file()
    assert (linked.root / ".custom-hook-ran").is_file()
    assert repo.git("config", "--local", "--get", "core.hooksPath") == ".githooks"


def test_toggling_shared_commit_msg_gate_preserves_other_worktree(repo: Repo) -> None:
    linked = _linked(repo)
    repo.write(".git/hooks/post-commit", "#!/bin/sh\nexit 0\n").chmod(0o755)
    for checkout in (repo, linked):
        checkout.configure("[init]\ncommit_msg = true\n")
        _cli(checkout, "init", "--no-baseline")
    commit_msg = repo.root / ".git/hooks/commit-msg"
    assert commit_msg.is_file()
    repo.configure("[init]\ncommit_msg = false\n")
    _cli(repo, "init", "--no-baseline")
    assert commit_msg.is_file()
    linked.configure("[init]\ncommit_msg = false\n")
    _cli(linked, "init", "--no-baseline")
    assert not commit_msg.exists()
