from __future__ import annotations

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import doctor
from vibe_engine.cli import main
from vibe_engine.config import load_config
from vibe_engine.scaffold import PRE_COMMIT_SNIPPET, PRE_PUSH_HOOK


@pytest.mark.parametrize(("body", "executable", "active"), [
    (PRE_PUSH_HOOK, True, True),
    ('#!/bin/sh\nexec sh scripts/vibe-engine.sh git pre-push -- "$@"\n', True, True),
    (PRE_PUSH_HOOK, False, False),
    ('#!/bin/sh\nset -eu\nvibe-engine git pre-push -- "$@"\n', True, True),
    ('#!/bin/sh\n# exec vibe-engine git pre-push -- "$@"\nexit 0\n', True, False),
    ('#!/bin/sh\necho \'vibe-engine git pre-push -- "$@"\'\n', True, False),
    ('#!/bin/sh\nexit 0\nexec vibe-engine git pre-push -- "$@"\n', True, False),
    ('#!/bin/sh\n: <<\'END\'\nexec vibe-engine git pre-push -- "$@"\nEND\n', True, False),
    ('#!/bin/sh\nvibe-engine git pre-push -- "$@" || true\n', True, False),
])
def test_doctor_requires_an_effective_pre_push_entry(
    repo: Repo, capsys: pytest.CaptureFixture[str], body: str, executable: bool, active: bool,
) -> None:
    repo.git("init", "-q")
    repo.configure(NO_RUFF + '[git_workflow]\nmode = "local"\n')
    repo.git("config", "core.hooksPath", "custom-hooks")
    repo.write(".githooks/pre-push", PRE_PUSH_HOOK).chmod(0o755)
    repo.write("custom-hooks/pre-push", body).chmod(0o755 if executable else 0o644)

    assert main(["doctor", "--root", str(repo.root)]) == 1
    output = capsys.readouterr().out
    assert ("pre-push 已接入" in output) is active
    assert ("pre-push 未确认" in output) is not active


@pytest.mark.parametrize("setting", ["", "commit_msg = false\n"])
def test_doctor_does_not_require_commit_msg_without_opt_in(repo: Repo, capsys: pytest.CaptureFixture[str], setting: str) -> None:
    repo.git("init", "-q")
    repo.configure(NO_RUFF + "[init]\n" + setting)
    assert main(["doctor", "--root", str(repo.root)]) == 1
    assert "commit-msg" not in capsys.readouterr().out


def test_doctor_checks_opted_in_commit_msg_in_the_effective_hook_directory(
    repo: Repo, capsys: pytest.CaptureFixture[str],
) -> None:
    repo.git("init", "-q")
    repo.configure(NO_RUFF + "[init]\ncommit_msg = true\n")
    assert main(["init", "--advanced", "--yes", "--no-commands", "--no-baseline", "--root", str(repo.root)]) == 0
    capsys.readouterr()

    path = repo.root / ".githooks/commit-msg"
    assert main(["doctor", "--root", str(repo.root)]) == 0
    assert "提交标题校验 · 已接入" in capsys.readouterr().out

    path.chmod(0o644)
    assert main(["doctor", "--root", str(repo.root)]) == 0
    output = capsys.readouterr().out
    assert "提交标题校验 · 需要处理" in output
    assert "commit-msg" in output and "执行权限" in output

    generated = path.read_text(encoding="utf-8")
    path.chmod(0o755)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    assert main(["doctor", "--root", str(repo.root)]) == 0
    assert "提交标题校验 · 无法确认" in capsys.readouterr().out

    path.write_text(generated, encoding="utf-8")
    repo.git("config", "core.hooksPath", "custom-hooks")
    assert main(["doctor", "--root", str(repo.root)]) == 1
    output = capsys.readouterr().out
    assert "提交标题校验 · 需要处理" in output
    assert "custom-hooks/commit-msg" in output


