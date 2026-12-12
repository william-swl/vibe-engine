from __future__ import annotations

import json

import pytest
from conftest import NO_RUFF, Repo
from test_git_workflow import clones as clones
from test_git_workflow import engine

from vibe_engine import evidence
from vibe_engine.cli import main
from vibe_engine.config import load_config
from vibe_engine.stats import attention


@pytest.fixture(autouse=True)
def clear_agent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CODEX_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)


def _command(name: str, run: str, *, verify: bool = False) -> str:
    fields = f'\n[[command]]\nname = "{name}"\nrun = {json.dumps(run)}\n'
    return fields + ('files = ["sample.txt"]\nverify = true\n' if verify else '')


def _cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


@pytest.mark.parametrize(("agent", "verbose", "compact"), [
    ("CLAUDECODE", False, True), ("CODEX_THREAD_ID", False, True), ("CLAUDE_CODE_CHILD_SESSION", False, True),
    ("CLAUDECODE", True, False), (None, False, False),
])
def test_verify_success_preserves_evidence_and_limits_agent_output(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    agent: str | None, verbose: bool, compact: bool,
) -> None:
    if agent:
        monkeypatch.setenv(agent, "1")
    payload = "z" * 180
    run = f"seq 50; printf '\\n%s\\n\\n' {payload}"
    repo.configure(NO_RUFF + _command("proof", run, verify=True))
    repo.write("sample.txt", "covered content\n")
    flags = ["--verbose"] if verbose else []
    assert _cli(repo, "verify", "proof", *flags) == 0
    output = capsys.readouterr().out.splitlines()
    config = load_config(repo.root)
    assert evidence.is_fresh(config, config.commands[0])
    if compact:
        assert output[0].startswith("proof 通过（") and "针对 1 个文件" in output[0]
        assert output[1:] == [payload[:160]]
    else:
        assert output[0] == f"运行 proof：{run}"
        assert len(output[1:-1]) == 40 and output[-2] == payload
        assert "针对 1 个文件" in output[-1]


