from __future__ import annotations

import json
import os
import shlex
import shutil
from pathlib import Path

import pytest
import test_git_workflow
from conftest import Repo
from test_git_workflow import engine, run, start_feature

clones = test_git_workflow.clones


def _push_validation_probe(repo: Repo, marker: Path, *, condition: str = "true") -> None:
    config = repo.root / "engine.toml"
    command = f"printf 'validated\\n' >> {shlex.quote(str(marker))} && {condition}"
    config.write_text(config.read_text() + f'\n[[command]]\nname = "push-probe"\nrun = {json.dumps(command)}\ngates = ["ci"]\n')
    repo.commit_all("add delivery validation probe")


@pytest.mark.parametrize("hook_mode", ["once", "twice", "nested"])
def test_finish_push_reuses_validation_only_once_in_its_own_push(
    clones: tuple[Repo, Repo, Repo], tmp_path: Path, hook_mode: str,
) -> None:
    _, repo, remote = clones
    feature = start_feature(repo, "feat/push-proof")
    marker = tmp_path / "validation-count"
    custom = tmp_path / "custom-hook"
    hint = tmp_path / "proof-hint"
    base = remote.git("rev-parse", "main")
    _push_validation_probe(feature, marker)
    candidate = feature.git("rev-parse", "HEAD")
    nested = (
        'if [ -z "$nested_push" ]; then\n'
        f'  nested_push=1 GIT_TRACE2_EVENT=0 git push --dry-run -- origin {candidate}:refs/heads/main\n'
        'fi\n'
        if hook_mode == "nested" else ""
    )
    invoke = 'printf "%s\\n" "$refs" | vibe-engine git pre-push -- "$@"\n'
    hook = repo.write(".git/hooks/pre-push", "#!/bin/sh\nset -e\n"
                      f"printf 'hook\\n' >> {shlex.quote(str(custom))}\n"
                      f'printf "%s\\n" "$VIBE_ENGINE_PUSH_PROOF_FD" > {shlex.quote(str(hint))}\n'
                      f"refs=$(cat)\n{nested}{invoke}" + (invoke if hook_mode == "twice" else ""))
    hook.chmod(0o755)
    engine(feature, "git", "finish", "--push")
    expected = 1 if hook_mode == "once" else 2
    assert marker.read_text().splitlines() == ["validated"] * expected
    assert custom.read_text().splitlines() == ["hook"] * (2 if hook_mode == "nested" else 1)
    assert remote.git("rev-parse", "main") == candidate

    if hook_mode == "once":
        remote.git("update-ref", "refs/heads/main", base, candidate)
        stale_hint = hint.read_text().strip()
        assert stale_hint
        attempt = run(feature, "env", f"VIBE_ENGINE_PUSH_PROOF_FD={stale_hint}",
                      "git", "push", "origin", f"{candidate}:refs/heads/main")
        assert attempt.returncode == 0, attempt.stderr
        assert marker.read_text().splitlines() == ["validated", "validated"]
        assert remote.git("rev-parse", "main") == candidate


@pytest.mark.parametrize("mismatch", ["previous", "candidate", "url", "multiple"])
def test_finish_push_revalidates_when_actual_update_differs(
    clones: tuple[Repo, Repo, Repo], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mismatch: str,
) -> None:
    _, repo, remote = clones
    feature = start_feature(repo, "feat/push-mismatch")
    marker = tmp_path / "validation-count"
    blocked = tmp_path / "blocked"
    base = remote.git("rev-parse", "main")
    _push_validation_probe(feature, marker, condition=f"test ! -e {shlex.quote(str(blocked))}")
    intermediate = feature.git("rev-parse", "HEAD")
    feature.git("push", "origin", f"{intermediate}:refs/heads/intermediate")
    feature.write("feature.txt", "candidate\n")
    feature.commit_all("finish candidate")
    candidate = feature.git("rev-parse", "HEAD")
    hook = repo.write(".git/hooks/pre-push", '#!/bin/sh\nexec vibe-engine git pre-push -- "$@"\n')
    hook.chmod(0o755)
    mirror = tmp_path / "mirror.git"
    repo.git("clone", "--bare", str(remote.root), str(mirror))
    git = shlex.quote(str(shutil.which("git")))
    push = f'exec {git} "$@"'
    if mismatch == "previous":
        push = f"{git} -C {shlex.quote(str(remote.root))} update-ref refs/heads/main {intermediate}\n{push}"
    elif mismatch == "candidate":
        push = f"exec {git} push -- origin {intermediate}:refs/heads/main"
    elif mismatch == "url":
        push = f'exec {git} -c {shlex.quote(f"remote.origin.pushurl={mirror}")} "$@"'
    else:
        push += f" {candidate}:refs/heads/extra"
    shim = Repo(tmp_path).write("bin/git", '#!/bin/sh\nset -e\nif [ "$1" = push ]; then\n'
                                f"  touch {shlex.quote(str(blocked))}\n  {push}\nfi\nexec {git} \"$@\"\n")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")
    assert "未通过 CI 关卡" in engine(feature, "git", "finish", "--push", code=2)
    assert marker.read_text().splitlines() == ["validated", "validated"]
    assert remote.git("rev-parse", "main") == (intermediate if mismatch == "previous" else base)
    assert Repo(mirror).git("rev-parse", "main") == base
