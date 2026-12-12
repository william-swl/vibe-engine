from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import Repo
from test_gates import _stop, cli
from test_init_wizard import DOWN, ENTER, _init, _keys

from vibe_engine import agents, baseline, git_workflow, hook, loosening, scaffold
from vibe_engine.config import GitWorkflow, load_config, parse_config
from vibe_engine.guard import run_guard


@pytest.mark.parametrize("git_available", [True, False])
def test_prepare_allows_writes_with_workflow_off_during_detached_merge(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, git_available: bool,
) -> None:
    repo.configure('[git_workflow]\nmode = "off"\n')
    path = repo.write("app.py", "x = 1\n")
    repo.commit_all()
    repo.git("checkout", "-b", "feature")
    repo.write("feature.py", "x = 2\n")
    repo.commit_all()
    repo.git("checkout", "--detach", "main")
    repo.git("merge", "--no-commit", "--no-ff", "feature")
    receipt = repo.write(".git/vibe-engine-finish-merge.json", "[]")
    if not git_available:
        monkeypatch.setenv("PATH", str(repo.root / "empty-path"))
    assert not git_workflow.can_resolve_conflict(repo.root, path)
    assert receipt.exists()

    def unexpected(*_args: object) -> None:
        pytest.fail("disabled Git workflow must not consult Git")

    monkeypatch.setattr(git_workflow, "can_resolve_conflict", unexpected)
    monkeypatch.setattr(git_workflow, "prepare", unexpected)
    payload = json.dumps({"hook_event_name": "PreToolUse", "cwd": str(repo.root), "tool_input": {"file_path": str(path)}})
    assert hook.prepare(payload) == 0


def test_conflict_lookup_removes_receipt_after_merge_ends(repo: Repo) -> None:
    path = repo.write("app.py", "x = 1\n")
    repo.commit_all()
    receipt = repo.write(".git/vibe-engine-finish-merge.json", "[]")
    assert not git_workflow.can_resolve_conflict(repo.root, path)
    assert not receipt.exists()


