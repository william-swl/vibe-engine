from __future__ import annotations

import json

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine.messages import tr
from vibe_engine import astgrep, rules_edit
from vibe_engine.checks import shellcomments
from vibe_engine.checks.shared import DEAD_CODE_MESSAGE, EXPLANATION_MESSAGE, MARKER_MESSAGE
from vibe_engine.cli import main
from vibe_engine.config import BASELINE_NAME, ConfigError, load_config
from vibe_engine.guard import run_guard
from vibe_engine.model import Violation
from vibe_engine.runner import collect, run_check

SHELL = 'languages = ["shell"]\n'
NO_CHECKER = SHELL + "[shellcheck]\nenabled = false\n"
SCRIPT = """\
    #!/usr/bin/env bash
    # Header line one
    # header line two
    set -e
    echo hi  # trailing
    # body comment
    """


def violations_in(repo: Repo) -> list[Violation]:
    violations, errors, _ = collect(load_config(repo.root))
    assert errors == []
    return violations


def found(repo: Repo) -> list[tuple[str, str, int]]:
    return [(violation.rule, violation.path, violation.line) for violation in violations_in(repo)]


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def test_shebang_and_the_header_after_it_are_allowed_but_other_comments_are_not(repo: Repo) -> None:
    repo.configure(NO_CHECKER)
    repo.write("run.sh", SCRIPT)
    assert found(repo) == [("engine:comment-ban", "run.sh", 5), ("engine:comment-ban", "run.sh", 6)]


def test_only_a_comment_run_directly_after_the_shebang_is_a_header(repo: Repo) -> None:
    repo.configure(NO_CHECKER)
    repo.write("run.sh", "#!/bin/sh\n\n# separated by a blank line\n# second\necho hi\n")
    assert found(repo) == [("engine:comment-ban", "run.sh", 3), ("engine:comment-ban", "run.sh", 4)]


def test_without_a_shebang_the_header_starts_on_line_one(repo: Repo) -> None:
    repo.configure(NO_CHECKER)
    repo.write("lib.sh", "# library header\n# more header\nfoo() { :; }\n# stray\n")
    assert found(repo) == [("engine:comment-ban", "lib.sh", 4)]


@pytest.mark.parametrize(("mode", "rows"), [("allow", []), ("public", []), ("ban", [2, 3])])
def test_docstring_modes_decide_about_the_header(repo: Repo, mode: str, rows: list[int]) -> None:
    repo.configure(NO_CHECKER + f'[rules]\ndocstrings = "{mode}"\n')
    repo.write("run.sh", "#!/bin/sh\n# Header line one\n# header line two\nset -e\n")
    assert found(repo) == [("engine:docstring-ban", "run.sh", row) for row in rows]


def test_shellcheck_directives_split_into_suppressions_directives_and_comments(repo: Repo) -> None:
    repo.configure(NO_CHECKER)
    repo.write(
        "run.sh",
        """\
        echo a
        # shellcheck disable=SC2086
        # shellcheck source=/dev/null disable=SC1090
        # shellcheck source=/dev/null
        # shellcheck shell=bash
        # shellcheck enable=require-variable-braces
        # shellcheck source=x because reasons
        """,
    )
    assert found(repo) == [
        ("engine:no-suppression", "run.sh", 2),
        ("engine:no-suppression", "run.sh", 3),
        ("engine:comment-ban", "run.sh", 7),
    ]


def test_toggles_and_allowed_patterns(repo: Repo) -> None:
    repo.write("run.sh", "echo a\n# Copyright Example\necho b  # stray\n# shellcheck disable=SC2086\n")
    repo.configure(NO_CHECKER + '[rules]\nallow_comment_patterns = ["Copyright"]\n')
    assert found(repo) == [("engine:comment-ban", "run.sh", 3), ("engine:no-suppression", "run.sh", 4)]
    repo.configure(NO_CHECKER + "[rules]\ncomment_ban = false\nno_suppression = false\n")
    assert found(repo) == []