@pytest.mark.parametrize("stage", ["commit-msg", "pre-commit"])
def test_doctor_checks_the_opted_in_pre_commit_framework_stage(repo: Repo, stage: str) -> None:
    repo.git("init", "-q")
    repo.configure(NO_RUFF + "[init]\ncommit_msg = true\n")
    repo.write(".pre-commit-config.yaml", f"""\
        repos:
          - repo: local
            hooks:
              - id: message-format
                entry: .githooks/commit-msg
                language: system
                stages: [{stage}]
        """)
    assert main(["init", "--advanced", "--yes", "--no-commands", "--no-baseline", "--root", str(repo.root)]) == 0
    repo.write(".git/hooks/commit-msg", "#!/bin/sh\nexec python -mpre_commit hook-impl --config=.pre-commit-config.yaml --hook-type=commit-msg\n").chmod(0o755)

    status = doctor.diagnose(load_config(repo.root))["gates"]["commit_msg"]["status"]
    assert status == ("active" if stage == "commit-msg" else "inactive")


@pytest.mark.parametrize(("contents", "configured"), [
    ("# entry: vibe-engine check --gate commit\nrepos: []\n", False),
    ("repos:\n" + PRE_COMMIT_SNIPPET + "\n", True),
    ("repos:\n" + PRE_COMMIT_SNIPPET + "\n        stages: [manual]\n", False),
])
def test_init_checks_pre_commit_yaml_entries(
    repo: Repo, capsys: pytest.CaptureFixture[str], contents: str, configured: bool,
) -> None:
    repo.git("init", "-q")
    path = repo.write(".pre-commit-config.yaml", contents)
    assert main(["init", "--yes", "--no-commands", "--no-baseline", "--root", str(repo.root)]) == 0
    output = capsys.readouterr().out
    assert (".pre-commit-config.yaml 里已接入" in output) is configured
    assert ("请把下面这段加进 .pre-commit-config.yaml" in output) is not configured
    assert doctor.commit_gate(repo.root)["configured"] is configured
    assert path.read_text(encoding="utf-8") == contents


@pytest.mark.parametrize(("push", "warns"), [
    ("{branches: [main]}", True),
    ("{branches: [main, 'release/next']}", False),
    ("{branches-ignore: ['release/next']}", True),
    ("{branches: ['release/**']}", False),
    ("{branches: ['${{ vars.CI_BRANCH }}']}", False),
    ("{}", False),
])
def test_init_preserves_workflow_and_doctor_reports_known_push_branch_mismatch(
    repo: Repo, capsys: pytest.CaptureFixture[str], push: str, warns: bool,
) -> None:
    repo.git("init", "-q")
    repo.configure(NO_RUFF + '[git_workflow]\nmode = "local"\nbase = "release/next"\n')
    contents = f"""\
        name: Existing workflow
        on:
          pull_request:
          push: {push}
        jobs:
          check:
            runs-on: ubuntu-latest
            steps:
              - run: vibe-engine check --gate ci
              - run: vibe-engine guard --base origin/main
        """
    path = repo.write(".github/workflows/vibe-engine.yml", contents)
    original = path.read_bytes()

    assert main(["init", "--advanced", "--yes", "--no-commands", "--no-baseline", "--root", str(repo.root)]) == 0
    init = capsys.readouterr().out
    assert "保留已有 .github/workflows/vibe-engine.yml" in init
    assert ("push 触发分支" in init) is warns
    assert main(["doctor", "--root", str(repo.root)]) == 0
    output = capsys.readouterr().out
    assert ("push 触发分支" in output) is warns
    if warns:
        warning = next(line for line in output.splitlines() if "push 触发分支" in line)
        expected = "branches-ignore" if "branches-ignore" in push else "main"
        assert all(value in warning for value in (".github/workflows/vibe-engine.yml", "[git_workflow].base", "release/next", expected))
    assert path.read_bytes() == original


def test_doctor_checks_custom_engine_ci_and_ignores_unrelated_workflows(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[init]\ngenerate_ci = false\n[git_workflow]\nbase = "release"\n')
    trigger = '"on": {push: {branches: [main]}}\n'
    repo.write(".github/workflows/deploy.yml", trigger + "jobs: {}\n")
    repo.write(".github/workflows/check.yml", trigger + "jobs: {check: {steps: [{run: 'vibe-engine check --gate ci'}]}}\n")

    diagnosis = doctor.diagnose(load_config(repo.root))
    warnings = [warning for warning in diagnosis["warnings"] if "push 触发分支" in warning]
    assert len(warnings) == 1
    assert ".github/workflows/check.yml" in warnings[0]
    assert diagnosis["gates"]["ci"]["status"] == "skipped"
