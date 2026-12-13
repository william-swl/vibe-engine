from __future__ import annotations

import json
import os
import shlex
import tempfile
from pathlib import Path

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import __version__, events, hook, rules_edit, scaffold, touch
from vibe_engine.cli import main
from vibe_engine.config import BASELINE_NAME, CONFIG_NAME, ConfigError, load_config
from vibe_engine.guard import run_guard


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def baselined(repo: Repo) -> None:
    repo.configure()
    repo.write("a.py", "x = 1  # old\n")
    cli(repo, "baseline")
    repo.commit_all()


def test_guard_blocks_a_baseline_that_grew(repo: Repo) -> None:
    baselined(repo)
    repo.write("a.py", "x = 1  # old\ny = 2  # sneaked in\n")
    assert cli(repo, "baseline", "--reset") == 0
    ok, lines = run_guard(repo.root, "main")
    assert not ok
    assert any("sneaked in" in line for line in lines)


def test_missing_baseline_is_blocked_in_stop_and_guard(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    baselined(repo)
    payload = _stop(repo.root)
    hook.prompt(payload)
    (repo.root / BASELINE_NAME).unlink()
    assert hook.stop(payload) == hook.BLOCK
    assert "请恢复" in capsys.readouterr().err
    ok, lines = run_guard(repo.root, "main")
    assert not ok
    assert any(BASELINE_NAME in line and "请恢复" in line for line in lines)


@pytest.mark.parametrize("committed", [False, True])
def test_stop_reports_missing_config(repo: Repo, capsys: pytest.CaptureFixture[str], committed: bool) -> None:
    repo.configure(NO_RUFF)
    if committed:
        repo.commit_all()
    payload = _stop(repo.root)
    if not committed:
        hook.prompt(payload)
    (repo.root / "engine.toml").rename(repo.root / "old.toml")
    assert [hook.stop(payload) for _ in range(4)] == [2, 2, 2, 0]
    assert "engine.toml 已丢失" in capsys.readouterr().err


def test_stop_checks_dirty_frozen_paths_without_a_session(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(NO_RUFF + '\n[[frozen]]\npaths = ["a.py"]\nwhy = "stable"\ninstead = "add a module"\n')
    repo.write("a.py", "x = 1\n")
    repo.commit_all()
    repo.write("a.py", "x = 2\n")
    assert hook.stop(_stop(repo.root, session="")) == hook.BLOCK
    assert "frozen:a.py" in capsys.readouterr().err


def test_frozen_glob_is_enforced_by_stop_and_guard(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(NO_RUFF + '\n[[frozen]]\npaths = ["proto/**/schema?.txt"]\nwhy = "stable"\ninstead = "add a version"\n')
    repo.write("proto/v1/schema1.txt", "old")
    repo.commit_all()
    payload = _stop(repo.root)
    hook.prompt(payload)
    repo.write("proto/v1/schema1.txt", "new")
    repo.write("proto/v1/schema10.txt", "new")
    assert hook.stop(payload) == hook.BLOCK
    output = capsys.readouterr().err
    assert "proto/v1/schema1.txt" in output and "schema10.txt" not in output
    ok, lines = run_guard(repo.root, "main")
    assert not ok
    assert any("frozen:proto/**/schema?.txt" in line and "schema1.txt" in line for line in lines)


def test_guard_allows_tightening_and_renames(repo: Repo) -> None:
    baselined(repo)
    (repo.root / "a.py").rename(repo.root / "b.py")
    assert cli(repo, "check") == 0
    assert run_guard(repo.root, "main")[0]
    repo.write("b.py", "x = 1\n")
    assert cli(repo, "check") == 0
    assert run_guard(repo.root, "main")[0]


def test_guard_allows_the_backlog_of_a_newly_added_rule(repo: Repo) -> None:
    repo.configure()
    repo.write("a.py", 'print("legacy")\n')
    cli(repo, "baseline")
    repo.commit_all()
    cli(repo, "rule", "ban", "print", "--why", "stdout is not collected", "--instead", "use logging")
    cli(repo, "baseline", "--rule", "banned:print")
    assert run_guard(repo.root, "main")[0]
    assert hook.stop(_stop(repo.root)) == 0
    repo.commit_all("adopt rule")
    repo.write("b.py", 'print("more")\n')
    cli(repo, "baseline", "--reset")
    assert not run_guard(repo.root, "main")[0]


def test_guard_allows_baseline_growth_only_in_the_new_scope_of_a_ban(repo: Repo) -> None:
    ban = '\n[[banned]]\napi = "print"\nwhy = "stdout is not collected"\ninstead = "use logging"\n'
    previous = NO_RUFF + ban + 'paths = ["a"]\n' + ban + 'paths = ["b"]\n'
    repo.configure(previous)
    repo.write("c/legacy.py", 'print("legacy")\n')
    assert cli(repo, "baseline") == 0
    repo.commit_all()

    repo.configure(previous.replace('paths = ["a"]', 'paths = ["a", "c"]'))
    assert cli(repo, "baseline", "--rule", "banned:print") == 0
    assert cli(repo, "check", "--gate", "ci") == 0
    assert run_guard(repo.root, "main")[0]
    assert hook.stop(_stop(repo.root)) == 0

    repo.write("b/new.py", 'print("legacy")\n')
    assert cli(repo, "baseline", "--rule", "banned:print") == 0
    ok, lines = run_guard(repo.root, "main")
    assert not ok
    assert any('0 → 1 处：print("legacy")' in line for line in lines)
    assert hook.stop(_stop(repo.root)) == hook.BLOCK


def test_guard_blocks_ruff_growth_unless_ruff_itself_was_upgraded(repo: Repo) -> None:
    repo.configure("")
    repo.write("a.py", "x = 1\n")
    cli(repo, "baseline")
    repo.commit_all()
    repo.write("b.py", "import os\n")
    cli(repo, "baseline", "--rule", "ruff:")
    assert not run_guard(repo.root, "main")[0]

    stored = repo.root / BASELINE_NAME
    data = json.loads(repo.git("show", "main:" + BASELINE_NAME))
    data["tools"]["ruff"] = "0.0.1"
    current = stored.read_text(encoding="utf-8")
    stored.write_text(json.dumps(data), encoding="utf-8")
    repo.commit_all("pretend the base used an older ruff")
    stored.write_text(current, encoding="utf-8")
    assert run_guard(repo.root, "main")[0]
    repo.write("c.py", "x = 1  # comment\n")
    cli(repo, "baseline", "--reset")
    assert not run_guard(repo.root, "main")[0]


def test_guard_allows_engine_rule_backlog_after_an_engine_upgrade(repo: Repo) -> None:
    baselined(repo)
    stored = repo.root / BASELINE_NAME
    data = json.loads(stored.read_text(encoding="utf-8"))
    data["tools"]["vibe-engine"] = "0.0.1"
    current = stored.read_text(encoding="utf-8")
    stored.write_text(json.dumps(data), encoding="utf-8")
    repo.commit_all("pretend the base used an older engine")
    stored.write_text(current, encoding="utf-8")
    repo.write("b.py", "x = 1  # newly detected\n")
    cli(repo, "baseline", "--rule", "engine:")
    assert run_guard(repo.root, "main")[0]


def test_guard_passes_on_first_adoption_and_fails_on_unknown_ref(repo: Repo) -> None:
    repo.write("a.py", "x = 1  # old\n")
    repo.commit_all()
    repo.configure()
    cli(repo, "baseline")
    assert run_guard(repo.root, "main")[0]
    assert not run_guard(repo.root, "origin/missing")[0]


def test_init_wires_the_gates_and_is_repeatable(repo: Repo) -> None:
    repo.write(
        ".claude/settings.json",
        json.dumps({"permissions": {"allow": ["x"]}, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other"}]}]}}),
    )
    repo.git("init", "-q", "-b", "main")
    scaffold.init(repo.root)
    config = repo.root / CONFIG_NAME
    config.write_text(config.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    edited = config.read_text(encoding="utf-8")
    scaffold.init(repo.root)

    settings = json.loads((repo.root / ".claude/settings.json").read_text(encoding="utf-8"))
    commands = [entry["command"] for group in settings["hooks"]["Stop"] for entry in group["hooks"]]
    assert commands == ["other", scaffold.HOOK_COMMAND]
    assert settings["permissions"] == {"allow": ["x"]}
    assert config.read_text(encoding="utf-8") == edited
    config_after = load_config(repo.root)
    assert config_after.ruff_select == ("F", "E9", "B", "PLE") and config_after.comment_ban is False and config_after.no_suppression is True
    assert os.access(repo.root / ".githooks/pre-commit", os.X_OK)
    assert repo.git("config", "--get", "core.hooksPath") == ".githooks"
    assert (repo.root / ".claude/skills/correction-to-rule/SKILL.md").is_file()
    assert (repo.root / "docs/feature-map.md").is_file()
    assert (repo.root / ".github/workflows/vibe-engine.yml").is_file()


def test_init_baseline_reports_checker_failure_and_can_be_retried(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.write("a.py", "value = 1\n")
    invalid = repo.write("ruff.toml", "invalid-ruff-option = true\n")
    assert cli(repo, "init", "--baseline", "--agents", "claude") == 2
    error = capsys.readouterr().err
    assert "没有记录基线" in error and "invalid-ruff-option" in error
    assert (repo.root / CONFIG_NAME).is_file()
    assert (repo.root / "docs" / "feature-map.md").is_file()
    assert not (repo.root / BASELINE_NAME).exists()

    invalid.unlink()
    assert cli(repo, "init", "--baseline", "--agents", "claude") == 0
    assert (repo.root / BASELINE_NAME).is_file()


def test_init_generates_a_workflow_pinned_to_its_version(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q")
    assert cli(repo, "init", "--agents", "codex") == 0
    output = capsys.readouterr().out
    assert "CI 关卡：创建 .github/workflows/vibe-engine.yml" in output
    workflow = repo.root / ".github/workflows/vibe-engine.yml"
    assert f"pip install -- vibe-engine=={__version__}" in workflow.read_text(encoding="utf-8")
    assert cli(repo, "init", "--agents", "codex", "--install-spec", ".[dev]") == 0
    assert "保留已有 .github/workflows/vibe-engine.yml" in capsys.readouterr().out
    assert f"pip install -- vibe-engine=={__version__}" in workflow.read_text(encoding="utf-8")
    assert cli(repo, "init", "--agents", "codex", "--force", "--install-spec", ".[dev]") == 0
    assert "pip install -- '.[dev]'" in workflow.read_text(encoding="utf-8")


@pytest.mark.parametrize(("step", "direct"), [
    ("run: vibe-engine check --gate ci", True),
    ('run: "vibe-engine check --gate=ci" # comment', True),
    ("run: >-\n          vibe-engine check\n          --gate ci", True),
    ('run: \'echo "vibe-engine check --gate ci"\'', False),
    ('name: "vibe-engine check --gate ci"\n        run: sh scripts/check.sh', False),
    ("run: sh scripts/check.sh # vibe-engine check --gate ci", False),
    ("uses: ./.github/actions/check", False),
    ("run: [invalid yaml", False),
])
def test_init_generates_workflow_and_only_warns_of_direct_checks(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    step: str,
    direct: bool,
) -> None:
    repo.git("init", "-q")
    existing = f"jobs:\n  check:\n    steps:\n      - {step}\n"
    workflow = repo.write(".github/workflows/ci.yaml", existing)
    assert cli(repo, "init", "--agents", "codex") == 0
    output = capsys.readouterr().out
    assert ("在 .github/workflows/ci.yaml 中也找到 `vibe-engine check --gate ci`" in output) is direct
    assert workflow.read_text(encoding="utf-8") == existing
    assert (workflow.parent / "vibe-engine.yml").is_file()
    assert cli(repo, "doctor") == 0
    assert "--install-spec" not in capsys.readouterr().out


def test_init_quotes_explicit_ci_install_source(repo: Repo) -> None:
    repo.git("init", "-q")
    scaffold.init(repo.root, install_spec="git+https://example.com/vibe-engine.git")
    workflow = (repo.root / ".github/workflows/vibe-engine.yml").read_text(encoding="utf-8")
    command = next(line.strip() for line in workflow.splitlines() if line.strip().startswith("pip install"))
    assert shlex.split(command) == ["pip", "install", "--", "git+https://example.com/vibe-engine.git"]
    assert "permissions:\n  contents: read\n" in workflow
    assert "BASE_REF: ${{ github.base_ref }}" in workflow
    assert 'vibe-engine guard --base "origin/$BASE_REF"' in workflow
    assert "if: github.event_name == 'push' && !github.event.created && !github.event.deleted" in workflow
    assert "BEFORE_SHA: ${{ github.event.before }}" in workflow
    assert 'vibe-engine guard --base "$BEFORE_SHA"' in workflow


def test_init_leaves_pre_commit_framework_config_alone(repo: Repo) -> None:
    repo.git("init", "-q")
    repo.write(".pre-commit-config.yaml", "repos: []\n")
    lines = scaffold.init(repo.root)
    assert not (repo.root / ".githooks").exists()
    assert (repo.root / ".pre-commit-config.yaml").read_text(encoding="utf-8") == "repos: []\n"
    assert any("id: vibe-engine" in line for line in lines)


def test_rule_ban_round_trips_awkward_messages(repo: Repo) -> None:
    repo.configure()
    why = '轮询会掩盖竞态\\等待\n第二行'
    instead = 'use "wait_until" 而不是 sleep'
    rules_edit.add_banned(repo.root, "time.sleep", why, instead, ["src"], ["src/clock.py"])
    item = load_config(repo.root).banned[0]
    assert (item.api, item.why, item.instead) == ("time.sleep", why, instead)
    assert (item.paths, item.except_paths) == (("src",), ("src/clock.py",))
    before = (repo.root / CONFIG_NAME).read_text(encoding="utf-8")
    assert "已存在" in rules_edit.add_banned(repo.root, "time.sleep", "w", "other", ["src"], ["src/clock.py"])
    with pytest.raises(ConfigError):
        rules_edit.add_banned(repo.root, "not a name", "w", "i", [], [])
    with pytest.raises(ConfigError):
        rules_edit.add_banned(repo.root, "os.system", "same", "same", [], [])
    assert (repo.root / CONFIG_NAME).read_text(encoding="utf-8") == before


def test_rule_boundary_is_appended_and_enforced(repo: Repo) -> None:
    repo.configure()
    repo.write("app/ui.py", "import app.db\n")
    added = cli(
        repo, "rule", "boundary", "app.ui", "--forbid", "app.db",
        "--why", "views must not know the schema", "--instead", "go through app.services",
    )
    assert added == 0
    assert cli(repo, "check") == 1


def test_rule_guide_adds_repo_advice_to_an_existing_rule(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure("")
    repo.write("a.py", "import os\n")
    assert cli(repo, "rule", "guide", "ruff:F401", "--instead", "delete the unused import") == 0
    capsys.readouterr()
    assert cli(repo, "check") == 1
    assert "本仓做法：delete the unused import" in capsys.readouterr().out


def test_stop_hook_blocks_then_releases_after_repeated_failures(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(repo.root / "tmp-state"))
    (repo.root / "tmp-state").mkdir()
    repo.configure()
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.write("a.py", "x = 1  # new\n")
    payload = json.dumps({"cwd": str(repo.root), "session_id": "session-1"})
    assert [hook.stop(payload) for _ in range(hook.MAX_BLOCKS)] == [hook.BLOCK] * hook.MAX_BLOCKS
    assert "engine:comment-ban" in capsys.readouterr().err
    assert hook.stop(payload) == 0
    assert hook.stop(payload) == hook.BLOCK
    repo.write("a.py", "x = 1\n")
    assert hook.stop(payload) == 0


def test_stop_hook_is_silent_outside_an_engine_repo(tmp_path: Path) -> None:
    assert hook.stop(json.dumps({"cwd": str(tmp_path)})) == 0
    assert hook.stop("not json") in (0, hook.BLOCK)


def _stop(root: Path, session: str = "s1", **extra: object) -> str:
    return json.dumps({"cwd": str(root), "session_id": session, **extra})


def test_hook_state_is_kept_per_repo_even_without_a_session_id(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from vibe_engine import statefiles

    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    assert statefiles.path(first, "", "state") is None
    assert statefiles.path(second, "", "state") is None
    assert statefiles.path(first, "s1", "state") != statefiles.path(second, "s1", "state")
    assert statefiles.path(first, "s1", "state") != statefiles.path(first, "s2", "state")
    assert statefiles.path(first, "s/1", "state") != statefiles.path(first, "s1", "state")


def test_receipt_modes(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.write("a.py", "x = 1\n")
    repo.commit_all()
    for mode, expected in (("changes", True), ("always", True), ("never", False)):
        repo.configure(f"[hook]\nreceipt = \"{mode}\"\n{NO_RUFF}")
        main(["baseline", "--root", str(repo.root), "--reset"])
        repo.write("a.py", f"x = {len(mode)}\n")
        capsys.readouterr()
        assert hook.stop(_stop(repo.root, mode)) == 0
        assert ("本轮改了" in capsys.readouterr().out) is expected


def test_receipt_rejects_an_unknown_mode(repo: Repo) -> None:
    repo.configure('[hook]\nreceipt = "loud"\n')
    with pytest.raises(ConfigError):
        load_config(repo.root)


def test_release_notice_reaches_the_user_and_names_what_is_left(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure()
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.write("a.py", "x = 1  # new\n")
    payload = _stop(repo.root, "rel")
    for _ in range(hook.MAX_BLOCKS):
        hook.stop(payload)
    capsys.readouterr()
    assert hook.stop(payload) == 0
    out = capsys.readouterr().out
    assert "engine:comment-ban 1 处" in json.loads(out)["systemMessage"]


def test_events_record_gate_and_duration(repo: Repo) -> None:
    repo.configure()
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.write("a.py", "x = 2\n")
    hook.stop(_stop(repo.root, "ev"))
    last = events.load(repo.root)[-1]
    assert last["gate"] == "hook" and isinstance(last["ms"], int)


def test_guard_advises_review_of_linter_configuration_changes(repo: Repo) -> None:
    repo.configure()
    repo.write("nested/.ruff.toml", "line-length = 100\n")
    repo.commit_all()
    repo.git("rm", "nested/.ruff.toml")
    repo.write(".shellcheckrc", "shell=bash\n")
    repo.write("mypy.ini", "[mypy]\nwarn_unused_configs = true\n")
    ok, lines = run_guard(repo.root, "main")
    assert ok
    for name in ("nested/.ruff.toml", ".shellcheckrc", "mypy.ini"):
        assert any(f"工具配置 {name}" in line for line in lines)


def test_touch_counts_files_in_the_first_commit_after_prompt(repo: Repo) -> None:
    repo.git("init", "-q", "-b", "main")
    repo.write("first.py", "x = 1\n")
    touch.save(repo.root, "first-commit")
    repo.commit_all()
    assert touch.touched(repo.root, "first-commit") == {"first.py"}


def test_corrupt_baseline_uses_stop_retry_limit(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure()
    repo.write(BASELINE_NAME, "{")
    payload = json.dumps({"cwd": str(repo.root), "session_id": "corrupt-baseline"})
    assert [hook.stop(payload) for _ in range(4)] == [2, 2, 2, 0]
    assert BASELINE_NAME in capsys.readouterr().err


@pytest.mark.parametrize("partial", [False, True])
def test_commit_requires_tightened_baseline_without_rewriting_it(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    partial: bool,
) -> None:
    repo.configure('[rules]\ncomment_ban = true\n' + NO_RUFF)
    repo.write("a.py", "x = 1  # old\n")
    assert cli(repo, "baseline") == 0
    repo.commit_all()
    original = (repo.root / BASELINE_NAME).read_bytes()
    repo.write("a.py", "x = 1\n")
    repo.git("add", "a.py")
    if partial:
        repo.write("scratch.txt", "untracked\n")
    assert cli(repo, "check", "--gate", "commit") == 1
    assert "基线比现状宽松" in capsys.readouterr().out
    assert (repo.root / BASELINE_NAME).read_bytes() == original
    assert cli(repo, "check") == 0
    repo.git("add", BASELINE_NAME)
    assert cli(repo, "check", "--gate", "commit") == 0


@pytest.mark.parametrize("broken", [b"{", b"\xff"])
def test_reset_can_replace_corrupt_baseline(repo: Repo, broken: bytes) -> None:
    repo.configure(NO_RUFF)
    path = repo.root / BASELINE_NAME
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(broken)
    assert cli(repo, "baseline", "--reset") == 0
    assert json.loads(path.read_text(encoding="utf-8"))["entries"] == {}


def test_stop_reports_linter_configuration_changes(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(NO_RUFF)
    repo.commit_all()
    payload = _stop(repo.root)
    hook.prompt(payload)
    repo.write("nested/mypy.ini", "[mypy]\n")
    assert hook.stop(payload) == 0
    assert "nested/mypy.ini" in json.loads(capsys.readouterr().out)["systemMessage"]
