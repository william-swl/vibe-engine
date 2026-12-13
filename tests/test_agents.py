from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
from os import stat_result
from pathlib import Path

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import agents, codex_status, doctor, hook, scaffold
from vibe_engine.cli import main
from vibe_engine.config import load_config

OFF = NO_RUFF + "[shellcheck]\nenabled = false\n"


def test_session_reminds_only_when_local_commit_hook_is_inactive(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q")
    repo.configure(OFF)
    payload = json.dumps({"cwd": str(repo.root)})
    reminder = "本地 Git 提交钩子尚未激活，请运行 vibe-engine init --yes 激活。"
    assert hook.session(payload) == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == reminder
    assert main(["init", "--root", str(repo.root), "--yes", "--agents", "claude"]) == 0
    capsys.readouterr()
    assert hook.session(payload) == 0
    assert reminder not in capsys.readouterr().out


@pytest.fixture
def homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    return home


def hooks_of(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [entry for group in data["hooks"]["Stop"] for entry in group["hooks"]]


def test_parse_agents() -> None:
    assert agents.parse_agents(None) is None
    assert agents.parse_agents("codex, claude,codex") == ("codex", "claude")
    with pytest.raises(ValueError, match=r"--agents 只能取 .*，收到：claude,gemini"):
        agents.parse_agents("claude,gemini")


def hide_agent_clis(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    which = shutil.which
    monkeypatch.setattr(agents.shutil, "which", lambda name, **kwargs: None if name in names else which(name, **kwargs))


def test_detect_agents_follows_what_the_repo_already_has(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    hide_agent_clis(monkeypatch, "codex")
    assert agents.detect_agents(repo.root) == ("claude",)
    (repo.root / "AGENTS.md").write_text("x", encoding="utf-8")
    assert agents.detect_agents(repo.root) == ("codex",)
    (repo.root / "AGENTS.md").unlink()
    (repo.root / "CLAUDE.md").write_text("x", encoding="utf-8")
    assert agents.detect_agents(repo.root) == ("claude",)
    (repo.root / "AGENTS.md").write_text("x", encoding="utf-8")
    assert agents.detect_agents(repo.root) == ("claude", "codex")


@pytest.mark.parametrize(
    ("missing", "expected"),
    [((), ("claude", "codex")), (("codex",), ("claude",)), (("claude",), ("codex",)), (("claude", "codex"), ())],
)
def test_init_without_repo_traces_installs_agents_found_on_path(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, missing: tuple[str, ...], expected: tuple[str, ...],
) -> None:
    hide_agent_clis(monkeypatch, *missing)
    repo.write("src/app.py", "x = 1\n")
    lines = scaffold.init(repo.root)
    assert (repo.root / ".claude/settings.json").is_file() == ("claude" in expected)
    assert (repo.root / ".claude/skills").is_dir() == ("claude" in expected)
    assert (repo.root / ".codex/hooks.json").is_file() == ("codex" in expected)
    assert (repo.root / ".agents/skills").is_dir() == ("codex" in expected)
    assert any("--agents claude,codex" in line for line in lines) == (expected == ())


def test_init_for_codex_only_writes_codex_files(repo: Repo) -> None:
    lines = scaffold.init(repo.root, agents=("codex",))
    assert not (repo.root / ".claude").exists()
    [entry] = hooks_of(repo.root / ".codex" / "hooks.json")
    assert entry == {"type": "command", "command": "vibe-engine hook stop", "timeout": 120, "statusMessage": "vibe-engine 检查"}
    assert (repo.root / ".agents/skills/correction-to-rule/SKILL.md").read_text(encoding="utf-8").startswith("---\nname: correction-to-rule")
    assert any("/hooks" in line and "设置 > 钩子" in line for line in lines)


def test_init_for_claude_only_and_default_both(repo: Repo) -> None:
    scaffold.init(repo.root, agents=("claude",))
    assert (repo.root / ".claude/skills/correction-to-rule/SKILL.md").is_file()
    assert hooks_of(repo.root / ".claude" / "settings.json")[0]["timeout"] == 120
    assert not (repo.root / ".codex").exists() and not (repo.root / ".agents").exists()
    fresh = repo.root / "fresh"
    fresh.mkdir()
    scaffold.init(fresh)
    assert (fresh / ".claude/settings.json").is_file() and (fresh / ".codex/hooks.json").is_file()


def test_init_keeps_other_hooks_is_repeatable_and_leaves_broken_files_alone(repo: Repo) -> None:
    repo.write(".codex/hooks.json", json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other"}]}], "PreToolUse": []}}))
    scaffold.init(repo.root, agents=("codex",))
    scaffold.init(repo.root, agents=("codex",))
    assert [entry["command"] for entry in hooks_of(repo.root / ".codex" / "hooks.json")] == ["other", "vibe-engine hook stop"]
    repo.write(".claude/settings.json", "{ not json")
    lines = scaffold.init(repo.root, agents=("claude",))
    assert (repo.root / ".claude/settings.json").read_text(encoding="utf-8") == "{ not json"
    assert any("无法解析" in line for line in lines)


def test_inaccessible_user_hooks_remain_unknown_and_unchanged(
    repo: Repo,
    homes: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = agents.user_hook_file(agents.CODEX)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"private")
    monkeypatch.setattr(agents.shutil, "which", lambda *args, **kwargs: "/tools/vibe-engine")
    read_text = Path.read_text
    stat = Path.stat

    def guarded_read(self: Path, *args: str | None, **kwargs: str | None) -> str:
        if self == path:
            raise PermissionError("protected hooks")
        return read_text(self, *args, **kwargs)

    def guarded_stat(self: Path, *args: bool, **kwargs: bool) -> stat_result:
        if self in (path, homes / ".local/bin/vibe-engine"):
            raise PermissionError("protected path")
        return stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read)
    monkeypatch.setattr(Path, "stat", guarded_stat)
    assert agents.absolute_command() == "/tools/vibe-engine hook stop"
    assert agents.hook_state(path).present is None
    assert any("无法读取" in line for line in agents.install_user((agents.CODEX,)))
    assert path.read_bytes() == b"private"
    assert codex_status.inspect(repo.root)["hooks"] == []
    repo.configure(OFF)
    config = load_config(repo.root)
    lines = "\n".join(doctor.agent_lines(config))
    assert "无法确认 codex 的用户级钩子" in lines and "没有任何钩子" not in lines
    assert doctor.diagnose(config)["gates"]["hook"]["status"] == "unknown"
    scaffold.init(repo.root, agents=(agents.CODEX,))
    assert agents.hook_state(repo.root / agents.HOOK_FILES[agents.CODEX]).present


def test_install_hooks_writes_user_level_files_with_an_absolute_command(repo: Repo, homes: Path) -> None:
    stable = homes / ".local" / "bin" / "vibe-engine"
    stable.parent.mkdir(parents=True)
    stable.write_text("#!/bin/sh\n", encoding="utf-8")
    lines = agents.install_user(agents.AGENTS)
    command = f"{stable} hook stop"
    assert hooks_of(homes / "claude" / "settings.json")[0]["command"] == command
    assert hooks_of(homes / "codex" / "hooks.json")[0]["command"] == command
    assert any("信任" in line for line in lines)
    before = (homes / "codex" / "hooks.json").read_text(encoding="utf-8")
    again = agents.install_user(agents.AGENTS)
    assert (homes / "codex" / "hooks.json").read_text(encoding="utf-8") == before
    assert all("已接入" in line for line in again if line.endswith("已接入"))


def test_install_hooks_quotes_paths_with_spaces_and_supports_dry_run(
    repo: Repo,
    homes: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spaced = homes / "My Tools"
    stable = spaced / ".local" / "bin" / "vibe-engine"
    stable.parent.mkdir(parents=True)
    stable.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: spaced))
    assert agents.absolute_command() == f"'{stable}' hook stop"
    lines = agents.install_user(("claude",), dry_run=True)
    assert not (homes / "claude").exists() and any("试运行" in line for line in lines)


def test_install_hooks_does_not_rewrite_an_existing_hook_with_another_command(homes: Path) -> None:
    path = homes / "codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "vibe-engine hook stop"}]}]}}), encoding="utf-8")
    lines = agents.install_user(("codex",))
    assert [entry["command"] for entry in hooks_of(path)] == ["vibe-engine hook stop"]
    assert any("没有改" in line for line in lines)
    assert agents.hook_state(path, "UserPromptSubmit").present


def test_install_hooks_command(homes: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["install-hooks", "--agents", "claude", "--dry-run"]) == 0
    assert "试运行" in capsys.readouterr().out and not (homes / "claude").exists()
    assert main(["install-hooks", "--agents", "gemini"]) == 2


def payload(repo: Repo, **extra: str | bool) -> str:
    return json.dumps({"cwd": str(repo.root), "session_id": "s1", **extra})


def test_hook_prints_an_empty_json_object_when_nothing_blocks(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    repo.configure(OFF)
    repo.write("a.py", "x = 1\n")
    assert hook.stop(payload(repo)) == 0
    assert capsys.readouterr().out.strip() == "{}"
    assert hook.stop(json.dumps({"cwd": str(tmp_path)})) == 0
    assert capsys.readouterr().out.strip() == "{}"


def test_hook_output_is_brief_and_tells_the_agent_not_to_bypass(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(repo.root / "state"))
    (repo.root / "state").mkdir()
    repo.configure(OFF)
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.write("a.py", "".join(f"x{n} = 1  # stray\n" for n in range(40)))
    assert hook.stop(payload(repo)) == hook.BLOCK
    err = capsys.readouterr().err
    assert "有 40 处新增违规" in err
    assert err.count("[engine:comment-ban]") == 1 and "40 处：a.py:1, a.py:2" in err and "等共 40 处" in err
    assert "不要用注释" in err
    assert len(err) < 2500


def test_hook_recognizes_the_agent_and_can_log_real_payloads(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    log = tmp_path / "hook.log"
    monkeypatch.setenv(hook.LOG_ENV, str(log))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    repo.configure(OFF)
    repo.write("a.py", "x = 1\n")
    hook.stop(payload(repo, turn_id="t1", hook_event_name="Stop", stop_hook_active=False))
    hook.stop(payload(repo, hook_event_name="Stop"))
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [record["agent"] for record in records] == ["codex", "claude"]
    assert records[0]["outcome"] == "pass" and json.loads(records[0]["payload"])["turn_id"] == "t1"


def test_doctor_reports_hooks_duplicates_and_unfindable_commands(
    repo: Repo,
    homes: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo.configure(OFF)
    repo.write("a.py", "x = 1\n")
    text = "\n".join(doctor.agent_lines(load_config(repo.root)))
    assert "claude：没有接入" in text and "没有任何钩子" in text
    scaffold.init(repo.root, agents=("codex",))
    agents.install_user(("codex",))
    monkeypatch.setattr(agents, "bare_command_findable", lambda: False)
    text = "\n".join(doctor.agent_lines(load_config(repo.root)))
    assert "codex：项目、用户级已接入" in text and "各运行一次" in text
    assert "若钩子实际运行正常，无需处理" in text
    assert "安装使用绝对路径的用户级钩子，不会改写项目级钩子" in text
    assert "同一 Agent 请只启用一套" in text
    monkeypatch.setattr(agents, "bare_command_findable", lambda: True)
    assert "桌面应用可能找不到" not in "\n".join(doctor.agent_lines(load_config(repo.root)))


CODEX_BACKGROUND = {
    "session_id": "00000000-0000-4000-8000-000000000001",
    "turn_id": "00000000-0000-4000-8000-000000000002",
    "transcript_path": None,
    "hook_event_name": "Stop",
    "model": "test-model",
    "permission_mode": "bypassPermissions",
    "stop_hook_active": False,
    "last_assistant_message": '{"suggestions":[]}',
}
CODEX_SESSION = {
    "session_id": "00000000-0000-4000-8000-000000000003",
    "turn_id": "00000000-0000-4000-8000-000000000004",
    "transcript_path": "/example/.codex/sessions/test-session.jsonl",
    "hook_event_name": "Stop",
    "model": "test-model",
    "permission_mode": "bypassPermissions",
    "stop_hook_active": False,
    "last_assistant_message": "已在 a.py 添加 sub(a, b)，返回 a - b。",
}


def test_codex_background_suggestion_sessions_are_never_blocked(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    log = tmp_path / "hook.log"
    monkeypatch.setenv(hook.LOG_ENV, str(log))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    repo.configure(OFF)
    repo.write("a.py", "x = 1  # stray\n")
    background = json.dumps({**CODEX_BACKGROUND, "cwd": str(repo.root)})
    assert hook.stop(background) == 0
    assert capsys.readouterr().out.strip() == "{}"
    later = json.dumps({**CODEX_BACKGROUND, "cwd": str(repo.root), "stop_hook_active": True, "last_assistant_message": '{"suggestions":[{"title":"x"}]}'})
    assert hook.stop(later) == 0
    assert [json.loads(line)["outcome"] for line in log.read_text(encoding="utf-8").splitlines()] == ["background", "background"]


def test_real_codex_sessions_still_block_and_then_pass(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    repo.configure(OFF)
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.write("a.py", "x = 1  # stray\n")
    first = json.dumps({**CODEX_SESSION, "cwd": str(repo.root)})
    assert hook.detect_agent(json.loads(first)) == "codex"
    assert hook.stop(first) == hook.BLOCK
    assert "engine:comment-ban" in capsys.readouterr().err
    repo.write("a.py", "x = 1\n")
    assert hook.stop(json.dumps({**CODEX_SESSION, "cwd": str(repo.root), "stop_hook_active": True})) == 0
    assert capsys.readouterr().out.strip() == "{}"


def test_a_codex_session_without_a_transcript_but_with_a_normal_reply_is_still_checked(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    repo.configure(OFF)
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.write("a.py", "x = 1  # stray\n")
    payload = {**CODEX_SESSION, "transcript_path": None, "cwd": str(repo.root)}
    assert hook.is_background(payload, "codex") is False
    assert hook.stop(json.dumps(payload)) == hook.BLOCK


def git_repo(repo: Repo, **files: str) -> None:
    repo.configure(OFF)
    for name, text in files.items():
        repo.write(name, text)
    repo.commit_all()


def prompt_payload(repo: Repo, session: str = "s9") -> str:
    return json.dumps({"cwd": str(repo.root), "session_id": session, "hook_event_name": "UserPromptSubmit"})


def stop_payload(repo: Repo, session: str = "s9", **extra: str | bool) -> str:
    return json.dumps({"cwd": str(repo.root), "session_id": session, "hook_event_name": "Stop", **extra})


@pytest.fixture
def state_dir(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("hook-state")
    monkeypatch.setattr("tempfile.tempdir", str(folder))
    return folder


def baselined_repo(repo: Repo, **files: str) -> None:
    repo.configure(OFF)
    for name, text in files.items():
        repo.write(name, text)
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()


def test_only_files_changed_during_the_turn_can_block(
    repo: Repo,
    state_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baselined_repo(repo, **{"user.py": "x = 1\n", "agent.py": "y = 1\n"})
    repo.write("user.py", "x = 1  # my own note\n")
    assert hook.prompt(prompt_payload(repo)) == 0
    repo.write("agent.py", "y = 1\nz = 2\n")
    capsys.readouterr()
    assert hook.stop(stop_payload(repo)) == 0
    assert "新增违规 0 处" in json.loads(capsys.readouterr().out)["systemMessage"]
    repo.write("agent.py", "y = 1\nz = 2  # agent note\n")
    assert hook.stop(stop_payload(repo)) == hook.BLOCK
    err = capsys.readouterr().err
    assert "agent.py:2" in err and "user.py" not in err


def test_a_turn_that_changes_nothing_never_blocks(
    repo: Repo,
    state_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baselined_repo(repo, **{"a.py": "x = 1\n"})
    repo.write("a.py", "x = 1  # written by the user before the turn\n")
    hook.prompt(prompt_payload(repo))
    capsys.readouterr()
    assert hook.stop(stop_payload(repo)) == 0
    assert capsys.readouterr().out.strip() == "{}"
    from vibe_engine import events

    assert events.load(repo.root)[-1]["outcome"] == "idle"


def test_without_a_prompt_hook_every_uncommitted_file_counts(repo: Repo, state_dir: Path) -> None:
    baselined_repo(repo, **{"a.py": "x = 1\n"})
    repo.write("a.py", "x = 1  # before the turn\n")
    assert hook.stop(stop_payload(repo, session="fresh")) == hook.BLOCK


def test_files_committed_during_the_turn_are_still_checked(repo: Repo, state_dir: Path) -> None:
    baselined_repo(repo, **{"a.py": "x = 1\n"})
    hook.prompt(prompt_payload(repo))
    repo.write("a.py", "x = 1  # added and committed in the same turn\n")
    repo.commit_all("agent commit")
    assert hook.stop(stop_payload(repo)) == hook.BLOCK


def test_without_a_baseline_the_hook_only_advises(
    repo: Repo,
    state_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git_repo(repo, **{"a.py": "x = 1\n"})
    hook.prompt(prompt_payload(repo))
    repo.write("a.py", "x = 1  # new\n")
    assert hook.stop(stop_payload(repo)) == 0
    out = json.loads(capsys.readouterr().out)
    assert "还没有基线" in out["systemMessage"] and "vibe-engine baseline" in out["systemMessage"]


def test_hook_does_not_trap_the_agent_when_a_checker_breaks_or_a_command_times_out(
    repo: Repo,
    state_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(OFF + '[[command]]\nname = "slow"\nrun = "sleep 5"\ntimeout = 1\ngates = ["hook"]\n')
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()
    hook.prompt(prompt_payload(repo))
    repo.write("a.py", "x = 2\n")
    capsys.readouterr()
    assert hook.stop(stop_payload(repo)) == 0
    assert "超时" in json.loads(capsys.readouterr().out)["systemMessage"]


def test_failing_command_output_reaches_the_agent_and_files_filter_skips_unrelated_turns(
    repo: Repo,
    state_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(OFF + '[[command]]\nname = "tests"\nrun = "echo boom-detail; exit 1"\ngates = ["hook"]\nfiles = ["**/*.py"]\n')
    repo.write("a.py", "x = 1\n")
    repo.write("notes.md", "hello\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()
    hook.prompt(prompt_payload(repo))
    repo.write("notes.md", "hello again\n")
    assert hook.stop(stop_payload(repo)) == 0
    capsys.readouterr()
    repo.write("a.py", "x = 2\n")
    assert hook.stop(stop_payload(repo)) == hook.BLOCK
    err = capsys.readouterr().err
    assert "命令 tests 失败" in err and "boom-detail" in err


def test_autofix_option_repairs_safe_violations_in_touched_files_before_checking(
    repo: Repo,
    state_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure("[hook]\nautofix = true\n")
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()
    hook.prompt(prompt_payload(repo))
    repo.write("a.py", "import os\nx = 1\n")
    assert hook.stop(stop_payload(repo)) == 0
    assert (repo.root / "a.py").read_text(encoding="utf-8") == "x = 1\n"


def test_report_lists_the_fix_command_and_groups_by_rule(
    repo: Repo,
    state_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure("")
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()
    hook.prompt(prompt_payload(repo))
    repo.write("a.py", "import os\nimport sys\nx = 1\n")
    assert hook.stop(stop_payload(repo)) == hook.BLOCK
    err = capsys.readouterr().err
    assert err.count("[ruff:F401]") == 1 and "2 处" in err
    assert err.count("`vibe-engine fix --rule ruff:F401 --path a.py`") == 1


def test_stop_batches_safe_rules_without_editing_files(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    rel = "space name.py"
    repo.configure("")
    repo.write(rel, "x = 1\n")
    assert main(["baseline", "--root", str(repo.root)]) == 0
    repo.commit_all()
    hook.prompt(prompt_payload(repo))
    changed = 'import os\nx = f"text"\n'
    repo.write(rel, changed)
    assert hook.stop(stop_payload(repo)) == hook.BLOCK
    err = capsys.readouterr().err
    assert err.count("vibe-engine fix") == 1
    assert "`vibe-engine fix --rule ruff:F401 --rule ruff:F541 --path 'space name.py'`" in err
    assert (repo.root / rel).read_text(encoding="utf-8") == changed
    assert main(["fix", "--root", str(repo.root), "--rule", "ruff:F401", "--rule", "ruff:F541", "--path", rel]) == 0
    assert hook.stop(stop_payload(repo)) == 0


def test_events_and_stats_track_blocks_and_fixes(
    repo: Repo,
    state_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from vibe_engine import events, stats

    baselined_repo(repo, **{"a.py": "x = 1\n"})
    hook.prompt(prompt_payload(repo))
    repo.write("a.py", "x = 1  # a\ny = 2  # b\n")
    hook.stop(stop_payload(repo))
    repo.write("a.py", "x = 1\ny = 2\n")
    hook.stop(stop_payload(repo, stop_hook_active=True))
    summary = stats.summarize(events.load(repo.root))
    assert (summary["blocks"], summary["passes"], summary["blocked_sessions"], summary["recovered_sessions"]) == (1, 1, 1, 1)
    assert summary["rules"]["engine:comment-ban"] == {"blocked": 1, "violations": 2, "fixed": 2}
    text = stats.render(summary)
    assert "拦截 1 次" in text and "1 个在同一会话内改好了（100%）" in text and "之后修好 2 处" in text
    assert "events.jsonl" in (repo.root / ".engine" / ".gitignore").read_text(encoding="utf-8")
    capsys.readouterr()
    assert main(["stats", "--root", str(repo.root)]) == 0
    assert "拦得最多的规则" in capsys.readouterr().out
    assert "还没有" in stats.render(None)


def test_init_registers_both_hooks_for_both_agents(repo: Repo) -> None:
    scaffold.init(repo.root, agents=("claude", "codex"))
    for agent in agents.AGENTS:
        path = repo.root / agents.HOOK_FILES[agent]
        assert agents.hook_state(path).present and agents.hook_state(path, "UserPromptSubmit").present


@pytest.mark.parametrize(
    ("profile", "comment_ban", "suppress", "docstrings", "extra", "severity"),
    [
        ("minimal", False, False, "allow", (), "warning"),
        ("balanced", False, True, "allow", (), "info"),
        ("strict", True, True, "public", ("SIM", "UP"), "style"),
    ],
)
def test_init_profiles_set_how_strict_the_rules_are(
    tmp_path: Path,
    profile: str,
    comment_ban: bool,
    suppress: bool,
    docstrings: str,
    extra: tuple[str, ...],
    severity: str,
) -> None:
    scaffold.init(tmp_path, agents=("claude",), profile=profile)
    config = load_config(tmp_path)
    assert (config.comment_ban, config.no_suppression, config.docstrings) == (comment_ban, suppress, docstrings)
    assert (config.ruff_extend_select, config.shellcheck_severity) == (extra, severity)
    assert config.ruff_select == ("F", "E9", "B", "PLE") and config.hook_autofix is False


def test_init_with_baseline_records_existing_violations_and_keeps_an_existing_config(repo: Repo) -> None:
    repo.write("old.py", "x = 1  # legacy\nimport os\n")
    lines = scaffold.init(repo.root, agents=("claude",), profile="strict", record_baseline=True)
    assert any("基线已写入：" in line for line in lines)
    assert load_config(repo.root).comment_ban is True
    again = scaffold.init(repo.root, agents=("claude",), profile="minimal", record_baseline=True)
    assert any("基线已存在" in line for line in again) and any("没有用上" in line for line in again)
    assert load_config(repo.root).comment_ban is True
    assert "events.jsonl" in (repo.root / ".engine" / ".gitignore").read_text(encoding="utf-8")


def test_shellcheck_severity_and_ruff_select_are_validated_and_used(repo: Repo) -> None:
    from vibe_engine.config import ConfigError
    from vibe_engine.runner import collect_full

    repo.configure('[shellcheck]\nseverity = "loud"\n')
    with pytest.raises(ConfigError):
        load_config(repo.root)
    repo.configure(NO_RUFF.replace("enabled = false", 'enabled = true\nselect = ["F"]'))
    repo.write("a.py", "import os\n\n\ndef f(x=[]):\n    return x\n")
    assert {violation.rule for violation in collect_full(load_config(repo.root)).violations} == {"ruff:F401"}
    repo.configure(NO_RUFF.replace("enabled = false", 'enabled = true\nselect = "repo"'))
    assert load_config(repo.root).ruff_select is None
    repo.configure(NO_RUFF.replace("enabled = false", 'enabled = true\nselect = ["F", "UP"]'))
    repo.write("b.py", "from typing import Optional\n\n\ndef g(x: Optional[int] = None):\n    return x\n")
    assert "ruff:UP045" in {violation.rule for violation in collect_full(load_config(repo.root)).violations}


def test_comment_exclude_only_silences_the_comment_ban(repo: Repo) -> None:
    from vibe_engine.runner import collect_full

    repo.configure(OFF + '[rules]\ncomment_ban = true\ncomment_exclude = ["tests"]\n')
    repo.write("tests/t.py", "x = 1  # fine here\ny = 2  # noqa\n")
    repo.write("src/a.py", "x = 1  # not fine here\n")
    found = [(violation.rule, violation.path) for violation in collect_full(load_config(repo.root)).violations]
    assert sorted(found) == [("engine:comment-ban", "src/a.py"), ("engine:no-suppression", "tests/t.py")]


def test_init_installs_package_manager_migration_skill(repo: Repo) -> None:
    name = "package-manager-migration"
    legacy = "correction-to-rule|verify-feature"
    settings = repo.write(".claude/settings.json", json.dumps({"hooks": {"UserPromptExpansion": [
        {"matcher": legacy, "hooks": [{"type": "command", "command": "vibe-engine hook skill", "timeout": 30}]},
    ]}}))
    args = ["init", "--root", str(repo.root), "--agents", "claude,codex", "--yes"]
    assert main(args) == 0
    assert main(args) == 0
    template = (scaffold.TEMPLATES / scaffold.template_skill(name)).read_text(encoding="utf-8")
    for agent in agents.AGENTS:
        assert (repo.root / agents.skill_path(agent, name)).read_text(encoding="utf-8") == template
    expansions = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["UserPromptExpansion"]
    assert [group["matcher"] for group in expansions] == [legacy, name]


def test_committed_skill_copies_match_the_template() -> None:
    root = Path(__file__).resolve().parent.parent
    if not (root / agents.SKILL_DIRS[agents.CLAUDE]).is_dir():
        pytest.skip("只在仓库检出里有 skill 副本；源码包里没有")
    for agent in agents.AGENTS:
        for name in agents.SKILL_NAMES:
            rel = agents.skill_path(agent, name)
            template = (scaffold.TEMPLATES / scaffold.template_skill(name)).read_text(encoding="utf-8")
            assert (root / rel).read_text(encoding="utf-8") == template, f"{rel} 和模板不一致：重新运行 vibe-engine init"


def test_session_hook_summarizes_rules_within_the_limit(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    rules = "".join(
        f'[[banned]]\napi = "pkg{index}.call"\nwhy = "reason number {index} " \ninstead = "use helper {index} in src/helpers.py"\n'
        for index in range(30)
    )
    repo.configure(OFF + rules)
    assert hook.session(json.dumps({"cwd": str(repo.root), "session_id": "x"})) == 0
    out = capsys.readouterr().out
    assert "banned:pkg0.call" in out and "其余 18 条规则" in out and len(out) <= hook.SESSION_LIMIT


def test_session_hook_prioritizes_workflow_and_manual_verification(repo: Repo) -> None:
    repo.configure(OFF + """
[init]
commit_msg = true

[git_workflow]
mode = "local"
remote = "upstream"
base = "trunk"

[[command]]
name = "automatic-check"
run = "true"
gates = ["hook"]

[[command]]
name = "manual-check"
run = "true"
files = ["src/*"]
verify = true

[[command]]
name = "full-tests"
run = "sh scripts/run-tests.sh"

[[command]]
name = "deferred-check"
run = "sh scripts/run-tests.sh tests/test_agents.py"
files = ["src/*"]
verify = true
pytest_batch = "full-tests"
""")
    summary = hook.session_summary(load_config(repo.root))
    assert "local 模式，基准 upstream/trunk" in summary and "vibe-engine git start <分支名>" in summary
    assert "<type>[(scope)]: <摘要>" in summary and "feat/fix/docs/refactor/test/chore/revert" in summary
    assert "1 项关联检查命令" in summary and "manual-check" in summary
    assert "automatic-check" not in summary and "deferred-check" not in summary and "full-tests" not in summary
    assert len(summary) <= hook.SESSION_LIMIT


def test_session_hook_is_silent_outside_an_engine_repo(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert hook.session(json.dumps({"cwd": str(tmp_path)})) == 0
    assert capsys.readouterr().out == ""


def test_init_registers_the_session_hook_for_both_agents(repo: Repo) -> None:
    scaffold.init(repo.root, agents=agents.AGENTS)
    for agent in agents.AGENTS:
        assert agents.hook_state(repo.root / agents.HOOK_FILES[agent], "SessionStart").present
    again = scaffold.init(repo.root, agents=agents.AGENTS)
    assert not any("已加入" in line for line in again)


def test_codex_hook_review_status_uses_original_group_and_handler_indices(repo: Repo, homes: Path) -> None:
    path = repo.root / ".codex/hooks.json"
    command = {"type": "command", "command": "vibe-engine hook stop", "timeout": 120}
    repo.write(".codex/hooks.json", json.dumps({"hooks": {"Stop": [{"hooks": []}, {"hooks": [{"command": "other"}, command]}]}}))
    [unavailable] = codex_status.inspect(repo.root)["hooks"]
    assert unavailable["status"] == "unknown"
    user = homes / "codex" / "config.toml"
    user.parent.mkdir(parents=True)
    identity = b'{"event_name":"stop","hooks":[{"async":false,"command":"vibe-engine hook stop","timeout":120,"type":"command"}]}'
    trusted = "sha256:" + hashlib.sha256(identity).hexdigest()
    key = json.dumps(f"{path.resolve()}:stop:1:1")
    project = json.dumps(str(repo.root.resolve()))
    for flag, saved, expected in ((True, None, "unreviewed"), (True, trusted, "trusted"), (True, "sha256:old", "mismatch"), (False, trusted, "disabled")):
        text = f'[features]\nhooks = {json.dumps(flag)}\n[projects.{project}]\ntrust_level = "trusted"\n'
        if saved:
            text += f'[hooks.state.{key}]\ntrusted_hash = {json.dumps(saved)}\n'
        user.write_text(text, encoding="utf-8")
        found = codex_status.inspect(repo.root)
        assert found["project"] == "trusted"
        assert found["hooks"] == [{"scope": "project", "event": "Stop", "status": expected}]
        assert bool(codex_status.todo(found)) == (expected != "trusted")


def test_doctor_skips_codex_review_when_codex_is_not_used(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    hide_agent_clis(monkeypatch, "codex")
    repo.git("init", "-q")
    repo.write("src/app.py", "x = 1\n")
    scaffold.init(repo.root)
    lines, _ = doctor.report(load_config(repo.root))
    text = "\n".join(lines).replace(str(repo.root), "<root>")
    assert not (repo.root / ".codex").exists()
    assert "codex" not in text.lower()


def test_init_summarizes_agent_hooks_per_file_without_duplicates(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q")
    repo.write("src/app.py", "x = 1\n")
    assert main(["init", "--yes", "--no-commands", "--no-baseline", "--agents", "claude", "--root", str(repo.root)]) == 0
    out = capsys.readouterr().out.splitlines()
    gates = [line for line in out if line.startswith("agent 关卡")]
    assert gates == ["agent 关卡：.claude/settings.json：已加入 6 类钩子"]
    assert main(["init", "--yes", "--no-commands", "--no-baseline", "--agents", "claude", "--root", str(repo.root)]) == 0
    again = [line for line in capsys.readouterr().out.splitlines() if line.startswith("agent 关卡")]
    assert again in ([], ["agent 关卡：.claude/settings.json：6 类钩子已接入"])


@pytest.mark.parametrize("profile", scaffold.PROFILES)
def test_config_templates_differ_only_in_comment_language(repo: Repo, profile: str) -> None:
    english, chinese = (scaffold.render_config(profile, language) for language in ("en", "zh"))
    settings = [[line for line in text.splitlines() if not line.startswith("#")] for text in (english, chinese)]
    assert settings[0] == settings[1]
    assert load_config_text(repo, english) == load_config_text(repo, chinese)
    reference = "https://william-swl.github.io/vibe-engine/reference/engine-toml/"
    assert english.splitlines()[0].endswith(reference) and chinese.splitlines()[0].endswith(reference)
    assert not re.search(r"[一-鿿]", english)


def load_config_text(repo: Repo, text: str) -> object:
    from vibe_engine.config import parse_config

    return parse_config(text, repo.root)


def test_english_init_writes_english_config_that_purge_recognizes(repo: Repo) -> None:
    repo.git("init", "-q")
    repo.write("a.py", "x = 1\n")
    assert main(["init", "--yes", "--no-commands", "--no-baseline", "--agents", "claude", "--ui-lang", "en",
                 "--root", str(repo.root)]) == 0
    assert (repo.root / "engine.toml").read_text(encoding="utf-8").startswith("# vibe-engine configuration.")
    assert main(["uninstall", "--yes", "--purge", "--root", str(repo.root)]) == 0
    assert not (repo.root / "engine.toml").exists()


def test_session_tells_the_agent_about_suppression_ban_even_without_comment_ban(repo: Repo) -> None:
    repo.configure(OFF + "[rules]\ncomment_ban = false\nno_suppression = true\n")
    summary = hook.session_summary(load_config(repo.root))
    assert "- No suppressions such as noqa" in summary or "- 不要写 noqa" in summary
    repo.configure(OFF + "[rules]\ncomment_ban = false\nno_suppression = false\n")
    quiet = hook.session_summary(load_config(repo.root))
    assert "noqa" not in quiet


def test_autofix_tells_the_agent_which_files_were_rewritten(
    repo: Repo,
    state_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure("[hook]\nautofix = true\nreceipt = \"never\"\n")
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()
    hook.prompt(prompt_payload(repo))
    repo.write("a.py", "import os\nx = 1\n")
    assert hook.stop(stop_payload(repo)) == 0
    assert "a.py" in capsys.readouterr().out


def test_session_warns_when_no_baseline_makes_static_rules_advisory(repo: Repo) -> None:
    repo.configure(OFF)
    assert "baseline" in hook.session_summary(load_config(repo.root))
    main(["baseline", "--root", str(repo.root)])
    assert "No baseline recorded" not in hook.session_summary(load_config(repo.root))
    assert "尚未记录基线" not in hook.session_summary(load_config(repo.root))


def test_hook_command_prefers_the_running_binary_over_a_stale_local_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = tmp_path / ".local" / "bin" / "vibe-engine"
    stale.parent.mkdir(parents=True)
    stale.write_text("", encoding="utf-8")
    current = tmp_path / "venv" / "vibe-engine"
    current.parent.mkdir()
    current.write_text("", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", [str(current)])
    assert str(current.resolve()) in agents.absolute_command("stop")
    monkeypatch.setattr(sys, "argv", ["pytest"])
    assert str(stale) in agents.absolute_command("stop")
    venv = tmp_path / "project" / ".venv" / "bin" / "vibe-engine"
    venv.parent.mkdir(parents=True)
    venv.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [str(venv)])
    assert str(stale) in agents.absolute_command("stop")


@pytest.mark.parametrize("language", ["en", "zh"])
def test_init_writes_feature_map_and_skills_in_the_chosen_language(repo: Repo, language: str) -> None:
    repo.git("init", "-q")
    repo.write("a.py", "x = 1\n")
    assert main(["init", "--yes", "--no-commands", "--no-baseline", "--agents", "claude", "--ui-lang", language,
                 "--root", str(repo.root)]) == 0
    files = [repo.root / "docs" / "feature-map.md", *(repo.root / ".claude" / "skills").glob("*/SKILL.md")]
    assert len(files) == 4
    for path in files:
        has_cjk = re.search(r"[一-鿿]", path.read_text(encoding="utf-8")) is not None
        assert has_cjk == (language == "zh"), path
    assert main(["uninstall", "--yes", "--purge", "--root", str(repo.root)]) == 0
    assert not (repo.root / "docs" / "feature-map.md").exists()