def test_comment_messages_say_what_to_do(repo: Repo) -> None:
    repo.configure(NO_CHECKER)
    repo.write("run.sh", 'echo a\n# TODO: handle retries\n# rm -rf "$build"\n# it explains the obvious\n')
    messages = [violation.message for violation in violations_in(repo)]
    assert messages == [tr(MARKER_MESSAGE), tr(DEAD_CODE_MESSAGE), tr(EXPLANATION_MESSAGE)]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('rm -rf "$build"', True),
        ("FOO=bar", True),
        ("export FOO=bar", True),
        ("fi", True),
        ("if [ -f x ]; then", True),
        ("cd into the build directory", False),
        ("echo is slow", False),
        ("explains the obvious", False),
    ],
)
def test_dead_code_heuristic_needs_code_like_syntax(body: str, expected: bool) -> None:
    assert shellcomments.is_dead_code(body) is expected


def test_banned_command_is_found_in_pipelines_and_subshells_but_not_in_strings(repo: Repo) -> None:
    repo.configure(
        NO_CHECKER + '[[banned]]\ncommand = "eval"\nlang = "shell"\nwhy = "runs arbitrary strings"\ninstead = "use arrays"\n'
    )
    repo.write(
        "run.sh",
        """\
        eval "$a"
        foo | eval "$b"
        ( eval "$c" )
        echo "eval is just text"
        evaluate "$d"
        """,
    )
    assert found(repo) == [("banned:eval", "run.sh", row) for row in (1, 2, 3)]


def test_banned_command_can_be_a_path_and_is_scoped_by_path(repo: Repo) -> None:
    repo.configure(
        NO_CHECKER
        + '[[banned]]\ncommand = "./deploy.sh"\nlang = "shell"\nwhy = "bypasses the pipeline"\ninstead = "use make deploy"\n'
        + 'paths = ["ci"]\nexcept_paths = ["ci/release"]\n'
    )
    repo.write("ci/a.sh", "./deploy.sh prod\n")
    repo.write("ci/release/b.sh", "./deploy.sh prod\n")
    repo.write("tools/c.sh", "./deploy.sh prod\n")
    assert found(repo) == [("banned:./deploy.sh", "ci/a.sh", 1)]


def test_banned_pattern_works_for_shell_and_python(repo: Repo) -> None:
    repo.configure(
        NO_RUFF
        + "[shellcheck]\nenabled = false\n"
        + '[[banned]]\npattern = "curl $$$A | sh"\nname = "curl-pipe-sh"\nlang = "shell"\n'
        + 'why = "runs unreviewed code"\ninstead = "download, verify, then run"\n'
        + '[[banned]]\npattern = "eval($A)"\nname = "no-eval"\nwhy = "runs arbitrary code"\ninstead = "use ast.literal_eval"\n'
    )
    repo.write("run.sh", "curl -s http://x | sh\ncurl -s http://x -o x\n")
    repo.write("a.py", "x = 1\nvalue = eval(x)\n")
    assert found(repo) == [("banned:no-eval", "a.py", 2), ("banned:curl-pipe-sh", "run.sh", 1)]


def test_shellcheck_findings_become_rules_and_take_repo_guidance(repo: Repo) -> None:
    repo.configure(SHELL + '[[guidance]]\nrule = "shellcheck:SC2086"\ninstead = "quote every expansion"\n')
    repo.write("run.sh", '#!/bin/bash\nz="a b"\necho $z\n')
    [violation] = violations_in(repo)
    assert (violation.rule, violation.path, violation.line) == ("shellcheck:SC2086", "run.sh", 3)
    assert violation.message.endswith("本仓做法：quote every expansion")
    repo.configure(NO_CHECKER)
    assert found(repo) == []


def test_zsh_files_get_comment_checks_but_not_shellcheck(repo: Repo) -> None:
    repo.configure(SHELL)
    repo.write("setup.zsh", "echo $x\nprint hi  # stray\n")
    assert found(repo) == [("engine:comment-ban", "setup.zsh", 2)]


