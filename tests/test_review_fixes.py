from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import NoReturn

import pytest

from conftest import NO_RUFF, Repo

from vibe_engine import evidence, fixing, hook, loosening, rules_verify, scaffold
from vibe_engine.cli import main
from vibe_engine.config import load_config, parse_config
from vibe_engine.runner import run_check


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def payload(repo: Repo, session: str, event: str) -> str:
    return json.dumps({"cwd": str(repo.root), "session_id": session, "hook_event_name": event})


CUSTOM_HOOK = "#!/bin/sh\nset -e\nnpm run lint\nvibe-engine check --gate commit\n"


def test_init_keeps_a_pre_commit_hook_that_has_custom_commands(repo: Repo) -> None:
    repo.git("init", "-q", "-b", "main")
    repo.write(".githooks/pre-commit", CUSTOM_HOOK)
    for _ in range(2):
        lines = scaffold.init(repo.root)
        assert (repo.root / ".githooks/pre-commit").read_text(encoding="utf-8") == CUSTOM_HOOK
        assert any("含自定义内容" in line for line in lines)


def test_init_still_refreshes_a_hook_it_generated_itself(repo: Repo) -> None:
    repo.git("init", "-q", "-b", "main")
    scaffold.init(repo.root)
    assert (repo.root / ".githooks/pre-commit").read_text(encoding="utf-8") == scaffold.GIT_HOOK
    assert not any("含自定义内容" in line for line in scaffold.init(repo.root))


