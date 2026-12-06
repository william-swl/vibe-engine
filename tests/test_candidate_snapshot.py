from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from pathlib import Path

import pytest

from conftest import NO_RUFF, Repo
from vibe_engine import candidate_snapshot, staged
from vibe_engine.cli import main


def _command(repo: Repo, command: str) -> None:
    repo.configure(NO_RUFF + f'\n[[command]]\nname = "candidate"\nrun = {json.dumps(command)}\ngates = ["commit"]\n')


def _check(repo: Repo) -> int:
    return main(["check", "--gate", "commit", "--root", str(repo.root)])


def test_commit_uses_deleted_worktree_config_and_excludes_intent_to_add(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = Repo(repo.root / "app")
    repo.configure(NO_RUFF + "not_a_valid_root = true\n")
    _command(project, "test -f engine.toml && test ! -e later.py && test -f './-staged file'")
    project.write("-staged file", "actual candidate\n")
    repo.commit_all()
    project.write("later.py", "not a real staged file\n")
    repo.git("add", "-N", "app/later.py")
    (project.root / "engine.toml").unlink()
    monkeypatch.chdir(project.root)

    before = (repo.root / ".git/index").read_bytes()
    assert main(["check", "--gate", "commit"]) == 0
    assert not (project.root / "engine.toml").exists()
    assert (repo.root / ".git/index").read_bytes() == before
    with staged.snapshot(project.root, None) as exported:
        assert exported.config is not None
        assert exported.config.staged_paths == ("-staged file", "engine.toml")


@pytest.mark.parametrize("sparse_index", [False, True])
def test_commit_exports_every_path_in_a_clean_sparse_index(repo: Repo, sparse_index: bool) -> None:
    _command(repo, "test -f omitted/deep/marker.txt")
    repo.write("shown/local.txt", "shown\n")
    repo.write("omitted/deep/marker.txt", "full candidate\n")
    repo.commit_all()
    sparse_flag = "--sparse-index" if sparse_index else "--no-sparse-index"
    repo.git("sparse-checkout", "set", sparse_flag, "shown")
    assert not (repo.root / "omitted").exists()
    assert repo.git("status", "--porcelain") == ""

    assert _check(repo) == 0
    assert not (repo.root / "omitted").exists()
    assert repo.git("config", "--bool", "core.sparseCheckout") == "true"


def test_explicit_commit_root_can_be_absent_from_a_sparse_worktree(repo: Repo) -> None:
    project = Repo(repo.root / "omitted")
    _command(project, "test -f marker.txt")
    project.write("marker.txt", "the project exists in the index\n")
    repo.write("shown/local.txt", "shown\n")
    repo.commit_all()
    repo.git("sparse-checkout", "set", "--sparse-index", "shown")
    assert not project.root.exists()

    assert _check(project) == 0
    assert not (project.root / "engine.toml").exists()


def test_commit_uses_the_active_index_in_a_linked_worktree(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _command(repo, "grep -qx 'candidate' marker && test ! -e later")
    repo.write("marker", "base\n")
    repo.commit_all()
    linked = Repo(repo.root / "linked")
    repo.git("worktree", "add", "-qb", "linked", str(linked.root))
    index = Path(linked.git("rev-parse", "--path-format=absolute", "--git-path", "index"))
    alternate = index.with_name("alternate-index")
    shutil.copyfile(index, alternate)
    monkeypatch.setenv("GIT_INDEX_FILE", str(alternate))
    linked.write("marker", "candidate\n")
    linked.write("later", "intent only\n")
    linked.git("add", "marker")
    linked.git("add", "-N", "later")
    linked.write("marker", "dirty worktree\n")
    before = alternate.read_bytes()

    assert _check(linked) == 0
    assert alternate.read_bytes() == before
    monkeypatch.delenv("GIT_INDEX_FILE")
    assert linked.git("show", ":marker") == "base"


def test_real_pre_commit_hook_reads_git_commit_only_temporary_index(repo: Repo) -> None:
    _command(repo, "grep -qx 'chosen' chosen.txt && test ! -e not-chosen.txt")
    repo.write("chosen.txt", "base\n")
    repo.commit_all()
    hook = repo.write(".git/hooks/pre-commit", f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -m vibe_engine.cli check --gate commit\n")
    hook.chmod(0o755)
    repo.write("not-chosen.txt", "staged but not committed\n")
    repo.git("add", "not-chosen.txt")
    repo.write("chosen.txt", "chosen\n")

    repo.git("commit", "-qm", "chosen path only", "--only", "--", "chosen.txt")
    assert repo.git("show", "HEAD:chosen.txt") == "chosen"
    assert repo.git("diff", "--cached", "--name-only") == "not-chosen.txt"


def _submodule(parent: Repo, source: Repo, path: str, *, name: str) -> None:
    parent.git("-c", "protocol.file.allow=always", "submodule", "add", "--name", name, str(source.root), path)


def test_module_export_needs_no_config_or_git_metadata_in_the_target(
    repo: Repo, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = Repo(tmp_path_factory.mktemp("child-origin"))
    child.write("marker", "pinned object\n")
    child.commit_all()
    repo.git("init", "-q")
    _submodule(repo, child, "module", name="alternate-module-name")
    repo.commit_all()
    (repo.root / "module/marker").write_text("working copy\n")
    destination = tmp_path_factory.mktemp("raw-candidate")
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo.root / ".git/index"))

    assert candidate_snapshot.materialize_submodules(repo.root, destination, repo.git("rev-parse", "HEAD")) == ("module/marker",)
    assert (destination / "module/marker").read_text() == "pinned object\n"
    assert not (destination / "module/.git").exists()
    assert (repo.root / "module/marker").read_text() == "working copy\n"


def test_commit_exports_nested_gitlinks_at_pinned_versions_without_touching_children(
    repo: Repo, tmp_path_factory: pytest.TempPathFactory
) -> None:
    nested = Repo(tmp_path_factory.mktemp("nested-origin"))
    nested.write("value.txt", "nested candidate\n")
    nested.commit_all()
    source = Repo(tmp_path_factory.mktemp("module-origin"))
    source.write("value.txt", "module candidate\n")
    executable = source.write("executable", "#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    (source.root / "link").symlink_to("value.txt")
    source.write(".gitattributes", "value.txt export-ignore\n")
    source.commit_all()
    _submodule(source, nested, "nested lib", name="nested-name")
    source.commit_all("nested gitlink")
    pinned = source.git("rev-parse", "HEAD")

    _command(repo, "grep -qx 'module candidate' 'deps/module lib/value.txt' && "
                   "grep -qx 'nested candidate' 'deps/module lib/nested lib/value.txt' && "
                   "test -x 'deps/module lib/executable' && test -L 'deps/module lib/link'")
    repo.commit_all()
    _submodule(repo, source, "deps/module lib", name="module-name")
    repo.commit_all("gitlink")
    repo.git("-c", "protocol.file.allow=always", "submodule", "update", "--init", "--recursive")
    module = Repo(repo.root / "deps/module lib")
    module.write("value.txt", "new commit\n")
    module.commit_all("newer module")
    module.write("value.txt", "dirty local version\n")
    before = module.git("rev-parse", "HEAD")
    assert before != pinned
    assert _check(repo) == 0
    assert module.git("rev-parse", "HEAD") == before
    assert (module.root / "value.txt").read_text() == "dirty local version\n"

    repo.git("submodule", "deinit", "-f", "--", "deps/module lib")
    assert not (module.root / ".git").exists()
    with staged.snapshot(repo.root, None) as exported:
        assert exported.config is not None
        assert "deps/module lib/nested lib/value.txt" in (exported.config.staged_paths or ())
        assert (exported.config.root / "deps/module lib/link").read_text() == "module candidate\n"
    assert not (module.root / ".git").exists()


def test_commit_reports_every_missing_gitlink_without_trying_remote_protocols(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _command(repo, "exit 99")
    repo.commit_all()
    first, second = "1" * 40, "2" * 40
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{first},deps/first")
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{second},deps/second")
    marker = repo.root / "network-attempted"
    remote = repo.write("bin/git-remote-vibe-test", f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
    remote.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(remote.parent), os.environ["PATH"])))
    repo.write(".gitmodules", '[submodule "one"]\npath = deps/first\nurl = vibe-test://first\n'
                            '[submodule "two"]\npath = deps/second\nurl = vibe-test://second\n')
    repo.git("add", ".gitmodules")

    assert _check(repo) == 2
    message = capsys.readouterr().err
    assert "deps/first" in message and first in message
    assert "deps/second" in message and second in message
    assert "手动" in message and "不会自动联网" in message
    assert not marker.exists()


def test_module_names_ignore_git_config_paths_without_values(repo: Repo) -> None:
    repo.write('.gitmodules', '[submodule "missing"]\n\tpath\n[submodule "empty"]\n\tpath =\n[submodule "valid"]\n\tpath = vendor/valid\n')
    repo.commit_all()

    assert candidate_snapshot._module_names(repo.root, (), 'HEAD', os.environ.copy()) == {'vendor/valid': 'valid'}
