from __future__ import annotations

import re

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import rules_table, rules_verify
from vibe_engine.cli import main
from vibe_engine.config import ConfigError, load_config
from vibe_engine.runner import run_check


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


PY_BAN = """
[[banned]]
api = "time.sleep"
why = "sleep hides races"
instead = "use wait_until"
paths = ["src"]
bad = "import time\\ntime.sleep(1)"
good = "import time\\ntime.time()"
"""


def test_a_working_rule_with_examples_passes(repo: Repo) -> None:
    repo.configure(NO_RUFF + PY_BAN)
    assert rules_verify.verify(load_config(repo.root)) == []
    assert cli(repo, "rules", "verify") == 0


def test_a_bad_example_that_is_not_caught_fails(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(NO_RUFF + PY_BAN.replace("time.sleep(1)", "time.time()"))
    failures = rules_verify.verify(load_config(repo.root))
    assert [failure.rule for failure in failures] == ["banned:time.sleep"]
    assert "bad 示例没有被这条规则命中" in failures[0].message
    assert cli(repo, "rules", "verify") == 1


def test_a_good_example_that_is_caught_fails(repo: Repo) -> None:
    repo.configure(NO_RUFF + PY_BAN.replace("time.time()", "time.sleep(2)", 1).replace('good = "import time\\ntime.sleep(2)"', 'good = "import time\\ntime.sleep(2)"'))
    messages = [failure.message for failure in rules_verify.verify(load_config(repo.root))]
    assert any("good 示例被这条规则命中" in message for message in messages)


def test_ci_gate_fails_when_a_rule_stops_matching_its_bad_example(repo: Repo) -> None:
    repo.configure(NO_RUFF + PY_BAN.replace("time.sleep(1)", "pass"))
    result = run_check(load_config(repo.root), "ci", with_commands=False)
    assert not result.ok and any("规则自检失败 banned:time.sleep" in error for error in result.errors)
    assert run_check(load_config(repo.root), "hook", with_commands=False).ok


def test_rules_without_examples_are_not_verified_and_are_listed_as_unproven(repo: Repo) -> None:
    repo.configure(NO_RUFF + PY_BAN.replace('bad = "import time\\ntime.sleep(1)"\n', "").replace('good = "import time\\ntime.time()"\n', ""))
    config = load_config(repo.root)
    assert rules_verify.verify(config) == []
    assert rules_verify.unproven(config) == ["banned:time.sleep"]


def test_boundary_examples(repo: Repo) -> None:
    repo.configure(
        NO_RUFF
        + """
[[boundary]]
source = "app.ui"
forbidden = ["app.db"]
why = "layering"
instead = "use services"
bad = "from app.db import session"
good = "from app.services import load"
"""
    )
    assert rules_verify.verify(load_config(repo.root)) == []
    repo.configure(NO_RUFF + "[[boundary]]\nsource = \"app.ui\"\nforbidden = [\"app.db\"]\nwhy = \"a\"\ninstead = \"b\"\nbad = \"import os\"\n")
    assert [failure.rule for failure in rules_verify.verify(load_config(repo.root))] == ["boundary:app.ui"]


def test_shell_and_js_rules_can_carry_examples(repo: Repo) -> None:
    repo.configure(
        'languages = ["python", "shell", "js"]\n'
        + NO_RUFF
        + """
[[banned]]
command = "eval"
lang = "shell"
why = "injection"
instead = "use arrays"
bad = "eval \\"$x\\""
good = "echo ok"

[[banned]]
import = "react"
names = ["useEffect"]
lang = "js"
why = "hidden data flow"
instead = "derive state"
bad = "import { useEffect } from 'react'"
good = "import { useState } from 'react'"
"""
    )
    assert rules_verify.verify(load_config(repo.root)) == []


def test_rule_ban_cli_stores_examples_and_reports_current_hits(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(NO_RUFF)
    repo.write("src/a.py", "import time\ntime.sleep(1)\n")
    assert cli(repo, "rule", "ban", "time.sleep", "--why", "slow", "--instead", "wait", "--path", "src") == 0
    out = capsys.readouterr().out
    assert "这条规则现在命中 1 处" in out and "src/a.py:2" in out
    assert cli(repo, "rule", "ban", "os.system", "--why", "shell", "--instead", "subprocess", "--bad", "import os\nos.system('x')") == 0
    assert cli(repo, "rules", "verify") == 0
    assert 'bad = "import os\\nos.system(' in (repo.root / "engine.toml").read_text(encoding="utf-8")


def test_a_rule_with_no_hits_and_no_example_is_flagged_as_unproven(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(NO_RUFF)
    assert cli(repo, "rule", "ban", "pickle", "--why", "unsafe", "--instead", "json") == 0
    assert "还没有被证明能命中" in capsys.readouterr().out


def test_examples_must_be_strings(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[[banned]]\napi = "x.y"\nwhy = "a"\ninstead = "b"\nbad = 1\n')
    with pytest.raises(ConfigError):
        load_config(repo.root)


def test_rules_table_lists_enforcement_and_counts(repo: Repo) -> None:
    repo.configure(NO_RUFF + PY_BAN + '\n[[command]]\nname = "tests"\nrun = "true"\n')
    rows = {row.rule: row for row in rules_table.build(load_config(repo.root))}
    assert rows["banned:time.sleep"].example == "有"
    assert rows["command:tests"].enforced_by.startswith("命令")
    assert "banned:time.sleep" in rules_table.render_md(list(rows.values()))
    assert cli(repo, "rules", "--format", "json") == 0


def test_typescript_rule_examples_default_to_ts(repo: Repo) -> None:
    repo.configure('languages = ["js"]\n' + """
[[banned]]
lang = "js"
pattern = "let $NAME: any;"
name = "any-declaration"
syntax = "typescript"
why = "loses type information"
instead = "use a precise type"
bad = "let value: any;"
good = "let value: number;"
""")
    config = load_config(repo.root)
    assert rules_verify.verify_rule(config, config.banned[0]) == []


@pytest.mark.parametrize("label, snippet", [("bad", "time.sleep(1)"), ("good", "time.time()")])
def test_invalid_python_rule_example_reports_syntax_error(repo: Repo, label: str, snippet: str) -> None:
    repo.configure(NO_RUFF + PY_BAN.replace(snippet, "eval(x"))
    failures = rules_verify.verify(load_config(repo.root))
    assert [failure.rule for failure in failures] == ["banned:time.sleep"]
    assert f"{label} 示例检查出错" in failures[0].message
    assert re.search("was never closed|unexpected EOF", failures[0].message)