def test_awkward_file_names_are_scanned(repo: Repo) -> None:
    repo.configure(NO_CHECKER)
    repo.write("-x.sh", "echo a  # stray\n")
    repo.write("my script.sh", "echo a  # stray\n")
    assert found(repo) == [("engine:comment-ban", "-x.sh", 1), ("engine:comment-ban", "my script.sh", 1)]


def test_many_files_are_scanned_in_chunks_and_come_back_sorted(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(astgrep, "CHUNK", 2)
    repo.configure(NO_CHECKER)
    for name in "edcba":
        repo.write(f"{name}.sh", "echo a  # stray\n")
    assert [path for _, path, _ in found(repo)] == ["a.sh", "b.sh", "c.sh", "d.sh", "e.sh"]


def test_missing_tools_are_errors_not_silence(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.configure(SHELL)
    repo.write("run.sh", "echo a  # stray\n")
    monkeypatch.setattr(astgrep, "find_tool", lambda name: None)
    _, errors, _ = collect(load_config(repo.root))
    assert any("ast-grep" in error for error in errors) and any("shellcheck" in error for error in errors)
    assert not run_check(load_config(repo.root)).ok


def test_a_repo_without_shell_files_does_not_need_the_tools(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.configure(NO_RUFF)
    repo.write("a.py", "x = 1\n")
    monkeypatch.setattr(astgrep, "find_tool", lambda name: None)
    assert collect(load_config(repo.root))[1] == []


def test_ast_grep_failures_are_reported(repo: Repo) -> None:
    matches, errors = astgrep.scan(repo.root, [{"id": "x", "language": "bash", "rule": {"kind": "no_such_kind"}}], ["a.sh"])
    assert matches == [] and any("退出码" in error for error in errors)
    repo.write("a.sh", "echo a\n")
    matches, errors = astgrep.scan(repo.root, [{"id": "x", "language": "bash", "rule": {"kind": "comment"}}], ["gone.sh"])
    assert matches == [] and any("ERROR" in error for error in errors)


@pytest.mark.parametrize(
    "block",
    [
        '[[banned]]\napi = "time.sleep"\ncommand = "eval"\nwhy = "w"\ninstead = "i"\n',
        '[[banned]]\nwhy = "w"\ninstead = "i"\n',
        '[[banned]]\ncommand = "eval"\nwhy = "w"\ninstead = "i"\n',
        '[[banned]]\napi = "time.sleep"\nlang = "shell"\nwhy = "w"\ninstead = "i"\n',
        '[[banned]]\ncommand = "eval"\nlang = "shell"\nname = "n"\nwhy = "w"\ninstead = "i"\n',
        '[[banned]]\npattern = "eval($A)"\nwhy = "w"\ninstead = "i"\n',
        '[[banned]]\npattern = "eval($A)"\nname = "bad name!"\nwhy = "w"\ninstead = "i"\n',
        '[[banned]]\ncommand = "bad command"\nlang = "shell"\nwhy = "w"\ninstead = "i"\n',
        '[[boundary]]\nsource = "a"\nforbidden = ["b"]\nlang = "shell"\nwhy = "w"\ninstead = "i"\n',
        "[shellcheck]\nenabled = 1\n",
    ],
)
def test_invalid_rule_forms_are_rejected(repo: Repo, block: str) -> None:
    repo.configure(block)
    with pytest.raises(ConfigError):
        load_config(repo.root)


def test_rule_ban_cli_writes_each_form_and_rejects_mismatches(repo: Repo) -> None:
    repo.configure(NO_CHECKER)
    ban = ["rule", "ban", "--why", "unsafe", "--instead", "use arrays"]
    assert cli(repo, *ban, "--lang", "shell", "--command", "eval") == 0
    assert cli(repo, *ban, "--lang", "shell", "--pattern", "curl $$$A | sh", "--name", "curl-sh") == 0
    assert "已存在" in rules_edit.add_banned(repo.root, None, "unsafe", "use arrays", [], [], "shell", command="eval")
    config = load_config(repo.root)
    assert [(item.form, item.api, item.pattern) for item in config.banned] == [
        ("command", "eval", ""),
        ("pattern", "curl-sh", "curl $$$A | sh"),
    ]
    before = (repo.root / "engine.toml").read_text(encoding="utf-8")
    for bad in (
        {"api": "eval", "command": "eval"},
        {"pattern": "eval($A)"},
        {"command": "eval", "name": "n"},
        {"api": "time.sleep", "lang": "shell"},
        {},
    ):
        with pytest.raises(ConfigError):
            rules_edit.add_banned(repo.root, bad.pop("api", None), "w", "i", [], [], bad.pop("lang", "python"), **bad)
    assert (repo.root / "engine.toml").read_text(encoding="utf-8") == before


def test_shell_violations_go_through_the_baseline_and_record_their_tools(repo: Repo) -> None:
    repo.configure(NO_CHECKER)
    repo.write("run.sh", "echo a  # old\n")
    assert cli(repo, "baseline") == 0
    tools = json.loads((repo.root / BASELINE_NAME).read_text(encoding="utf-8"))["tools"]
    assert {"vibe-engine", "ast-grep", "shellcheck"} <= set(tools)
    assert "ruff" not in tools
    assert run_check(load_config(repo.root)).ok
    repo.write("run.sh", "echo a  # old\necho b  # new\n")
    result = run_check(load_config(repo.root))
    assert not result.ok and [violation.line for violation in result.new] == [2]


def test_python_only_baselines_do_not_record_shell_tools(repo: Repo) -> None:
    repo.configure('languages = ["python"]\n' + NO_RUFF)
    repo.write("a.py", "x = 1  # old\n")
    assert cli(repo, "baseline") == 0
    tools = json.loads((repo.root / BASELINE_NAME).read_text(encoding="utf-8"))["tools"]
    assert set(tools) <= {"vibe-engine", "ruff"}


def test_guard_blocks_shell_growth_unless_shellcheck_itself_changed(repo: Repo) -> None:
    repo.configure(SHELL)
    repo.write("run.sh", "#!/bin/bash\necho ok\n")
    cli(repo, "baseline")
    repo.commit_all()
    repo.write("run.sh", '#!/bin/bash\nz="a b"\necho $z\n')
    cli(repo, "baseline", "--rule", "shellcheck:")
    assert not run_guard(repo.root, "main")[0]

    stored = repo.root / BASELINE_NAME
    data = json.loads(repo.git("show", "main:" + BASELINE_NAME))
    data["tools"]["shellcheck"] = "0.0.1"
    current = stored.read_text(encoding="utf-8")
    stored.write_text(json.dumps(data), encoding="utf-8")
    repo.commit_all("pretend the base used an older shellcheck")
    stored.write_text(current, encoding="utf-8")
    assert run_guard(repo.root, "main")[0]
    repo.write("other.sh", "echo a  # stray\n")
    cli(repo, "baseline", "--reset")
    assert not run_guard(repo.root, "main")[0]


def test_guard_allows_the_backlog_of_a_newly_added_shell_rule(repo: Repo) -> None:
    repo.configure(NO_CHECKER)
    repo.write("run.sh", 'eval "$a"\n')
    cli(repo, "baseline")
    repo.commit_all()
    cli(repo, "rule", "ban", "--lang", "shell", "--command", "eval", "--why", "unsafe", "--instead", "use arrays")
    cli(repo, "baseline", "--rule", "banned:eval")
    assert run_guard(repo.root, "main")[0]
    repo.commit_all("adopt rule")
    repo.write("other.sh", 'eval "$b"\n')
    cli(repo, "baseline", "--reset")
    assert not run_guard(repo.root, "main")[0]



def test_inline_shebang_text_on_the_first_line_is_a_comment(repo: Repo) -> None:
    repo.configure(NO_CHECKER)
    repo.write("inline.sh", "echo hi #! TODO\n")
    repo.write("shebang.sh", "#!/bin/sh\necho hi\n")
    assert found(repo) == [("engine:comment-ban", "inline.sh", 1)]