def test_a_failed_shared_rule_edit_leaves_every_file_untouched(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.write("rules/shared.toml", '[[banned]]\napi = "os.system"\nwhy = "shell"\ninstead = "subprocess"\n')
    repo.configure('extends = ["rules/shared.toml"]\n' + NO_RUFF)
    shared_before = (repo.root / "rules/shared.toml").read_text(encoding="utf-8")
    config_before = (repo.root / "engine.toml").read_text(encoding="utf-8")
    assert cli(repo, "rule", "ban", "not a name!", "--why", "a", "--instead", "b", "--shared", "rules/shared.toml") == 2
    assert cli(repo, "rule", "ban", "--lang", "shell", "--command", "eval", "--why", "a", "--instead", "a", "--shared", "rules/shared.toml") == 2
    assert (repo.root / "rules/shared.toml").read_text(encoding="utf-8") == shared_before
    assert (repo.root / "engine.toml").read_text(encoding="utf-8") == config_before
    capsys.readouterr()
    assert cli(repo, "check") == 0


def test_a_failed_first_shared_rule_does_not_create_the_shared_file(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    assert cli(repo, "rule", "ban", "bad name!", "--why", "a", "--instead", "b", "--shared", "rules/new.toml") == 2
    assert not (repo.root / "rules/new.toml").exists()
    assert "extends" not in (repo.root / "engine.toml").read_text(encoding="utf-8")


def test_adding_the_same_shared_rule_twice_is_reported_not_duplicated(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(NO_RUFF)
    args = ("rule", "ban", "os.system", "--why", "shell", "--instead", "subprocess", "--shared", "rules/shared.toml")
    assert cli(repo, *args) == 0
    capsys.readouterr()
    assert cli(repo, *args) == 0
    assert "规则已存在" in capsys.readouterr().out
    assert (repo.root / "rules/shared.toml").read_text(encoding="utf-8").count("os.system") == 1


def test_rule_examples_never_write_outside_their_scratch_folder(repo: Repo) -> None:
    scratch = Path(tempfile.gettempdir())
    repo.configure(
        'languages = ["python", "js"]\n'
        + NO_RUFF
        + '[[banned]]\napi = "time.sleep"\nwhy = "a"\ninstead = "b"\npaths = ["../outside"]\nbad = "import time\\ntime.sleep(1)"\n'
        + '[[boundary]]\nsource = "../../escaped"\nforbidden = ["x"]\nwhy = "a"\ninstead = "b"\nlang = "js"\nbad = "import x from \\"x\\""\n'
    )
    failures = rules_verify.verify(load_config(repo.root))
    assert [failure.rule for failure in failures] == ["banned:time.sleep", "boundary:../../escaped"]
    assert all("越界" in failure.message for failure in failures)
    assert not (scratch / "outside").exists() and not (scratch.parent / "escaped").exists()


COVERED = """
[[command]]
name = "flow"
run = "test -f src/keep.py && test -f src/gone.py"
gates = ["commit", "ci"]
files = ["src/*"]
verify = true
"""


def covered_repo(repo: Repo, extra: str = COVERED) -> None:
    repo.configure(NO_RUFF + extra)
    repo.write("src/keep.py", "x = 1\n")
    repo.write("src/gone.py", "y = 1\n")
    repo.write("docs/notes.md", "hi\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()
    assert cli(repo, "verify", "flow") == 0


def test_deleting_a_covered_file_counts_as_a_change_and_needs_verification(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    covered_repo(repo)
    hook.prompt(payload(repo, "d1", "UserPromptSubmit"))
    (repo.root / "src/gone.py").unlink()
    capsys.readouterr()
    assert hook.stop(payload(repo, "d1", "Stop")) == hook.BLOCK
    assert "vibe-engine verify flow" in capsys.readouterr().err


def test_renaming_a_covered_file_out_of_scope_counts_as_a_change(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    covered_repo(repo)
    hook.prompt(payload(repo, "d2", "UserPromptSubmit"))
    repo.git("mv", "src/gone.py", "docs/gone.py")
    assert hook.stop(payload(repo, "d2", "Stop")) == hook.BLOCK


def test_a_deletion_committed_during_the_turn_counts_as_a_change(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    covered_repo(repo)
    hook.prompt(payload(repo, "d3", "UserPromptSubmit"))
    repo.git("mv", "src/gone.py", "docs/gone.py")
    repo.commit_all("move")
    assert hook.stop(payload(repo, "d3", "Stop")) == hook.BLOCK


def test_a_file_deleted_before_the_turn_is_not_this_turns_change(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    covered_repo(repo, COVERED.replace(" && test -f src/gone.py", ""))
    (repo.root / "src/gone.py").unlink()
    assert cli(repo, "verify", "flow") == 0
    hook.prompt(payload(repo, "d4", "UserPromptSubmit"))
    repo.write("docs/notes.md", "changed\n")
    capsys.readouterr()
    assert hook.stop(payload(repo, "d4", "Stop")) == 0


def test_gates_do_not_trip_over_deleted_paths(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    covered_repo(repo, COVERED.replace('gates = ["commit", "ci"]', 'gates = ["hook", "commit", "ci"]'))
    hook.prompt(payload(repo, "d5", "UserPromptSubmit"))
    (repo.root / "src/gone.py").unlink()
    assert hook.stop(payload(repo, "d5", "Stop")) == hook.BLOCK
    assert "命令 flow 失败" in capsys.readouterr().err
    assert hook.edit(json.dumps({"cwd": str(repo.root), "tool_input": {"file_path": str(repo.root / "src/gone.py")}})) == 0


SLOW_READER = """
[[command]]
name = "racy"
run = "cat src/a.py > /dev/null && echo changed >> src/a.py"
gates = ["commit", "ci"]
files = ["src/a.py"]
verify = true
"""


def test_no_record_is_written_when_covered_files_change_during_the_run(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(NO_RUFF + SLOW_READER)
    repo.write("src/a.py", "x = 1\n")
    assert cli(repo, "verify", "racy") == 1
    assert "验证期间" in capsys.readouterr().out
    assert evidence.load(repo.root, "racy") is None
    config = load_config(repo.root)
    assert not run_check(config, "ci").ok
    assert evidence.load(repo.root, "racy") is None


def test_an_explicit_failure_on_the_same_content_revokes_the_old_record(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(NO_RUFF + '[[command]]\nname = "flaky"\nrun = "test -f ok.flag"\ngates = ["commit", "ci"]\nfiles = ["src/a.py"]\nverify = true\n')
    repo.write("src/a.py", "x = 1\n")
    repo.write("ok.flag", "")
    assert cli(repo, "verify", "flaky") == 0
    config = load_config(repo.root)
    assert evidence.is_fresh(config, config.commands[0])
    (repo.root / "ok.flag").unlink()
    assert cli(repo, "verify", "flaky") == 1
    assert not evidence.is_fresh(config, config.commands[0])
    repo.write("ok.flag", "")
    cli(repo, "verify", "flaky")
    (repo.root / "ok.flag").unlink()
    run_check(config, "ci")
    assert not evidence.is_fresh(config, config.commands[0])


def test_a_timeout_does_not_revoke_the_record(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[[command]]\nname = "slow"\nrun = "test -f fast.flag || sleep 5"\ngates = ["commit", "ci"]\nfiles = ["src/a.py"]\ntimeout = 1\nverify = true\n')
    repo.write("src/a.py", "x = 1\n")
    repo.write("fast.flag", "")
    assert cli(repo, "verify", "slow") == 0
    (repo.root / "fast.flag").unlink()
    assert cli(repo, "verify", "slow") == 1
    config = load_config(repo.root)
    assert evidence.is_fresh(config, config.commands[0])


def differences(old: str, new: str) -> list[str]:
    return loosening.diff(parse_config(old, Path(".")), parse_config(new, Path(".")))


TWO_SCOPES = (
    '[[banned]]\napi = "os.system"\nwhy = "a"\ninstead = "b"\npaths = ["pkg"]\n'
    '[[banned]]\napi = "os.system"\nwhy = "a"\ninstead = "c"\npaths = ["tests"]\n'
)
WHOLE_MODULE = 'languages = ["js"]\n[[banned]]\nimport = "react"\nlang = "js"\nwhy = "a"\ninstead = "b"\n'


def test_a_config_with_two_scopes_for_one_api_does_not_loosen_against_itself() -> None:
    assert differences(TWO_SCOPES, TWO_SCOPES) == []


def test_dropping_one_of_two_scopes_is_loosening() -> None:
    assert differences(TWO_SCOPES, TWO_SCOPES.split("[[banned]]")[1].join(["[[banned]]", ""])) == ["banned:os.system narrowed scope"]


def test_narrowing_a_whole_module_ban_to_one_name_is_loosening() -> None:
    assert differences(WHOLE_MODULE, WHOLE_MODULE + 'names = ["useEffect"]\n') == ["banned:react dropped names"]


def test_widening_a_name_ban_to_the_whole_module_is_not_loosening() -> None:
    assert differences(WHOLE_MODULE + 'names = ["useEffect"]\n', WHOLE_MODULE) == []
    more = WHOLE_MODULE + 'names = ["useEffect", "useMemo"]\n'
    assert differences(WHOLE_MODULE + 'names = ["useEffect"]\n', more) == []
    assert differences(more, WHOLE_MODULE + 'names = ["useEffect"]\n') == ["banned:react dropped names"]


def test_removing_the_path_limit_of_a_rule_is_not_loosening() -> None:
    scoped = '[[banned]]\napi = "os.system"\nwhy = "a"\ninstead = "b"\npaths = ["pkg"]\n'
    assert differences(scoped, scoped.replace('paths = ["pkg"]\n', "")) == []


SHELL = 'languages = ["shell"]\n[shellcheck]\nseverity = "style"\n'
SCRIPT = '#!/bin/sh\necho $1\necho `date`\n'


def test_shell_fix_only_touches_the_selected_rule(repo: Repo) -> None:
    repo.configure(SHELL)
    repo.write("run.sh", SCRIPT)
    repo.git("init", "-q", "-b", "main")
    config = load_config(repo.root)
    found = run_check(config, "ci", with_commands=False).violations
    assert {"shellcheck:SC2086", "shellcheck:SC2006"} <= {violation.rule for violation in found}
    fixing.apply(config, found, rules=["shellcheck:SC2086"])
    assert (repo.root / "run.sh").read_text(encoding="utf-8") == '#!/bin/sh\necho "$1"\necho `date`\n'


def test_shell_fix_without_a_selection_fixes_every_safe_rule_at_the_configured_severity(repo: Repo) -> None:
    repo.configure(SHELL)
    repo.write("run.sh", SCRIPT)
    repo.git("init", "-q", "-b", "main")
    config = load_config(repo.root)
    fixing.apply(config, run_check(config, "ci", with_commands=False).violations)
    assert (repo.root / "run.sh").read_text(encoding="utf-8") == '#!/bin/sh\necho "$1"\necho $(date)\n'
    repo.write("run.sh", SCRIPT)
    repo.configure(SHELL.replace('"style"', '"info"'))
    config = load_config(repo.root)
    fixing.apply(config, run_check(config, "ci", with_commands=False).violations)
    assert "`date`" in (repo.root / "run.sh").read_text(encoding="utf-8")


def test_adding_a_hook_gate_does_not_hide_a_narrower_file_scope() -> None:
    before = '[[command]]\nname = "tests"\nrun = "pytest"\n'
    after = before + 'gates = ["hook", "commit", "ci"]\nfiles = ["src/*"]\n'
    assert differences(before, after) == ["command:tests restricted files"]
    in_hook = before + 'gates = ["hook", "commit", "ci"]\n'
    assert differences(in_hook, in_hook + 'files = ["src/*"]\n') == ["command:tests restricted files"]


def test_files_whose_names_start_with_a_dash_are_checked_by_ruff(repo: Repo) -> None:
    repo.configure("")
    repo.write("-dash.py", "import os\n")
    result = run_check(load_config(repo.root), "ci", with_commands=False)
    assert result.errors == []
    assert [(violation.rule, violation.path) for violation in result.new] == [("ruff:F401", "-dash.py")]


def test_ruff_fix_handles_dash_named_files(repo: Repo) -> None:
    repo.configure("")
    repo.write("-dash.py", "import os\nx = 1\n")
    repo.git("init", "-q", "-b", "main")
    config = load_config(repo.root)
    fixing.apply(config, run_check(config, "ci", with_commands=False).violations)
    assert (repo.root / "-dash.py").read_text(encoding="utf-8") == "x = 1\n"


def test_a_broken_config_blocks_three_times_then_releases_with_a_clear_message(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.write("engine.toml", "this is not toml [[[\n")
    assert [hook.stop(payload(repo, "brk", "Stop")) for _ in range(hook.MAX_BLOCKS)] == [hook.BLOCK] * hook.MAX_BLOCKS
    capsys.readouterr()
    assert hook.stop(payload(repo, "brk", "Stop")) == 0
    assert "engine.toml 一直无法加载" in json.loads(capsys.readouterr().out)["systemMessage"]


def test_fixing_the_broken_config_clears_the_block_counter(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.write("engine.toml", "this is not toml [[[\n")
    hook.stop(payload(repo, "brk2", "Stop"))
    repo.configure()
    capsys.readouterr()
    assert hook.stop(payload(repo, "brk2", "Stop")) == 0


def test_a_fresh_init_leaves_doctor_with_nothing_missing(repo: Repo) -> None:
    from vibe_engine import doctor

    scaffold.init(repo.root, agents=("claude",))
    lines, _ = doctor.report(load_config(repo.root))
    assert not [line for line in lines if "缺失" in line and "feature-map" in line]
    assert doctor.feature_map_problems(load_config(repo.root)) == []


def test_the_baseline_is_replaced_atomically(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from vibe_engine import baseline
    from collections import Counter

    repo.configure()
    baseline.save(repo.root, Counter({("r", "a.py", "x"): 1}))
    before = (repo.root / ".engine/baseline.json").read_text(encoding="utf-8")

    def broken(*args: object, **kwargs: object) -> NoReturn:
        raise OSError("disk full")

    monkeypatch.setattr("vibe_engine.files.os.replace", broken)
    with pytest.raises(OSError, match="^disk full$"):
        baseline.save(repo.root, Counter({("r", "b.py", "y"): 5}))
    assert (repo.root / ".engine/baseline.json").read_text(encoding="utf-8") == before
