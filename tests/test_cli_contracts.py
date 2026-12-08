from __future__ import annotations

import io
import json
import sys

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


def test_main_help_groups_all_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as finished:
        main(["--help"])
    assert finished.value.code == 0
    stdout = capsys.readouterr().out
    assert "日常使用\n  init, check, fix, verify, doctor" in stdout
    assert "规则与基线\n  rule, rules, baseline, guard, feedback" in stdout
    assert "报告与洞察\n  report, stats, graph, commands" in stdout
    assert "工作流与维护\n  git, deps, install-hooks, uninstall" in stdout
    assert "内部调用\n  hook" in stdout


def test_wizard_empty_selection_survives_check_and_can_be_reenabled(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure('[ruff]\nselect = ["F", "E9", "B", "PLE"]\n')
    repo.write("a.py", "import sys\nbreakpoint()\n")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "adjust lint policy")
    monkeypatch.setattr(init_wizard, "_choose", lambda pages, selected: selected.discard("python-basics"))
    assert cli(repo, "init", "--no-commands", "--no-baseline") == 0
    assert load_config(repo.root).ruff_select == ()
    assert cli(repo, "check") == 0
    capsys.readouterr()
    monkeypatch.setattr(init_wizard, "_choose", lambda pages, selected: selected.add("python-debug"))
    assert cli(repo, "init", "--no-commands", "--no-baseline") == 1
    out = capsys.readouterr().out
    assert "ruff:T100" in out and "ruff:F401" not in out
    monkeypatch.setattr(init_wizard, "_choose", lambda pages, selected: selected.add("python-basics"))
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
