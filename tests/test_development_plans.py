from __future__ import annotations

import json
from io import StringIO

import pytest

from conftest import Repo
from vibe_engine.cli import main
from vibe_engine.config import ConfigError, load_config

MARKER = "<!-- vibe-engine: development-plan -->"
PLAN = f"{MARKER}\n# Checkout redesign\n\nSplit the implementation into two releases.\n"


def init(repo: Repo) -> int:
    return main(["init", "--root", str(repo.root), "--agents", "claude", "--advanced", "--yes", "--no-commands"])


def hook(repo: Repo, monkeypatch: pytest.MonkeyPatch, event: str, command: str, **fields: str | dict[str, str]) -> int:
    payload = json.dumps({"cwd": str(repo.root), "hook_event_name": event, "session_id": "plans", **fields})
    monkeypatch.setattr("sys.stdin", StringIO(payload))
    return main(["hook", command])


def test_session_explains_the_convention_and_init_ignores_the_default_directory(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure("[development_plans]\n")
    repo.git("init", "-q", "-b", "main")
    repo.write(".gitignore", "*.bak\n")
    assert init(repo) == 0
    installed = json.loads((repo.root / ".claude/settings.json").read_text(encoding="utf-8"))
    assert any(group["hooks"][0]["command"] == "vibe-engine hook prepare" for group in installed["hooks"]["PreToolUse"])
    ignore = (repo.root / ".gitignore").read_text(encoding="utf-8")
    assert ignore.startswith("*.bak\n")
    assert init(repo) == 0
    assert (repo.root / ".gitignore").read_text(encoding="utf-8") == ignore
    assert repo.git("check-ignore", "internal/checkout.md") == "internal/checkout.md"
    capsys.readouterr()
    assert hook(repo, monkeypatch, "SessionStart", "session") == 0
    output = capsys.readouterr().out
    assert "classify by content" in output and "internal/" in output and MARKER in output


def test_write_hook_uses_the_marker_and_enforces_configured_directory(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure('[development_plans]\ndirectory = "scratch/release plans"\n')
    repo.git("init", "-q", "-b", "main")
    assert hook(repo, monkeypatch, "PreToolUse", "prepare", tool_input={"file_path": "docs/notes.md", "content": PLAN}) == 2
    assert "scratch/release plans/" in capsys.readouterr().err
    assert not (repo.root / ".gitignore").exists()
    assert hook(repo, monkeypatch, "PreToolUse", "prepare", tool_input={"file_path": "docs/development-plan.md", "content": "# User guide\n"}) == 0
    path = "scratch/release plans/notes.md"
    assert hook(repo, monkeypatch, "PreToolUse", "prepare", tool_input={"file_path": path, "content": PLAN}) == 0
    assert repo.git("check-ignore", path) == path
    repo.write("docs/existing.md", PLAN)
    assert hook(repo, monkeypatch, "PreToolUse", "prepare", tool_input={"file_path": "docs/existing.md", "new_string": "More detail"}) == 2


def test_switching_to_git_managed_preserves_user_ignore_rules(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q", "-b", "main")
    repo.write(".gitignore", "*.bak\n")
    repo.configure('[development_plans]\ndirectory = "roadmap"\n')
    assert init(repo) == 0
    assert repo.git("check-ignore", "roadmap/checkout.md") == "roadmap/checkout.md"
    repo.configure('[development_plans]\ndirectory = "roadmap"\ngit_tracked = true\n')
    assert init(repo) == 0
    assert (repo.root / ".gitignore").read_text(encoding="utf-8") == "*.bak\n"
    repo.write("roadmap/checkout.md", PLAN)
    repo.git("add", "roadmap/checkout.md")
    repo.configure('[development_plans]\ndirectory = "roadmap"\n')
    assert init(repo) == 2
    assert "已含 Git 跟踪" in capsys.readouterr().err
    assert repo.git("ls-files", "roadmap/checkout.md") == "roadmap/checkout.md"


def test_changing_the_directory_keeps_previously_private_plans_ignored(repo: Repo) -> None:
    repo.git("init", "-q", "-b", "main")
    repo.configure('[development_plans]\ndirectory = "first"\n')
    assert init(repo) == 0
    repo.write("first/checkout.md", PLAN)
    repo.configure('[development_plans]\ndirectory = "second"\n')
    assert init(repo) == 0
    assert repo.git("check-ignore", "first/checkout.md", "second/checkout.md").splitlines() == [
        "first/checkout.md", "second/checkout.md",
    ]


def test_stop_hook_catches_a_marked_plan_written_without_a_file_tool(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure("[development_plans]\n")
    repo.commit_all()
    assert hook(repo, monkeypatch, "UserPromptSubmit", "prompt") == 0
    repo.write("docs/notes.md", PLAN)
    assert hook(repo, monkeypatch, "Stop", "stop") == 2
    assert "engine:development-plan" in capsys.readouterr().err


def test_gate_uses_the_new_plan_directory_on_migration(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from vibe_engine.guard import run_guard

    repo.configure('development_plans = { directory = "old", git_tracked = true }')
    repo.write("old/notes.md", PLAN)
    repo.commit_all()
    assert hook(repo, monkeypatch, "UserPromptSubmit", "prompt") == 0
    repo.configure('development_plans = { directory = "new", git_tracked = true }')
    (repo.root / "old").rename(repo.root / "new")
    assert hook(repo, monkeypatch, "Stop", "stop") == 0
    assert run_guard(repo.root, "HEAD")[0]


def test_removing_plan_policy_requires_a_new_record(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from vibe_engine.guard import run_guard

    repo.configure('[development_plans]')
    repo.commit_all()
    assert hook(repo, monkeypatch, "UserPromptSubmit", "prompt") == 0
    repo.configure('')
    repo.write("docs/notes.md", PLAN)
    assert hook(repo, monkeypatch, "Stop", "stop") == 2
    error = capsys.readouterr().err
    assert 'development_plans.enabled off' in error and 'engine:development-plan' in error
    valid, lines = run_guard(repo.root, "HEAD")
    assert not valid and any('engine:development-plan' in line for line in lines)
    repo.configure('[[loosened]]\nwhat="development_plans.enabled off"\nwhy="计划已迁移至共享文档"\ndate="2026-11-30"\n')
    assert run_guard(repo.root, "HEAD")[0]
    assert hook(repo, monkeypatch, "Stop", "stop") == 0


@pytest.mark.parametrize("directory", ["../private", "/private", ".git/notes", "docs/*", "docs//notes"])
def test_rejects_unsafe_directory_settings(repo: Repo, directory: str) -> None:
    repo.configure(f"[development_plans]\ndirectory = {json.dumps(directory)}\n")
    with pytest.raises(ConfigError, match="相对目录"):
        load_config(repo.root)


def test_repo_root_alias_still_requires_the_configured_directory(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.configure("[development_plans]\n")
    (repo.root / "internal").mkdir()
    (repo.root / "docs").symlink_to(repo.root / "internal", target_is_directory=True)
    alias = repo.root.with_name(repo.root.name + "-alias")
    alias.symlink_to(repo.root, target_is_directory=True)
    (repo.root / "old.md").write_bytes(PLAN.encode("utf-8-sig"))
    assert hook(repo, monkeypatch, "PreToolUse", "prepare", cwd=str(alias), tool_input={
        "file_path": "old.md", "old_string": "Checkout", "new_string": "Release",
    }) == 2
    assert hook(repo, monkeypatch, "PreToolUse", "prepare", cwd=str(alias), tool_input={
        "file_path": "internal/notes.md", "content": PLAN,
    }) == 0
    assert hook(repo, monkeypatch, "PreToolUse", "prepare", cwd=str(alias), tool_input={
        "file_path": "docs/notes.md", "content": PLAN,
    }) == 2


def test_symlink_cannot_send_a_plan_out_of_its_directory(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.configure("[development_plans]\n")
    repo.write("docs/notes.md", "# Guide\n")
    (repo.root / "internal").mkdir()
    (repo.root / "internal/notes.md").symlink_to(repo.root / "docs/notes.md")
    assert hook(repo, monkeypatch, "PreToolUse", "prepare", tool_input={"file_path": "internal/notes.md", "content": PLAN}) == 2
    assert not (repo.root / ".gitignore").exists()
