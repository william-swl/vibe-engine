from __future__ import annotations

import json
import shlex
import sys
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
import yaml
from conftest import Repo
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from vibe_engine import agents, baseline, detect, doctor, init_toml, init_wizard, rules_verify, scaffold
from vibe_engine.cli import main
from vibe_engine.config import DEFAULT_RUFF_SELECT, load_config, parse_config

UP = "\x1b[A"
DOWN = "\x1b[B"
ENTER = "\r"
ESC = "\x1b"


@contextmanager
def _keys(monkeypatch: pytest.MonkeyPatch, keys: str, *answers: str) -> Iterator[None]:
    values = iter(answers)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: next(values))
    with create_pipe_input() as terminal, create_app_session(input=terminal, output=DummyOutput()):
        terminal.send_text(keys)
        yield


def _init(repo: Repo, *args: str) -> int:
    return main(["init", "--root", str(repo.root), "--agents", "claude", *args])


def test_fresh_wizard_shows_at_most_two_pages(repo: Repo) -> None:
    config = parse_config(scaffold.render_config("balanced"), repo.root)
    assert [title for title, _ in init_wizard.pages(config, {}, True, False)] == ["通用约束"]
    repo.write("app.py", "value = 1\n")
    assert [title for title, _ in init_wizard.pages(config, {}, True, False)] == ["通用约束", "Python"]
    repo.write("app.sh", "#!/bin/sh\ntrue\n")
    repo.write("app.ts", "const value = 1;\n")
    core, languages = init_wizard.pages(config, {}, True, False)
    assert {option.key for option in core[1]} == {"no_suppression", "cycles", "docs"}
    assert {"python-basics", "shell-basics", "js-debug"} <= {option.key for option in languages[1]}
    full = init_wizard.pages(config, {}, True, False, advanced=True)
    assert [title for title, _ in full] == ["通用约束", "Python", "Shell", "JS / TS", "项目工作流", "Agent 检查", "安装范围"]


@pytest.mark.parametrize("shared", [False, True])
def test_clone_activation_preserves_tracked_configuration_and_skips_checks(
    repo: Repo, capsys: pytest.CaptureFixture[str], shared: bool,
) -> None:
    path = repo.configure('[[command]]\nname = "existing"\nrun = "touch executed"\n')
    stored = repo.write(".engine/baseline.json", '{"version": 1, "entries": {}}\n')
    if shared:
        repo.write(".githooks/pre-commit", scaffold.GIT_HOOK).chmod(0o755)
    repo.commit_all()
    assert _init(repo, "--yes") == 0
    assert doctor.commit_gate(repo.root)["active"]
    assert path.read_bytes() == b'[[command]]\nname = "existing"\nrun = "touch executed"\n'
    assert stored.read_bytes() == b'{"version": 1, "entries": {}}\n'
    assert repo.git("diff", "--name-only", "HEAD") == ""
    assert (repo.root / ".engine/.gitignore").is_file()
    assert (repo.root / ".claude/settings.json").is_file()
    assert not (repo.root / "executed").exists()
    output = capsys.readouterr().out
    assert "环境诊断" in output and "首次检查" not in output


def test_clone_prompt_activates_on_yes(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo.git("init", "-q")
    repo.configure()
    with _keys(monkeypatch, "y" + ENTER * 5):
        assert _init(repo, "--no-commands") == 0
    assert doctor.commit_gate(repo.root)["active"]
    assert "首次检查" not in capsys.readouterr().out


@pytest.mark.parametrize("keys", ["n", ENTER])
def test_clone_prompt_declines_without_opening_the_full_wizard(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], keys: str,
) -> None:
    repo.git("init", "-q")
    repo.configure()
    with _keys(monkeypatch, keys):
        assert _init(repo, "--no-commands") == 0
    assert not doctor.commit_gate(repo.root)["active"]
    output = capsys.readouterr().out
    assert "未做任何变更" in output
    assert "首次检查" not in output