@pytest.mark.parametrize("mode", ["local", "pr"])
def test_delivery_refreshes_remote_refs_under_operation_lock(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    policy = GitWorkflow(mode=mode)
    operations: list[Path] = []
    fetches: list[Path] = []

    @contextmanager
    def operation(root: Path) -> Iterator[None]:
        operations.append(root)
        try:
            yield
        finally:
            operations.pop()

    def fetch(root: Path, settings: GitWorkflow) -> str:
        assert operations == [root]
        assert settings == policy
        fetches.append(root)
        return "remote"

    monkeypatch.setattr(git_workflow, "_operation", operation)
    monkeypatch.setattr(git_workflow, "_fetch", fetch)
    if mode == "local":
        monkeypatch.setattr(git_workflow, "_push_target", lambda *_: ("", "", "url"))
        monkeypatch.setattr(git_workflow, "_push", lambda *_: None)
        update = git_workflow.PushUpdate(str(repo.root), "origin", "url", policy.base_ref, "previous", "remote")
        git_workflow._push_local(repo.root, policy, update)
    else:
        monkeypatch.setattr(git_workflow, "_ancestor", lambda *_: False)
        monkeypatch.setattr(git_workflow, "_integrate", lambda *_: "feature")
        monkeypatch.setattr(git_workflow, "_run", lambda _, *args: args[-1])
        monkeypatch.setattr(git_workflow, "_validate", lambda *_, **__: None)
        monkeypatch.setattr(git_workflow, "_require_candidate", lambda *_: None)
        assert git_workflow._finish_pr(repo.root, policy, "feature", "remote", False, compact=False) == ("feature", "")
    assert fetches == [repo.root]


JS_PATTERN = 'pattern = "debugger"\nname = "debugger"\n'
TS_SYNTAX = 'syntax = "typescript"\n'
JS_BAN = 'languages = ["js"]\n\n[[banned]]\nlang = "js"\nwhy = "legacy API"\ninstead = "remove it"\n'


@pytest.mark.parametrize(
    "rule, constraint, source, name",
    [
        ('import = "react"\n', 'names = ["useEffect"]\n', 'import React from "react";\n', "react"),
        (JS_PATTERN, TS_SYNTAX, "debugger;\n", "debugger"),
    ],
)
def test_guard_and_stop_allow_baselining_new_js_ban_coverage(
    repo: Repo, rule: str, constraint: str, source: str, name: str,
) -> None:
    repo.configure(JS_BAN + rule + constraint)
    repo.write("app.js", source)
    assert cli(repo, "baseline") == 0
    repo.commit_all()

    repo.configure(JS_BAN + rule)
    assert cli(repo, "baseline", "--rule", f"banned:{name}") == 0
    stored = baseline.load(repo.root)
    assert stored and {key[:2] for key in stored} == {(f"banned:{name}", "app.js")}
    ok, lines = run_guard(repo.root, "main")
    assert ok, lines
    assert hook.stop(_stop(repo.root)) == 0


def test_removing_typescript_syntax_limit_still_protects_existing_typescript(repo: Repo) -> None:
    repo.configure(JS_BAN + JS_PATTERN + TS_SYNTAX)
    repo.write("app.ts", "export {};\n")
    assert cli(repo, "baseline") == 0
    repo.commit_all()
    repo.configure(JS_BAN + JS_PATTERN)
    repo.write("app.ts", "debugger;\n")
    assert cli(repo, "baseline", "--rule", "banned:debugger") == 0
    ok, lines = run_guard(repo.root, "main")
    assert not ok
    assert any("[banned:debugger] 0 → 1" in line for line in lines)


def test_limiting_js_pattern_to_typescript_is_a_loosening(repo: Repo) -> None:
    unrestricted = parse_config(JS_BAN + JS_PATTERN, repo.root)
    typescript = parse_config(JS_BAN + JS_PATTERN + TS_SYNTAX, repo.root)
    assert loosening.diff(unrestricted, typescript) == ["banned:debugger narrowed scope"]
    assert loosening.diff(typescript, unrestricted) == []


def test_install_keeps_migration_and_adds_core_skill_expansion(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    event = "UserPromptExpansion"
    command = "vibe-engine hook skill"
    migration = agents.hook_group(agents.CLAUDE, command, event, agents.MIGRATION_SKILL)
    path.write_text(json.dumps({"hooks": {event: [migration]}}), encoding="utf-8")
    for _ in range(2):
        agents.ensure_hooks(path, agents.CLAUDE, agents.BARE_COMMAND, "vibe-engine hook prompt")
    settings = json.loads(path.read_text(encoding="utf-8"))
    assert settings["hooks"][event] == [migration, agents.hook_group(agents.CLAUDE, command, event, "|".join(agents.CORE_SKILLS))]


def test_install_matches_edit_hook_by_matcher_without_command_word(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    event = "PostToolUse"
    command = "vibe-engine hook edit"
    agents.ensure_hook(path, agents.CLAUDE, command, event, matcher="Edit")
    agents.ensure_hook(path, agents.CLAUDE, command, event, matcher="Write")
    entries = agents.hook_entries(path, event)
    assert [group["matcher"] for _, _, group, _ in entries] == ["Edit", "Write"]


def test_purge_removes_engine_dir_after_restoring_user_settings(repo: Repo) -> None:
    original = '{"custom": true}\n'
    settings = repo.write(".claude/settings.json", original)
    repo.write("app.py", "x = 1\n")
    assert _init(repo, "--yes") == 0
    assert settings.read_text(encoding="utf-8") != original
    assert (repo.root / ".engine/init-state.json").is_file()
    assert cli(repo, "uninstall", "--yes", "--purge") == 0
    assert settings.read_text(encoding="utf-8") == original
    assert not (repo.root / ".engine").exists()


def test_legacy_purge_removes_template_data_when_generated_wiring_remains(repo: Repo) -> None:
    config = repo.configure(scaffold.render_config("minimal"))
    assert _init(repo, "--yes") == 0
    (repo.root / ".engine/init-state.json").unlink()
    assert cli(repo, "uninstall", "--yes", "--purge") == 0
    assert not config.exists()


def test_init_reenables_ruff_with_only_the_selected_group(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.configure('[ruff]\nenabled = false\nselect = ["F", "E9", "B", "PLE"]\nextend_select = ["ANN", "T100"]\n')
    repo.write("app.py", "x = 1\n")
    with _keys(monkeypatch, ENTER + DOWN * 2 + " " + ENTER * 4 + "Enable only the selected rules" + ENTER):
        assert _init(repo, "--no-commands") == 0
    config = load_config(repo.root)
    assert config.ruff_enabled
    assert config.ruff_select == ()
    assert config.ruff_extend_select == ("T100",)


@pytest.mark.parametrize("previous_severity, expected_severity", [("info", "warning"), ("style", "warning"), ("error", "error")])
def test_init_reenables_shellcheck_at_basics_severity(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, previous_severity: str, expected_severity: str,
) -> None:
    repo.configure(
        f'languages = ["shell"]\n[shellcheck]\nenabled = false\nseverity = "{previous_severity}"\n'
        'enable = ["check-set-e-suppressed"]\n'
    )
    repo.write("app.sh", "#!/bin/sh\ntrue\n")
    with _keys(monkeypatch, ENTER + " " + ENTER * 4 + "Enable only the selected severity" + ENTER):
        assert _init(repo, "--no-commands") == 0
    config = load_config(repo.root)
    assert config.shellcheck_enabled
    assert config.shellcheck_severity == expected_severity
    assert not config.shellcheck_enable
