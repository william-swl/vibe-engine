from __future__ import annotations

import json
import shlex
import sys
from contextlib import contextmanager

import pytest
import yaml
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from vibe_engine import agents, baseline, detect, init_toml, rules_verify
from vibe_engine.cli import main
from vibe_engine.config import DEFAULT_RUFF_SELECT, load_config

UP = "\x1b[A"
DOWN = "\x1b[B"
ENTER = "\r"
ESC = "\x1b"


@contextmanager
def _keys(monkeypatch, keys, *answers):
    values = iter(answers)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: next(values))
    with create_pipe_input() as terminal, create_app_session(input=terminal, output=DummyOutput()):
        terminal.send_text(keys)
        yield


def _init(repo, *args):
    return main(["init", "--root", str(repo.root), "--agents", "claude", *args])


def test_init_uses_defaults_without_a_terminal_and_runs_the_full_setup(repo, capsys):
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
    assert rules_verify.verify(load_config(repo.root)) == []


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
def test_init_generates_dependency_setup_for_enabled_mypy(repo, enabled, files, install):
    fake_mypy = "import sys\nif '--version' in sys.argv:\n    print('mypy 2.4.1')\n"
    command = shlex.join([sys.executable, "-c", fake_mypy])
    repo.configure(f'[mypy]\nenabled = {str(enabled).lower()}\ncommand = {json.dumps(command)}\n')
    for name, content in files.items():
        repo.write(name, content)

    assert _init(repo, "--yes", "--no-commands") == 0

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


def test_existing_wizard_preserves_unchanged_file_and_only_baselines_new_rules(repo, monkeypatch, capsys):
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

    with _keys(monkeypatch, ENTER * 4):
        assert _init(repo, "--no-commands") == 0
    assert path.read_bytes() == original
    capsys.readouterr()

    repo.write("sample.py", "import os\nbreakpoint()\n")
    repo.write("sample.ts", "const value = input as any;\n")
    with _keys(monkeypatch, ENTER + DOWN * 2 + " " + ENTER + ESC + ENTER * 2 + UP + " " + ENTER):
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

    with _keys(monkeypatch, ENTER + DOWN * 2 + " " + ENTER * 3, "仓库已由调试器管理断点"):
        assert _init(repo, "--no-commands") == 1
    config = load_config(repo.root)
    assert config.ruff_extend_select == ()
    assert config.loosened[0].what == "ruff.extend_select 去掉 T100"
    assert config.loosened[0].why == "仓库已由调试器管理断点"

    assert main(["uninstall", "--root", str(repo.root), "--yes", "--purge"]) == 0
    assert path.read_bytes() == original
    assert baseline_path.read_bytes() == original_baseline
    assert not (repo.root / ".github/workflows/vibe-engine.yml").exists()


def test_init_can_skip_baseline_and_commands(repo, capsys):
    repo.configure('[[command]]\nname = "existing"\nrun = "touch executed"\n')
    repo.write("sample.py", "import os\n")
    assert _init(repo, "--yes", "--no-baseline", "--no-commands") == 1
    assert baseline.load(repo.root) is None
    assert not (repo.root / "executed").exists()
    assert "ruff:F401" in capsys.readouterr().out


def test_init_confirms_complete_setup_after_the_first_check(repo, monkeypatch, capsys):
    monkeypatch.setattr(agents, "bare_command_findable", lambda: True)
    monkeypatch.setattr(agents, "user_hook_file", lambda agent: repo.root / "global-hooks" / agent)
    repo.git("init", "-q")
    repo.write("sample.js", "const value = 1;\n")
    assert _init(repo, "--yes", "--no-commands") == 0
    output = capsys.readouterr().out
    assert "接入完整。" in output, output
    assert output.index("首次检查") < output.index("接入完整。")
    assert "per-file-ignores" not in output