def test_init_uses_defaults_without_a_terminal_and_runs_the_full_setup(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.write("sample.py", "breakpoint()\n")
    repo.write("script.sh", '#!/bin/sh\nvalue="a b"\nprintf "%s\\n" $value\n')
    repo.write("sample.js", "debugger\ntry { work() } catch {}\n")
    assert _init(repo, "--yes") == 0
    output = capsys.readouterr().out
    terms = ["接入仓库命令", "基线已写入", "环境诊断", "首次检查"]
    assert [output.index(term) for term in terms] == sorted(output.index(term) for term in terms)
    stored = baseline.load(repo.root)
    assert stored is not None
    assert {key[0] for key in stored} >= {"ruff:T100", "shellcheck:SC2086", "banned:debugger", "banned:empty-catch"}
    config = load_config(repo.root)
    assert config.hook_on_edit == "hard"
    assert rules_verify.verify(config) == []


@pytest.mark.parametrize(
    ("enabled", "files", "install"),
    [
        (False, {"uv.lock": ""}, None),
        (True, {"setup.cfg": "[mypy]\n"}, "python -m pip install mypy"),
        (True, {"setup.py": ""}, "python -m pip install mypy ."),
        (True, {"requirements.txt": "", "requirements-dev.txt": ""}, "python -m pip install mypy -r requirements.txt -r requirements-dev.txt"),
        (True, {"pyproject.toml": '[project]\nname = "sample"\n[project.optional-dependencies]\ndev = ["mypy"]\n'}, "python -m pip install mypy '.[dev]'"),
        (True, {"uv.lock": ""}, "uv sync --locked --all-packages --dev"),
    ],
)
def test_init_generates_dependency_setup_for_enabled_mypy(
    repo: Repo,
    enabled: bool,
    files: dict[str, str],
    install: str | None,
) -> None:
    fake_mypy = "import sys\nif '--version' in sys.argv:\n    print('mypy 2.4.1')\n"
    command = shlex.join([sys.executable, "-c", fake_mypy])
    repo.git("init", "-q")
    repo.configure(f'[mypy]\nenabled = {str(enabled).lower()}\ncommand = {json.dumps(command)}\n')
    for name, content in files.items():
        repo.write(name, content)

    assert _init(repo, "--yes", "--no-commands", "--force") == 0

    workflow = repo.root / ".github/workflows/vibe-engine.yml"
    steps = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["check"]["steps"]
    check = steps.index({"run": "vibe-engine check --gate ci"})
    setup = [index for index, step in enumerate(steps) if step.get("name") == "Install project dependencies and Mypy"]
    if install is None:
        assert not setup
        assert not any("setup-uv" in step.get("uses", "") for step in steps)
        return
    assert setup == [check - 1]
    script = steps[setup[0]]["run"]
    assert script.splitlines()[0] == install
    if "uv.lock" in files:
        assert steps[check - 2] == {"uses": "astral-sh/setup-uv@v7"}
        assert "uv pip install --python .venv/bin/python mypy" in script
        assert '>> "$GITHUB_PATH"' in script


def test_init_previews_mixed_roots_and_wires_ci_without_installing(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure('[git_workflow]\nmode = "local"\n')
    repo.git("init", "-q", "-b", "main")
    repo.write("backend/uv.lock", "")
    repo.write("web/pnpm-lock.yaml", "")
    assert _init(repo, "--advanced", "--yes", "--no-commands") == 0
    output = capsys.readouterr().out
    assert "backend · uv · uv sync --locked" in output
    assert "web · pnpm · pnpm install --frozen-lockfile" in output
    steps = yaml.safe_load((repo.root / ".github/workflows/vibe-engine.yml").read_text())["jobs"]["check"]["steps"]
    assert steps.index({"run": "vibe-engine deps prepare"}) < steps.index({"run": "vibe-engine check --gate ci"})
    assert not (repo.root / "backend/.venv").exists() and not (repo.root / "web/node_modules").exists()


def test_existing_wizard_preserves_unchanged_file_and_only_baselines_new_rules(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.write("sample.py", "value = 1\n")
    repo.write("sample.sh", '#!/bin/sh\nprintf "%s\\n" ready\n')
    repo.write("sample.ts", "const value: number = 1;\n")
    path = repo.configure('[rules]\ncomment_ban = false\n[ruff]\nselect = ["F", "E9", "B", "PLE", "I001"]\n')
    original = path.read_bytes()
    assert main(["baseline", "--root", str(repo.root)]) == 0
    baseline_path = repo.root / ".engine/baseline.json"
    original_baseline = baseline_path.read_bytes()
    assert _init(repo, "--yes", "--no-commands") == 0
    output = capsys.readouterr().out
    assert "首次检查" in output

    with _keys(monkeypatch, ENTER * 8):
        assert _init(repo, "--no-commands") == 0
    assert path.read_bytes() == original
    capsys.readouterr()

    repo.write("sample.py", "import os\nbreakpoint()\n")
    repo.write("sample.ts", "const value = input as any;\n")
    with _keys(monkeypatch, ENTER + DOWN * 2 + " " + ENTER + ESC + ENTER * 2 + UP * 2 + " " + ENTER * 5):
        assert _init(repo, "--no-commands") == 1
    config = load_config(repo.root)
    assert config.ruff_select == (*DEFAULT_RUFF_SELECT, "I001")
    assert config.ruff_extend_select == ("T100",)
    stored = baseline.load(repo.root)
    assert stored is not None
    assert {key[0] for key in stored} == {"ruff:T100", "banned:as-any"}
    output = capsys.readouterr().out
    assert "补记 2 处存量违规" in output
    assert "ruff:F401" in output
    assert rules_verify.verify(config) == []

    with _keys(monkeypatch, ENTER + DOWN * 2 + " " + ENTER * 6 + "仓库已由调试器管理断点" + ENTER):
        assert _init(repo, "--no-commands") == 1
    config = load_config(repo.root)
    assert config.ruff_extend_select == ()
    assert config.loosened[0].what == "ruff.extend_select dropped T100"
    assert config.loosened[0].why == "仓库已由调试器管理断点"

    assert main(["uninstall", "--root", str(repo.root), "--yes", "--purge"]) == 0
    assert path.read_bytes() == original
    assert baseline_path.read_bytes() == original_baseline
    assert not (repo.root / ".github/workflows/vibe-engine.yml").exists()


def test_init_can_skip_baseline_and_commands(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure('[[command]]\nname = "existing"\nrun = "touch executed"\n')
    repo.write("sample.py", "import os\n")
    assert _init(repo, "--yes", "--no-baseline", "--no-commands") == 1
    assert baseline.load(repo.root) is None
    assert not (repo.root / "executed").exists()
    assert "ruff:F401" in capsys.readouterr().out


def test_init_confirms_complete_setup_after_the_first_check(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(agents, "bare_command_findable", lambda: True)
    monkeypatch.setattr(agents, "user_hook_file", lambda agent: repo.root / "global-hooks" / agent)
    repo.git("init", "-q")
    repo.write("sample.js", "const value = 1;\n")
    assert _init(repo, "--yes", "--no-commands") == 0
    output = capsys.readouterr().out
    assert "接入完整。" in output, output
    assert output.index("首次检查") < output.index("接入完整。")
    assert "per-file-ignores" not in output


def test_init_explains_how_to_exempt_tests_from_signature_checks(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure('[ruff]\nextend_select = ["ANN001", "ANN201"]\n')
    repo.write("sample.py", "def identity(value: int) -> int:\n    return value\n")
    assert _init(repo, "--yes", "--no-commands", "--no-baseline") == 0
    output = capsys.readouterr().out
    assert 'per-file-ignores' in output and '"tests/**"' in output
    assert '"ANN001", "ANN201"' in output
    assert "接入完整。" not in output


def test_general_constraints_save_choices_and_toggle_the_commit_hook(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.git("init", "-q")
    with _keys(monkeypatch, " " + DOWN + " " + DOWN + " " + DOWN * 2 + " " + DOWN + " " + ENTER * 4 + " " + ENTER):
        assert _init(repo, "--advanced", "--no-commands") == 0

    config = load_config(repo.root)
    assert config.init_commit_msg is True
    assert config.comment_ban
    assert not config.no_suppression
    assert config.docstrings == "ban"
    hook = repo.root / ".githooks/commit-msg"
    assert hook.is_file()
    assert "通用约束" in capsys.readouterr().out

    assert _init(repo, "--yes", "--no-commands") == 0
    assert hook.is_file()
    with _keys(monkeypatch, " " + DOWN * 4 + " " + ENTER * 4 + "项目允许公开接口文档" + DOWN + " " + ENTER):
        assert _init(repo, "--no-commands") == 0
    config = load_config(repo.root)
    assert config.init_commit_msg is False
    assert config.docstrings == "public"
    assert config.loosened[0].what == "rules.docstrings relaxed to public"
    assert not hook.exists()
    assert (repo.root / ".githooks/pre-commit").is_file()


def test_roundtrip_edits_only_the_selected_key() -> None:
    source = 'paths = ["src"]\n[ruff]\nextend_select = [\n  "T100",\n] # editor note\n[hook]\nautofix = false'
    changed = init_toml.set_key(source, "ruff", "extend_select", ["T100", "S110"])
    assert changed == 'paths = ["src"]\n[ruff]\nextend_select = ["T100", "S110"] # editor note\n[hook]\nautofix = false'
    assert init_toml.set_key(changed, "hook", "autofix", True).endswith("autofix = true")
    inline = 'ruff = { select = "repo", enabled = false }\n'
    assert init_toml.set_key(inline, "ruff", "enabled", True) == 'ruff = { "select" = "repo", "enabled" = true }\n'


def test_eslint_can_be_enrolled_removed_and_reenabled(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.write("sample.js", "const value = 1;\n")
    lint = detect.Candidate("eslint", "printf eslint-ran", detect.JS_FILES, "仓库已有 ESLint")
    monkeypatch.setattr(detect, "candidates", lambda _: [lint])
    assert _init(repo, "--yes") == 0
    assert [item.name for item in load_config(repo.root).commands] == ["eslint"]
    assert "命令 1/1 通过" in capsys.readouterr().out

    with _keys(monkeypatch, ENTER + " " + ENTER * 4 + "项目暂时停用此命令" + ENTER):
        assert _init(repo, "--no-commands") == 0
    config = load_config(repo.root)
    assert not config.commands
    assert config.init_skip_commands == ("eslint",)
    assert _init(repo, "--yes") == 0
    assert not load_config(repo.root).commands

    with _keys(monkeypatch, ENTER + " " + ENTER * 4 + " " + ENTER):
        assert _init(repo) == 0
    config = load_config(repo.root)
    assert [item.name for item in config.commands] == ["eslint"]
    assert config.init_skip_commands == ()


def test_roundtrip_retains_comments_inside_edited_arrays() -> None:
    source = '[ruff]\nextend_select = [\n  "T100", # debug\n  # another note\n] # outer\n'
    changed = init_toml.set_key(source, "ruff", "extend_select", ["T100", "S110"])
    assert all(comment in changed for comment in ("# debug", "# another note", "# outer"))


def test_ctrl_c_cancels_the_whole_wizard_before_writes(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.write("app.py", "value = 1\n")
    repo.write("app.sh", "#!/bin/sh\ntrue\n")
    with _keys(monkeypatch, " " + ENTER + "\x03"):
        assert _init(repo) == 130
    assert not (repo.root / "engine.toml").exists()
    assert not (repo.root / ".claude").exists()
    assert baseline.load(repo.root) is None
    assert "已取消" in capsys.readouterr().err


def test_project_workflow_docs_and_installation_choices_roundtrip(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.git("init", "-q")
    repo.git("remote", "add", "upstream", str(repo.root / "remote"))
    repo.write("docs-site/index.md", "[Missing](missing.md)\n")
    repo.write(".github/workflows/custom.yml", "jobs: {}\n")
    other_workflow = repo.root / ".github/workflows/custom.yml"
    keys = (
        DOWN * 7 + " " + DOWN + " " + ENTER
        + DOWN * 2 + " " + DOWN + " " + DOWN * 2 + " " + DOWN * 2 + " " + ENTER
        + " " + DOWN * 3 + " " + DOWN * 3 + " " + ENTER
        + DOWN + " " + DOWN + " " + ENTER
    )
    keys = (
        DOWN * 7 + " " + DOWN + " " + "\x15" + "docs-site" + ENTER + ENTER
        + DOWN * 2 + " " + DOWN + " " + "\x15" + "upstream" + ENTER + "\x15" + "release/next" + ENTER
        + DOWN * 2 + " " + DOWN * 2 + " " + "\x15" + "notes/plans" + ENTER + ENTER
        + " " + DOWN * 3 + " " + DOWN * 3 + " " + ENTER
        + DOWN + " " + DOWN + " " + ENTER
        + ENTER
    )
    with _keys(monkeypatch, keys):
        assert main(["init", "--root", str(repo.root), "--advanced", "--no-commands"]) == 0
    config = load_config(repo.root)
    assert (config.git_workflow.mode, config.git_workflow.remote, config.git_workflow.base) == ("pr", "upstream", "release/next")
    assert config.development_plans and config.development_plans.directory == "notes/plans"
    assert not config.development_plans.git_tracked
    assert config.docs.enabled and config.docs.paths == ("docs-site",)
    stored = baseline.load(repo.root)
    assert stored is not None and {key[0] for key in stored} == {"docs:link"}
    assert config.hook_on_edit == "off" and config.hook_autofix and config.hook_receipt == "never"
    assert 'on_edit = "off"' in (repo.root / "engine.toml").read_text()
    assert config.init_agents == ("claude",) and not config.init_generate_ci
    assert (repo.root / ".claude/settings.json").is_file()
    assert not (repo.root / ".codex/hooks.json").exists()
    assert not (repo.root / ".github/workflows/vibe-engine.yml").exists()
    assert other_workflow.read_text() == "jobs: {}\n"
    assert doctor.diagnose(config)["gates"]["ci"]["status"] == "skipped"
    push = repo.root / ".githooks/pre-push"
    assert push.is_file()
    ignore = repo.root / ".gitignore"
    assert "/notes/plans/" in ignore.read_text()
    output = capsys.readouterr().out
    assert "upstream/release/next" in output

    assert main(["init", "--root", str(repo.root), "--yes", "--no-commands"]) == 0
    assert load_config(repo.root) == config
    settings = repo.root / ".claude/settings.json"
    data = json.loads(settings.read_text())
    data["env"] = {"EXISTING_SETTING": "preserved"}
    settings.write_text(json.dumps(data))
    keys = ENTER + " " + DOWN * 4 + " " + ENTER * 2 + " " + ENTER + "本仓交由团队流程管理" + DOWN + " " + ENTER
    with _keys(monkeypatch, keys):
        assert main(["init", "--root", str(repo.root), "--no-commands"]) == 0
    config = load_config(repo.root)
    assert config.git_workflow.mode == "off" and config.development_plans is None
    assert {item.what for item in config.loosened} >= {"git_workflow off", "development_plans.enabled off"}
    assert config.init_agents == () and not push.exists()
    assert "/notes/plans/" in ignore.read_text()
    assert json.loads(settings.read_text()) == {"env": {"EXISTING_SETTING": "preserved"}}


def test_wizard_switches_legacy_edit_setting_and_records_a_later_loosening(
    repo: Repo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo.configure("[hook]\non_edit = true\n")
    with _keys(monkeypatch, ENTER * 2 + DOWN * 2 + " " + ENTER * 3):
        assert _init(repo, "--no-commands") == 0
    assert 'on_edit = "all"' in (repo.root / "engine.toml").read_text()
    assert load_config(repo.root).loosened == ()

    reason = "只在编辑时拦截硬规则"
    with _keys(monkeypatch, ENTER * 2 + DOWN + " " + ENTER * 2 + reason + ENTER):
        assert _init(repo, "--no-commands") == 0
    config = load_config(repo.root)
    assert config.hook_on_edit == "hard"
    assert [(item.what, item.why) for item in config.loosened] == [("hook.on_edit relaxed to hard", reason)]


def test_test_command_selection_is_independent_of_integrity_rules(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.write("sample.py", "value = 1\n")
    repo.write("sample.js", "const value = 1;\n")
    python_tests = detect.Candidate("pytest", "touch pytest-ran", detect.PYTHON_FILES, "pytest tests")
    js_tests = detect.Candidate("test", "touch js-tests-ran", detect.JS_FILES, "package test script")
    monkeypatch.setattr(detect, "candidates", lambda _: [python_tests, js_tests])
    with _keys(monkeypatch, ENTER * 2 + UP + " " + ENTER * 4 + " " + ENTER):
        assert _init(repo, "--advanced") == 0
    config = load_config(repo.root)
    assert [item.name for item in config.commands] == ["pytest"]
    assert config.init_skip_commands == ("test",)
    assert {"preset:python-test-integrity", "preset:js-test-integrity"} <= set(config.extends)
    assert (repo.root / "pytest-ran").is_file()
    assert not (repo.root / "js-tests-ran").exists()
    capsys.readouterr()
    assert _init(repo, "--yes") == 0
    assert not (repo.root / "js-tests-ran").exists()
    assert all("检查并接入已有测试" not in task for task in doctor.diagnose(config)["tasks"])
    assert "touch js-tests-ran" not in capsys.readouterr().out

    with _keys(monkeypatch, ENTER + UP + " " + ENTER + UP + " " + ENTER * 4 + "逐项调整测试关卡" + DOWN + " " + ENTER):
        assert _init(repo) == 0
    config = load_config(repo.root)
    assert [item.name for item in config.commands] == ["test"]
    assert config.init_skip_commands == ("pytest",)
    assert (repo.root / "js-tests-ran").is_file()
    assert config.loosened[0].what == "command:pytest removed"


def test_conflicting_plan_tracking_leaves_the_existing_choices_in_place(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.git("init", "-q")
    config = repo.configure("[development_plans]\n")
    assert _init(repo, "--advanced", "--yes", "--no-commands") == 0
    capsys.readouterr()
    ignore = repo.root / ".gitignore"
    ignore.write_text(ignore.read_text() + "/internal/**\n")
    original_config, original_ignore = config.read_bytes(), ignore.read_bytes()

    with _keys(monkeypatch, ENTER + DOWN * 6 + " " + ENTER * 3 + "团队共享计划" + ENTER):
        assert _init(repo, "--no-commands") == 2
    assert "Git 忽略规则与 git_tracked 冲突" in capsys.readouterr().err
    assert config.read_bytes() == original_config and ignore.read_bytes() == original_ignore


def test_init_from_subdirectory_respects_git_boundaries(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.configure()
    repo.commit_all()
    sub = repo.root / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)
    flags = ["init", "--yes", "--no-commands", "--agents", "claude"]
    assert main(flags) == 0
    assert not list(sub.iterdir())
    assert (repo.root / ".git/hooks/pre-commit").exists()
    nested = Repo(sub)
    nested.git("init", "-q")
    inner = sub / "inner"
    inner.mkdir()
    monkeypatch.chdir(inner)
    assert main(flags) == 0
    assert (sub / "engine.toml").is_file()
    assert not list(inner.iterdir())


def test_tui_wizard_handles_inline_edits_blocked_fields_esc_and_review() -> None:
    from vibe_engine.init_tui import Answers, Field, Option, Review, Wizard, option_text

    opts = [
        Option("docs", "Check Markdown links", False, recommended=True),
        Option("edit-docs", "Markdown paths", False, fields=(Field("docs.paths", "Paths"),),
               requires="docs", blocked="turn on docs first"),
    ]
    answers = Answers(set(), {"docs.paths": "README.md"})
    assert option_text(opts[0], answers)[1].endswith("· 推荐")
    assert option_text(opts[1], answers) == (True, "[✎] Markdown paths  README.md · turn on docs first")

    wizard = Wizard([("General", opts)], answers, lambda a: Review([], [], ["rules.docs off"], []))
    wizard.back()
    assert "已在第一页" in wizard.help_text()
    wizard.toggle()
    wizard.move(1)
    assert wizard.toggle() == "README.md"
    assert wizard.save_field("docs, README.md") is None
    assert answers.values["docs.paths"] == "docs, README.md"
    assert not wizard.advance()
    assert wizard.on_review
    assert wizard.editor_visible()
    assert "Space 切换" not in wizard.help_text()
    assert "PgUp/PgDn" in wizard.help_text()
    assert not wizard.advance()
    assert "请填写理由" in wizard.help_text()
    answers.reason = "documented"
    assert wizard.advance()


def test_tui_review_keeps_the_reason_visible_and_uses_row_hints() -> None:
    from vibe_engine.init_tui import Answers, Option, Review, Wizard

    opts = [Option("docs", "Check Markdown links", False)]
    review = Review([], [], ["rules.docs off"], ["python -m pytest"])
    wizard = Wizard([("General", opts)], Answers({"docs"}), lambda a: review)
    assert not wizard.advance()
    assert wizard.rows() == ["reason", "commands"]
    assert wizard.reason_focused() and wizard.editor_visible()
    reason_hint = wizard.help_text()
    assert "Space 切换" not in reason_hint and "PgUp/PgDn" in reason_hint
    wizard.move(1)
    assert wizard.commands_focused() and wizard.editor_visible()
    command_hint = wizard.help_text()
    assert "Space 切换" in command_hint and "PgUp/PgDn" in command_hint
    assert any(style == "reverse" for style, _ in wizard.command_listing())
    wizard.scroll(100)
    assert wizard.review_scroll == max(0, len(wizard.listing()) - 1)
    wizard.scroll_to(end=False)
    assert wizard.review_scroll == 0
    wizard.scroll(-100)
    assert wizard.review_scroll == 0


def test_tui_review_focuses_the_reason_after_a_missing_reason() -> None:
    from vibe_engine.init_tui import Answers, Option, Review, Wizard

    opts = [Option("docs", "Check Markdown links", False)]
    review = Review([], [], ["rules.docs off"], ["python -m pytest"])
    answers = Answers({"docs"}, run_commands=True)
    wizard = Wizard([("General", opts)], answers, lambda a: review)
    assert not wizard.advance()
    wizard.move(1)
    assert wizard.commands_focused()
    assert not wizard.advance()
    assert wizard.reason_focused() and not wizard.commands_focused()
    assert "请填写理由" in wizard.help_text()
    assert answers.run_commands


def test_tui_review_hints_match_the_keys_that_work() -> None:
    from vibe_engine.init_tui import Answers, Option, Review, Wizard

    opts = [Option("docs", "Check Markdown links", False)]
    only_reason = Wizard([("General", opts)], Answers(set()), lambda a: Review([], [], ["rules.docs off"], []))
    assert not only_reason.advance()
    single_hint = only_reason.help_text()
    assert "↑↓" not in single_hint and "PgUp/PgDn 滚动" in single_hint and "Home/End" not in single_hint

    both = Wizard([("General", opts)], Answers(set()), lambda a: Review([], [], ["rules.docs off"], ["python -m pytest"]))
    assert not both.advance()
    reason_hint = both.help_text()
    assert "↑↓ 移动" in reason_hint and "Home/End" not in reason_hint
    both.move(1)
    command_hint = both.help_text()
    assert "↑↓ 移动" in command_hint and "Home/End" in command_hint


def test_tui_blocked_and_locked_fields_do_not_offer_space_edit() -> None:
    from vibe_engine.init_tui import Answers, Field, Option, Review, Wizard

    opts = [
        Option("docs", "Check Markdown links", False),
        Option("edit-docs", "Markdown paths", False, fields=(Field("docs.paths", "Paths"),),
               requires="docs", blocked="turn on docs first"),
        Option("locked", "Managed paths", False, locked=True, fields=(Field("locked.paths", "Paths"),)),
    ]
    def describe(_: Answers) -> Review:
        return Review([], [], [], [])

    wizard = Wizard([("General", opts)], Answers(set()), describe)
    wizard.move(1)
    blocked = wizard.help_text()
    assert "Space 编辑" not in blocked and "Space 切换" not in blocked
    assert blocked.startswith("↑↓ 移动")
    wizard.move(1)
    locked = wizard.help_text()
    assert "Space 编辑" not in locked and "Space 切换" not in locked


def test_tui_escape_walks_back_through_fields_and_keeps_the_draft() -> None:
    from vibe_engine.init_tui import Answers, Field, Option, Review, Wizard

    opts = [Option("remote", "Remote and base branch", False,
                   fields=(Field("remote", "Git remote"), Field("base", "Base branch")))]
    answers = Answers(set(), {"remote": "origin", "base": "main"})
    def describe(_: Answers) -> Review:
        return Review([], [], [], [])

    wizard = Wizard([("Workflow", opts)], answers, describe)
    assert wizard.toggle() == "origin"
    assert wizard.save_field("upstream") == "main"
    assert wizard.editing is not None and wizard.editing[1] == 1
    assert wizard.back("trunk") == "upstream"
    assert wizard.editing is not None and wizard.editing[1] == 0
    assert answers.values["base"] == "main"
    assert wizard.back("upstream") is None
    assert wizard.editing is None
    assert answers.values == {"remote": "origin", "base": "main"}


def test_tui_review_keeps_the_reason_while_moving_to_commands() -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from vibe_engine.init_tui import Answers, Option, Review, choose

    opts = [Option("docs", "Check Markdown links", False)]
    answers = Answers({"docs"})
    review = Review([], [], ["rules.docs off"], ["python -m pytest"])

    def describe(_: Answers) -> Review:
        return review

    with create_pipe_input() as terminal, create_app_session(input=terminal, output=DummyOutput()):
        terminal.send_text(ENTER + "documented" + DOWN + " " + UP + ENTER)
        choose([("General", opts)], answers, describe)
    assert answers.reason == "documented"
    assert answers.run_commands is True