@pytest.mark.parametrize(("verbose", "lines"), [(False, 20), (True, 40)])
def test_verify_failure_keeps_the_tail_and_exit_code(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, verbose: bool, lines: int,
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    repo.configure(NO_RUFF + _command("proof", "seq 50; exit 9", verify=True))
    repo.write("sample.txt", "covered content\n")
    flags = ["--verbose"] if verbose else []
    assert _cli(repo, "verify", "proof", *flags) == 1
    output = capsys.readouterr().out.splitlines()
    assert output[1:-1] == [str(i) for i in range(51 - lines, 51)]
    assert "退出码 9" in output[-1]
    assert evidence.load(repo.root, "proof") is None


def test_check_compact_groups_successes_and_keeps_failure_diagnostics(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_THREAD_ID", "1")
    repo.configure(NO_RUFF + _command("first", "echo ok") + _command("second", "true") + _command("third", "seq 50; exit 7"))
    assert _cli(repo, "check") == 1
    compact = capsys.readouterr().out.splitlines()
    assert sum(line.startswith("命令：2/3 通过（静态 ") for line in compact) == 1
    assert not any(line.startswith(("命令 first", "命令 second")) for line in compact)
    assert any(line.startswith("命令 third 失败") for line in compact)
    assert [line.strip() for line in compact if line.strip().isdigit()] == [str(i) for i in range(31, 51)]
    assert _cli(repo, "check", "--verbose") == 1
    verbose = capsys.readouterr().out.splitlines()
    assert any(line.startswith("命令 first 通过") for line in verbose)
    assert any(line.startswith("命令 second 通过") for line in verbose)
    assert [line.strip() for line in verbose if line.strip().isdigit()] == [str(i) for i in range(11, 51)]


def test_check_no_limit_lists_every_new_finding_without_baseline(
    repo: Repo, capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(NO_RUFF + "\n[rules]\ncomment_ban = true\n")
    repo.write("sample.py", "# unwanted\n" * 70)
    assert _cli(repo, "check") == 1
    truncated = capsys.readouterr().out
    assert "另有 10 条未显示" in truncated and "用 --no-limit" in truncated
    assert "sample.py:60 " in truncated and "sample.py:61 " not in truncated
    assert _cli(repo, "check", "--no-limit") == 1
    every_new = capsys.readouterr().out
    assert "未显示" not in every_new and "sample.py:70 " in every_new
    assert "新增违规 70 处" in every_new


def test_check_all_includes_baseline_entries_while_no_limit_does_not(
    repo: Repo, capsys: pytest.CaptureFixture[str],
) -> None:
    from collections import Counter

    from vibe_engine.model import Violation
    from vibe_engine.report import render
    from vibe_engine.runner import Result

    old = Violation("engine:comment-ban", "old.py", 1, "old finding", "old")
    new = [Violation("engine:comment-ban", "sample.py", line, "new finding", f"new-{line}") for line in range(1, 66)]
    result = Result(
        gate=None, violations=[old, *new], new=new, allowed=Counter({old.key: 1}), loose=0,
        rewrote=False, has_baseline=True, errors=[], commands=[],
    )
    default = render(result)
    assert "另有 5 条未显示" in default and "old.py" not in default
    every_new = render(result, no_limit=True)
    assert "未显示" not in every_new and "sample.py:65" in every_new and "old.py" not in every_new
    everything = render(result, show_all=True)
    assert "未显示" not in everything and "old.py:1" in everything and "sample.py:65" in everything


def test_check_compact_groups_violations_without_changing_json_or_all(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    repo.configure(NO_RUFF + '\n[rules]\ncomment_ban = true\n')
    repo.write("sample.py", "# unwanted\n" * 8)
    assert _cli(repo, "check") == 1
    compact = capsys.readouterr().out
    assert "[engine:comment-ban] 8 处" in compact and "vibe-engine check --verbose" in compact
    assert "sample.py:6" in compact and "sample.py:7" not in compact
    assert _cli(repo, "check", "--all") == 1
    assert "sample.py:8 [engine:comment-ban]" in capsys.readouterr().out
    assert _cli(repo, "check", "--format", "json") == 1
    compact_json = json.loads(capsys.readouterr().out)
    assert _cli(repo, "check", "--format", "json", "--verbose") == 1
    verbose_json = json.loads(capsys.readouterr().out)
    assert compact_json["violations"] == verbose_json["violations"]


@pytest.mark.parametrize("verbose", [False, True])
def test_start_and_finish_respect_agent_output_mode(
    clones: tuple[Repo, Repo, Repo], monkeypatch: pytest.MonkeyPatch, verbose: bool,
) -> None:
    seed, main_repo, _ = clones
    config = seed.root / "engine.toml"
    config.write_text(config.read_text() + '\n[[dependency_root]]\npath = "."\nmanager = "script"\n'
                      'args = ["sh", "-c", "echo dependency-progress"]\n'
                      '[[command]]\nname = "probe"\nrun = "echo command-result"\n')
    seed.commit_all("configure dependencies and checks")
    seed.git("push", "origin", "main")
    monkeypatch.setenv("CLAUDECODE", "1")
    flags = ["--verbose"] if verbose else []
    path = main_repo.root.parent / "feature"
    started = engine(main_repo, "git", "start", "feat/compact", "--path", str(path), *flags)
    feature = Repo(path)
    feature.write("new.txt", "feature\n")
    feature.commit_all("add feature")
    finished = engine(feature, "git", "finish", *flags)
    assert (main_repo.root / "new.txt").read_text() == "feature\n"
    if verbose:
        assert "dependency-progress" in started and "dependency-progress" in finished
        assert "命令 probe 通过" in finished and "command-result" in finished
    else:
        assert "依赖已就绪" in started and "依赖已就绪" in finished
        assert "dependency-progress" not in started + finished and "command-result" not in finished
        assert finished.count("命令：1/1 通过") == 1 and "命令 probe" not in finished


@pytest.mark.parametrize(("gate", "outcome"), [("edit", "edit-block"), ("edit", "edit-dedup"), ("commit", "block-1")])
def test_attention_uses_other_gate_blocks_only_for_rule_activity(repo: Repo, gate: str, outcome: str) -> None:
    repo.configure(NO_RUFF + '[[banned]]\napi = "os.system"\nwhy = "test"\ninstead = "subprocess"\n')
    config = load_config(repo.root)
    runs = [{"gate": "hook", "outcome": "pass", "at": "2026-01-01"},
            {"gate": "hook", "outcome": "pass", "at": "2026-04-01"}]
    hit = {"gate": gate, "outcome": outcome, "at": "2026-03-01", "rules": {"banned:os.system": 1}, "agent": "other"}
    assert attention(config, runs)["quiet"] == ["banned:os.system"]

    report = attention(config, [runs[0], hit, runs[1]], by_agent=True)

    assert report["quiet"] == []
    assert report["longest"] == report["released"] == report["repeated"] == {}
    assert set(report["by_agent"]) == {"unknown"}
