from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest
from conftest import Repo

from vibe_engine import events, init_wizard, rules_table, stats
from vibe_engine.checks import shellcheck
from vibe_engine.cli import main
from vibe_engine.config import BASELINE_NAME, load_config


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def test_init_dispatches_noninteractive_install(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q")
    assert cli(repo, "init", "--yes", "--no-commands", "--no-baseline", "--agents", "claude") == 0
    assert (repo.root / "engine.toml").is_file()
    assert (repo.root / ".githooks/pre-commit").is_file()
    assert "跳过探测和执行仓库命令" in capsys.readouterr().out


@pytest.mark.parametrize("language", ["en", "zh"])
def test_main_help_groups_all_commands_with_summaries(capsys: pytest.CaptureFixture[str], language: str) -> None:
    from vibe_engine.cli import build_parser

    with pytest.raises(SystemExit) as finished:
        main(["--help", "--ui-lang", language])
    assert finished.value.code == 0
    stdout = capsys.readouterr().out
    heading = {"en": "Daily use\n  init           Set up or update project checks", "zh": "日常使用\n  init           在一个仓里接入配置"}
    assert heading[language] in stdout
    labels = {"en": ("usage: ", "\noptions:\n", "show this help message and exit"),
              "zh": ("用法: ", "\n选项:\n", "显示帮助并退出")}
    assert stdout.startswith(labels[language][0])
    assert labels[language][1] in stdout and labels[language][2] in stdout
    subcommands = next(action for action in build_parser()._actions if action.dest == "command")
    for name in subcommands.choices:
        assert f"\n  {name} " in stdout


def test_zh_help_aligns_wrapped_usage_by_display_width(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--ui-lang", "zh", "check", "--help"])
    lines = capsys.readouterr().out.splitlines()
    usage = []
    for line in lines:
        if not line.strip():
            break
        usage.append(line)
    assert usage[0].startswith("用法: vibe-engine check ")
    from vibe_engine import term

    indent = term.display_width("用法: ") + len("vibe-engine check") + 1
    assert len(usage) > 1
    for line in usage[1:]:
        assert len(line) - len(line.lstrip(" ")) == indent


def test_wizard_empty_selection_survives_check_and_can_be_reenabled(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure('[ruff]\nselect = ["F", "E9", "B", "PLE"]\n')
    repo.write("a.py", "import sys\nbreakpoint()\n")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    def drop_basics(pages: object, answers: init_wizard.Answers, review: object) -> None:
        answers.selected.discard("python-basics")
        answers.reason = "adjust lint policy"

    monkeypatch.setattr(init_wizard, "_choose", drop_basics)
    assert cli(repo, "init", "--no-commands", "--no-baseline") == 0
    assert load_config(repo.root).ruff_select == ()
    assert cli(repo, "check") == 0
    capsys.readouterr()
    monkeypatch.setattr(init_wizard, "_choose", lambda pages, answers, review: answers.selected.add("python-debug"))
    assert cli(repo, "init", "--no-commands", "--no-baseline") == 1
    out = capsys.readouterr().out
    assert "ruff:T100" in out and "ruff:F401" not in out
    monkeypatch.setattr(init_wizard, "_choose", lambda pages, answers, review: answers.selected.add("python-basics"))
    assert cli(repo, "init", "--no-commands", "--no-baseline") == 1
    out = capsys.readouterr().out
    assert "ruff:T100" in out and "ruff:F401" in out


@pytest.mark.parametrize("args", [(), ("--dry-run",)])
@pytest.mark.parametrize("python_text", ["import sys\n", "value = 1\n"])
def test_fix_aborts_before_writing_when_a_checker_fails(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: tuple[str, ...],
    python_text: str,
) -> None:
    repo.configure('languages = ["shell", "python"]\n')
    path = repo.write("a.py", python_text)
    repo.write("test.sh", "printf testing\n")
    monkeypatch.setattr(shellcheck, "check", lambda *args: ([], ["shellcheck unavailable"]))
    assert cli(repo, "fix", *args) == 1
    assert "shellcheck unavailable" in capsys.readouterr().err
    assert path.read_text() == python_text


def test_fix_reports_checker_errors_during_recheck(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure('languages = ["python", "shell"]\n')
    repo.write("a.py", "import sys\n")
    repo.write("test.sh", "printf testing\n")
    results = iter([([], []), ([], ["recheck unavailable"])])
    monkeypatch.setattr(shellcheck, "check", lambda *args: next(results))
    assert cli(repo, "fix") == 1
    assert "recheck unavailable" in capsys.readouterr().err


def test_named_import_feedback_and_quiet_rules_use_the_declared_members(repo: Repo) -> None:
    repo.configure('languages = ["js"]\n[[banned]]\nlang="js"\nimport="react"\nnames=["useEffect", "useState"]\nwhy="test"\ninstead="custom hook"\n')
    config = load_config(repo.root)
    for name in ("react", "react.useEffect", "react.useState"):
        assert cli(repo, "feedback", f"banned:{name}") == 0
        assert events.load(repo.root)[-1]["rule"] == f"banned:{name}"
    assert cli(repo, "feedback", "banned:react.useRef") == 2
    first = {"outcome": "pass", "at": "2026-01-01"}
    last = {"outcome": "block-1", "at": "2026-04-01", "rules": {"banned:react.useState": 1}}
    assert stats.attention(config, [first, last])["quiet"] == []
    last["rules"] = {}
    assert stats.attention(config, [first, last])["quiet"] == ["banned:react"]
    repo.write("a.ts", 'import {useEffect} from "react";\n')
    assert cli(repo, "baseline") == 0
    assert stats.attention(config, [first, last])["quiet"] == []


def test_examples_are_scoped_to_individual_rule_declarations(repo: Repo) -> None:
    ban = '[[banned]]\napi="print"\nwhy="stdout"\ninstead="log"\n'
    bound = '[[boundary]]\nsource="app"\nwhy="layer"\ninstead="service"\n'
    repo.configure(ban + 'paths=["a"]\nbad="print(1)"\n' + ban + 'paths=["b"]\n' + bound + 'forbidden=["db"]\nbad="import db"\n' + bound + 'forbidden=["ui"]\n')
    rows = rules_table.build(load_config(repo.root))
    for name in ("banned:print", "boundary:app"):
        assert sorted(row.example for row in rows if row.rule == name) == ["有", "没有"]


def test_reset_and_rule_options_are_mutually_exclusive(repo: Repo) -> None:
    repo.configure()
    assert cli(repo, "baseline") == 0
    stored = repo.root / BASELINE_NAME
    before = stored.read_bytes()
    with pytest.raises(SystemExit) as error:
        cli(repo, "baseline", "--reset", "--rule", "banned:")
    assert error.value.code == 2
    assert stored.read_bytes() == before


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "需要命令名，或使用 --needed"),
        (("--add",), "需要命令名"),
        (("export", "--needed"), "--needed 不能与命令名"),
        (("--needed", "--add"), "--needed 不能与命令名或 --add"),
        (("--needed", "--files", "export.py"), "仅用于 --add"),
        (("export", "--path", "export.py"), "--path 只能与 --needed"),
        (("--needed", "--path", "../outside.py"), "--path 必须指向仓库内的文件"),
    ],
)
def test_verify_needed_rejects_invalid_arguments(
    repo: Repo, capsys: pytest.CaptureFixture[str], args: tuple[str, ...], message: str
) -> None:
    repo.configure()
    assert cli(repo, "verify", *args) == 2
    result = capsys.readouterr()
    assert message in result.err
    assert not result.out


def test_prepare_reads_a_pipe_but_not_an_interactive_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    class Terminal(io.StringIO):
        def isatty(self):
            return True

        def read(self):
            pytest.fail("unexpected terminal read")

    received = []
    monkeypatch.setattr("vibe_engine.cli.hook.prepare", lambda raw: received.append(raw) or 0)
    payload = json.dumps({"hook_event_name": "PreToolUse"})
    for stream in (Terminal(), io.StringIO(payload)):
        monkeypatch.setattr(sys, "stdin", stream)
        assert main(["hook", "prepare"]) == 0
    assert received == ["", payload]



@pytest.mark.parametrize("option", ["--run", "--files", "--feature"])
def test_verify_rejects_registration_options_without_add(
    repo: Repo, capsys: pytest.CaptureFixture[str], option: str,
) -> None:
    repo.configure('[[command]]\nname = "export"\nrun = "touch ran"\nfiles = ["engine.toml"]\nverify = true\n')
    assert cli(repo, "verify", "export", option, "ignored") == 2
    assert "--run、--files、--feature 仅用于 --add" in capsys.readouterr().err
    assert not (repo.root / "ran").exists()


def test_verify_rejects_an_empty_feature_option_without_add(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure()
    for args in [("export",), ("--needed",)]:
        assert cli(repo, "verify", *args, "--feature", "") == 2
        assert "--run、--files、--feature 仅用于 --add" in capsys.readouterr().err


def test_rules_cli_omits_ruff_without_python(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure('languages = ["js"]\n[ruff]\nenabled = true\n')
    assert cli(repo, "rules", "--format", "json") == 0
    assert all(row["rule"] != "ruff:*" for row in json.loads(capsys.readouterr().out))


def test_rules_cli_attributes_diagnostics_to_the_most_specific_declaration(
    repo: Repo, capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure('''[[banned]]
api = "os"
why = "test"
instead = "pathlib"

[[banned]]
api = "os.system"
why = "test"
instead = "subprocess"
''')
    broad = "banned:os"
    specific = "banned:os.system"
    descendant = "banned:os.system.extra"
    repo.write(BASELINE_NAME, json.dumps({"version": 1, "entries": {
        broad: {"a.py": {"a": 2}}, specific: {"a.py": {"b": 3}}, descendant: {"a.py": {"c": 5}},
    }}))
    for rule, at in [(broad, "2026-01-01"), (specific, "2026-02-01"), (descendant, "2026-03-01")]:
        events.record(repo.root, {"gate": "hook", "outcome": "block-1", "rules": {rule: 1}, "at": at})

    assert cli(repo, "rules", "--format", "json") == 0
    rows = {row["rule"]: row for row in json.loads(capsys.readouterr().out)}
    assert (rows[broad]["baselined"], rows[broad]["blocked"], rows[broad]["last_blocked"]) == (2, 1, "2026-01-01")
    assert (rows[specific]["baselined"], rows[specific]["blocked"], rows[specific]["last_blocked"]) == (8, 2, "2026-03-01")


def test_preview_is_read_only_in_all_modes(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q")
    repo.write("tests/test_probe.py", "open('executed', 'w').close()\n")
    args = ["init", "--dry-run", "--ui-lang", "en"]
    assert cli(repo, *args) == 0
    out = capsys.readouterr().out
    assert "First setup" in out and "pytest" in out and ".gitignore" in out and "Preview only" in out
    assert not (repo.root / "engine.toml").exists()
    repo.configure('[[command]]\nname="probe"\nrun="touch executed"\n')
    repo.commit_all()
    before = repo.git("status", "--porcelain")
    index = repo.git("write-tree")
    config = (repo.root / ".git/config").read_bytes()
    assert cli(repo, *args) == 0
    out = capsys.readouterr().out
    assert "Activate local hooks" in out and "touch executed" not in out
    assert cli(repo, *args, "--advanced") == 0
    out = capsys.readouterr().out
    assert "Reconfigure project" in out and "touch executed" in out
    assert not (repo.root / "executed").exists()
    assert not (repo.root / ".engine").exists()
    assert repo.git("status", "--porcelain") == before
    assert repo.git("write-tree") == index
    assert (repo.root / ".git/config").read_bytes() == config


def test_ui_preference_and_overrides(repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("VIBE_ENGINE_UI_LANG", raising=False)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    repo.git("init", "-q")
    repo.write("a.py", "x = 1\n")
    assert cli(repo, "init", "--yes", "--no-commands") == 0
    out = capsys.readouterr().out
    assert "First setup" in out and not any("\u4e00" <= c <= "\u9fff" for c in out)
    repo.git("config", "--local", "vibe-engine.language", "zh")
    assert cli(repo, "fix") == 0
    assert "没有可以安全自动修复" in capsys.readouterr().out
    assert cli(repo, "fix", "--ui-lang", "en") == 0
    assert "No safe fixes available." in capsys.readouterr().out
    assert cli(repo, "init", "--dry-run") == 0
    assert "仅预览" in capsys.readouterr().out
    assert cli(repo, "fix", "--ui-lang", "en", "--rule", " ") == 2
    assert "--rule cannot be blank" in capsys.readouterr().err
    with pytest.raises(SystemExit) as help_exit:
        main(["--ui-lang", "en", "rule", "ban", "--help"])
    assert help_exit.value.code == 0
    help_text = capsys.readouterr().out
    assert "--lang" in help_text and "language" in help_text


def test_baseline_notice_only_on_local_fallback(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure()
    repo.commit_all()
    repo.write("local.txt", "local")
    for mode in ("missing", "local", "staged"):
        if mode == "local":
            assert cli(repo, "baseline") == 0
        if mode == "staged":
            repo.git("add", ".engine/baseline.json")
        capsys.readouterr()
        for fmt in ("text", "json"):
            assert cli(repo, "check", "--gate", "commit", "--format", fmt, "--ui-lang", "en") == 0
            output = capsys.readouterr().out
            assert ("Using local .engine/baseline.json" in output) == (mode == "local")


def test_translation_keys_and_placeholders() -> None:
    import ast
    from pathlib import Path
    from string import Formatter

    from vibe_engine import messages

    keys = set()
    strings = set()
    for path in Path(messages.__file__).parent.rglob("*.py"):
        if path.name == "messages.py":
            continue
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                strings.add(node.value)
            if not isinstance(node, ast.Call) or not node.args or not isinstance(node.args[0], ast.Constant):
                continue
            if isinstance(node.func, ast.Name) and node.func.id == "tr":
                keys.add(node.args[0].value)
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("gettext", "ngettext"):
                keys.add(node.args[0].value)
    assert keys <= messages.CHINESE.keys() <= strings
    for english, chinese in messages.CHINESE.items():
        assert chinese.strip()
        assert sorted(part[1:] for part in Formatter().parse(english) if part[1] is not None) == sorted(
            part[1:] for part in Formatter().parse(chinese) if part[1] is not None
        )


def test_localize_help_translates_the_python_39_options_heading() -> None:
    from vibe_engine import cli as cli_module

    text = cli_module._localize_help("usage: vibe-engine [-h]\n\noptional arguments:\n  -h, --help  show this help message and exit\n")
    assert "optional arguments" not in text and "选项:" in text


def test_ui_language_preserves_findings(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure()
    repo.write("example.py", "# TODO: finish\n")
    for language, expected in (("en", "unfinished"), ("zh", "未完成")):
        assert cli(repo, "check", "--ui-lang", language) == 1
        out = capsys.readouterr().out
        assert "example.py:1 [engine:comment-ban]" in out and expected in out


def test_invalid_probe_timeout_hides_internal_names(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as finished:
        main(["init", "--probe-timeout", "abc"])
    assert finished.value.code == 2
    err = capsys.readouterr().err
    assert "_positive_seconds" not in err and "时限必须是正整数（秒）" in err


@pytest.mark.parametrize(
    ("error", "code", "expected"),
    [
        (KeyboardInterrupt(), 130, "已取消。"),
        (PermissionError(13, "Permission denied", ".engine/baseline.json"), 1, "vibe-engine：.engine/baseline.json：Permission denied"),
    ],
)
def test_main_reports_interrupts_and_io_errors_without_traceback(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    error: BaseException, code: int, expected: str,
) -> None:
    from vibe_engine import doctor

    repo.configure()

    def fail(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(doctor, "report", fail)
    assert cli(repo, "doctor") == code
    err = capsys.readouterr().err
    assert expected in err and "Traceback" not in err


def test_hook_io_errors_keep_their_original_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    from vibe_engine import hook

    def fail(*args: object) -> int:
        raise PermissionError(13, "Permission denied", "state.json")

    monkeypatch.setattr(hook, "stop", fail)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    with pytest.raises(PermissionError):
        main(["hook", "stop"])


def test_no_hardcoded_cjk_outside_messages_and_matchers() -> None:
    import ast
    import re
    from pathlib import Path
    from vibe_engine import messages

    cjk = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")
    allowed = {
        ("checks/shared.py", 23),
        ("doctor.py", 346),
        ("doctor.py", 347),
        ("doctor.py", 356),
        ("doctor.py", 436),
    }
    root = Path(messages.__file__).parent
    found = []
    for path in sorted(root.rglob("*.py")):
        if path.name in ("messages.py", "report_messages.py"):
            continue
        rel = path.relative_to(root).as_posix()
        for node in ast.walk(ast.parse(path.read_bytes())):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str) and cjk.search(node.value)
                    and (rel, node.lineno) not in allowed):
                found.append((rel, node.lineno, node.value))
    assert found == []


def test_language_resolution_priority(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from vibe_engine.cli import _language

    repo.git("init", "-q")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(repo.root / ".missing-global"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("LANG", "zh_CN.UTF-8")
    monkeypatch.setenv("LC_MESSAGES", "zh_CN.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("VIBE_ENGINE_UI_LANG", raising=False)
    assert _language(["--root", str(repo.root)]) == "zh"
    monkeypatch.setenv("LC_MESSAGES", "en_US.UTF-8")
    assert _language(["--root", str(repo.root)]) == "en"
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.setenv("LC_MESSAGES", "zh_CN.UTF-8")
    assert _language(["--root", str(repo.root)]) == "en"
    monkeypatch.delenv("LC_ALL")
    monkeypatch.delenv("LC_MESSAGES")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    assert _language(["--root", str(repo.root)]) == "en"
    repo.git("config", "--local", "vibe-engine.language", "zh")
    assert _language(["--root", str(repo.root)]) == "zh"
    monkeypatch.setenv("VIBE_ENGINE_UI_LANG", "en")
    assert _language(["--root", str(repo.root)]) == "en"
    assert _language(["--root", str(repo.root), "--ui-lang", "zh"]) == "zh"


def test_language_lookup_skips_git_without_a_repository_or_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe_engine import cli

    calls: list[tuple[str, ...]] = []

    def counted(*args: str, **kwargs: object) -> object:
        calls.append(args)
        return original(*args, **kwargs)

    original = cli.git
    monkeypatch.setattr(cli, "git", counted)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "missing-gitconfig"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("VIBE_ENGINE_UI_LANG", raising=False)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    assert cli._language(["--version"]) == "en"
    assert cli._language(["--root", str(tmp_path)]) == "en"
    assert calls == []


def test_language_lookup_uses_a_single_git_call(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from vibe_engine import cli

    repo.git("init", "-q")
    calls: list[tuple[str, ...]] = []

    def counted(*args: str, **kwargs: object) -> object:
        calls.append(args)
        return original(*args, **kwargs)

    original = cli.git
    monkeypatch.setattr(cli, "git", counted)
    monkeypatch.delenv("VIBE_ENGINE_UI_LANG", raising=False)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    assert cli._language(["--root", str(repo.root)]) == "en"
    assert len(calls) == 1
    assert calls[0][-2:] == ("--get", "vibe-engine.language")


@pytest.mark.parametrize(("keys", "default", "expected"), [
    ("y", False, True),
    ("Y", False, True),
    ("n", False, False),
    ("N", False, False),
    ("\r", False, False),
    ("\r", True, True),
    ("q\r", False, False),
    ("\x1b", False, False),
    ("\x1b", True, False),
])
def test_confirm_accepts_only_expected_keys(keys: str, default: bool, expected: bool) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from vibe_engine.ui import confirm

    with create_pipe_input() as terminal, create_app_session(input=terminal, output=DummyOutput()):
        terminal.send_text(keys)
        assert confirm("Continue?", default=default) is expected


def test_confirm_ctrl_c_raises_keyboard_interrupt() -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from vibe_engine.ui import confirm

    with create_pipe_input() as terminal, create_app_session(input=terminal, output=DummyOutput()):
        terminal.send_text("\x03")
        with pytest.raises(KeyboardInterrupt):
            confirm("Continue?")


@pytest.mark.parametrize(("source", "expected"), [
    ("import time\ntime.sleep(1)\n", "这条规则现在命中 1 处："),
    ("value = 1\n", "这条规则目前没有命中。"),
])
def test_rule_ban_note_has_no_trailing_punctuation_space(
    repo: Repo, capsys: pytest.CaptureFixture[str], source: str, expected: str,
) -> None:
    from conftest import NO_RUFF

    repo.configure(NO_RUFF)
    repo.write("app.py", source)
    assert main(["rule", "ban", "time.sleep", "--why", "slows tests", "--instead", "a fake clock",
                 "--root", str(repo.root)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert expected in lines
    assert f"{expected} " not in lines


def test_closed_stdout_pipe_exits_quietly(repo: Repo) -> None:
    import os
    import subprocess

    repo.configure()
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        finished = subprocess.run(
            [sys.executable, "-m", "vibe_engine.cli", "rules", "--root", str(repo.root)],
            stdout=write_end, stderr=subprocess.PIPE, text=True, check=False,
        )
    finally:
        os.close(write_end)
    assert finished.stderr == ""
    assert finished.returncode == 141


def test_init_outside_git_skips_git_parts_and_explains_how_to_finish(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    from vibe_engine import doctor

    repo.write("src/app.py", "x = 1\n")
    cli(repo, "init", "--yes", "--no-commands", "--no-baseline", "--agents", "claude", "--ui-lang", "en")
    out = capsys.readouterr().out
    for name in (".githooks", ".gitignore", ".github"):
        assert not (repo.root / name).exists(), name
    assert (repo.root / "engine.toml").is_file() and (repo.root / ".claude/settings.json").is_file()
    head = out.split("Files", 1)[0]
    assert "Not a Git repository" in head and "git init" in head
    assert "Cannot locate the Git worktree" not in out
    gates = doctor.diagnose(load_config(repo.root))["gates"]
    assert gates["commit"]["status"] == "skipped" and gates["ci"]["status"] == "skipped"

    repo.git("init", "-q")
    config = (repo.root / "engine.toml").read_text(encoding="utf-8")
    capsys.readouterr()
    cli(repo, "init", "--yes", "--no-commands", "--no-baseline", "--agents", "claude", "--ui-lang", "en")
    assert (repo.root / ".githooks/pre-commit").is_file() and (repo.root / ".github/workflows/vibe-engine.yml").is_file()
    assert (repo.root / ".gitignore").is_file()
    assert (repo.root / "engine.toml").read_text(encoding="utf-8") == config