def test_init_explains_how_to_exempt_tests_from_signature_checks(repo, capsys):
    repo.configure('[ruff]\nextend_select = ["ANN001", "ANN201"]\n')
    repo.write("sample.py", "def identity(value: int) -> int:\n    return value\n")
    assert _init(repo, "--yes", "--no-commands", "--no-baseline") == 0
    output = capsys.readouterr().out
    assert 'per-file-ignores' in output and '"tests/**"' in output
    assert '"ANN001", "ANN201"' in output
    assert "接入完整。" not in output


def test_general_constraints_save_choices_and_toggle_the_commit_hook(repo, monkeypatch, capsys):
    repo.git("init", "-q")
    with _keys(monkeypatch, " " + DOWN + " " + DOWN + " " + DOWN * 2 + " " + DOWN + " " + ENTER):
        assert _init(repo, "--no-commands") == 0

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
    with _keys(monkeypatch, " " + DOWN * 4 + " " + ENTER, "项目允许公开接口文档"):
        assert _init(repo, "--no-commands") == 0
    config = load_config(repo.root)
    assert config.init_commit_msg is False
    assert config.docstrings == "public"
    assert config.loosened[0].what == "rules.docstrings 放宽为 public"
    assert not hook.exists()
    assert (repo.root / ".githooks/pre-commit").is_file()


def test_roundtrip_edits_only_the_selected_key():
    source = 'paths = ["src"]\n[ruff]\nextend_select = [\n  "T100",\n] # editor note\n[hook]\nautofix = false'
    changed = init_toml.set_key(source, "ruff", "extend_select", ["T100", "S110"])
    assert changed == 'paths = ["src"]\n[ruff]\nextend_select = ["T100", "S110"] # editor note\n[hook]\nautofix = false'
    assert init_toml.set_key(changed, "hook", "autofix", True).endswith("autofix = true")
    inline = 'ruff = { select = "repo", enabled = false }\n'
    assert init_toml.set_key(inline, "ruff", "enabled", True) == 'ruff = { "select" = "repo", "enabled" = true }\n'


def test_eslint_can_be_enrolled_removed_and_reenabled(repo, monkeypatch, capsys):
    repo.write("sample.js", "const value = 1;\n")
    lint = detect.Candidate("eslint", "printf eslint-ran", detect.JS_FILES, "仓库已有 ESLint")
    monkeypatch.setattr(detect, "candidates", lambda _: [lint])
    assert _init(repo, "--yes") == 0
    assert [item.name for item in load_config(repo.root).commands] == ["eslint"]
    assert "命令 1/1 通过" in capsys.readouterr().out

    with _keys(monkeypatch, ENTER + " " + ENTER, "项目暂时停用此命令"):
        assert _init(repo, "--no-commands") == 0
    config = load_config(repo.root)
    assert not config.commands
    assert config.init_skip_commands == ("eslint",)
    assert _init(repo, "--yes") == 0
    assert not load_config(repo.root).commands

    with _keys(monkeypatch, ENTER + " " + ENTER, "y"):
        assert _init(repo) == 0
    config = load_config(repo.root)
    assert [item.name for item in config.commands] == ["eslint"]
    assert config.init_skip_commands == ()


def test_roundtrip_retains_comments_inside_edited_arrays():
    source = '[ruff]\nextend_select = [\n  "T100", # debug\n  # another note\n] # outer\n'
    changed = init_toml.set_key(source, "ruff", "extend_select", ["T100", "S110"])
    assert all(comment in changed for comment in ("# debug", "# another note", "# outer"))


def test_ctrl_c_cancels_the_whole_wizard_before_writes(repo, monkeypatch, capsys):
    repo.write("app.py", "value = 1\n")
    repo.write("app.sh", "#!/bin/sh\ntrue\n")
    with _keys(monkeypatch, " " + ENTER + "\x03"):
        assert _init(repo) == 130
    assert not (repo.root / "engine.toml").exists()
    assert not (repo.root / ".claude").exists()
    assert baseline.load(repo.root) is None
    assert "已取消接入" in capsys.readouterr().err
