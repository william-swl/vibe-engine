from __future__ import annotations

import json
import shlex
from collections import Counter
from pathlib import Path

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import agents, baseline, events, hook, loosening, rules_table, webreport
from vibe_engine.checks import mypy
from vibe_engine.cli import main
from vibe_engine.config import BASELINE_NAME, load_config
from vibe_engine.guard import run_guard
from vibe_engine.model import Violation
from vibe_engine.runner import run_check


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def test_python_import_aliases_are_local_to_each_scope(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[[banned]]\napi = "os.path.exists"\nwhy = "a"\ninstead = "b"\n')
    repo.write("a.py", "from os import path\n\ndef other():\n    from pathlib import Path as path\n    return path\n\npath.exists('x')\n")
    assert [(item.rule, item.line) for item in run_check(load_config(repo.root)).new] == [("banned:os.path.exists", 7)]


def test_guard_limits_shared_changes_to_rules_from_that_file(repo: Repo) -> None:
    repo.configure('extends = ["shared.toml"]\n' + NO_RUFF)
    repo.write("shared.toml", '[[banned]]\napi = "time.sleep"\nwhy = "a"\ninstead = "b"\n')
    repo.write("a.py", "x = 1\n")
    assert cli(repo, "baseline") == 0
    repo.commit_all()
    repo.write("shared.toml", '[[banned]]\napi = "time.sleep"\nwhy = "c"\ninstead = "b"\n')
    repo.write("a.py", "x = 1  # comment\n")
    assert cli(repo, "baseline", "--reset") == 0
    passed, messages = run_guard(repo.root, "HEAD")
    assert not passed
    assert any("基线相对 HEAD 增长" in message for message in messages)


def test_markdown_checks_nested_list_links_but_skips_indented_code(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[docs]\nenabled = true\n')
    repo.write("README.md", "- Parent\n    - [broken](missing.md)\n\n          [example](code.md)\n\nEnd\n\n    [example](standalone.md)\n")
    result = run_check(load_config(repo.root))
    assert [(item.rule, item.line) for item in result.new] == [("docs:link", 2)]


@pytest.mark.parametrize("statement, cycle", [
    ('import { type Foo } from "./b";', False),
    ('import { type as value } from "./b";', True),
    ('import { type Foo, value } from "./b";', True),
    ('export { type Foo } from "./b";', False),
    ('const b = import(/* chunk */ "./b", { with: { type: "json" } });', True),
])
def test_js_graph_distinguishes_type_only_and_runtime_imports(repo: Repo, statement: str, cycle: bool) -> None:
    repo.configure('languages = ["js"]\n[rules]\nimport_cycles = "on"\ncomment_ban = false\n')
    repo.write("a.ts", statement + "\n")
    repo.write("b.ts", 'import "./a";\n')
    result = run_check(load_config(repo.root), "ci")
    assert result.errors == []
    assert bool(result.new) is cycle


def test_js_graph_resolves_root_directory_and_conditional_exports(repo: Repo) -> None:
    repo.configure('languages = ["js"]\n[rules]\nimport_cycles = "on"\n')
    repo.write("package.json", '{"name":"workspace","exports":{".":{"types":"./types.d.ts","import":"./entry.ts"}}}')
    repo.write("index.ts", 'import "workspace";\n')
    repo.write("entry.ts", 'import ".";\n')
    result = run_check(load_config(repo.root), "ci")
    assert {item.path for item in result.new} == {"index.ts", "entry.ts"}


def test_empty_js_block_comment_is_not_jsdoc(repo: Repo) -> None:
    repo.configure('languages = ["js"]\n')
    repo.write("a.ts", "/**/\nconst x = 1;\n")
    assert [item.rule for item in run_check(load_config(repo.root)).new] == ["engine:comment-ban"]


def test_loosening_can_be_recorded_again_with_a_new_date(repo: Repo) -> None:
    record = '\n[[loosened]]\nwhat = "rules.comment_ban off"\nwhy = "reviewed"\ndate = "2026-01-01"\n'
    repo.configure(NO_RUFF + record)
    before = load_config(repo.root)
    repo.configure('[rules]\ncomment_ban = false\n' + NO_RUFF + record + record.replace("2026-01-01", "2026-02-01"))
    after = load_config(repo.root)
    assert loosening.unrecorded(loosening.diff(before, after), before, after) == []


def test_rule_totals_respect_rule_names_and_include_edit_blocks(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[[banned]]\napi = "os.path"\nwhy = "a|b"\ninstead = "c"\n')
    baseline.save(repo.root, Counter({("banned:os.pathlike", "a.py", "x"): 1}))
    events.record(repo.root, {"outcome": "edit-block", "gate": "edit", "rules": {"banned:os.path.exists": 1}})
    rows = rules_table.build(load_config(repo.root))
    row = next(item for item in rows if item.rule == "banned:os.path")
    assert (row.baselined, row.blocked) == (0, 1)
    assert r"a\|b" in rules_table.render_md(rows)


def test_partial_commit_json_preserves_real_baseline_history(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(NO_RUFF)
    repo.write("a.py", "x = 1\n")
    baseline.save(repo.root, baseline.count([Violation("engine:comment-ban", "a.py", 1, "", "x = 1")]))
    repo.commit_all()
    baseline.save(repo.root, Counter())
    repo.git("add", BASELINE_NAME)
    repo.write("scratch.txt", "untracked\n")
    assert cli(repo, "check", "--gate", "commit", "--format", "json", "--trend") == 0
    data = json.loads(capsys.readouterr().out)
    assert [point["total"] for point in data["trend"]["points"]] == [1, 0]


def test_stop_compares_existing_baseline_entries_under_the_original_scope(repo: Repo) -> None:
    repo.configure('paths = ["a.py"]\n' + NO_RUFF)
    repo.write("a.py", "x = 1\n")
    repo.write("b.py", "x = 1  # old\n")
    assert cli(repo, "baseline") == 0
    repo.commit_all()
    repo.configure('paths = ["a.py", "b.py"]\n' + NO_RUFF)
    assert cli(repo, "baseline", "--reset") == 0
    before_text = repo.git("show", "HEAD:" + BASELINE_NAME)
    config = load_config(repo.root)
    before = loosening.config_from(repo.git("show", "HEAD:engine.toml"), repo.root)
    assert hook.tampering(repo.root, {BASELINE_NAME: before_text}, config, before).grown == []


def test_package_init_does_not_cycle_on_an_unindexed_child(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[rules]\nimport_cycles = "on"\n')
    repo.write("pkg/__init__.py", "import pkg.generated\n")
    assert run_check(load_config(repo.root), "ci").new == []


def test_a_larger_mypy_target_can_adopt_its_existing_diagnostics(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[mypy]\nenabled = true\ntargets = ["a.py"]\n')
    repo.write("a.py", "x = 1\n")
    repo.write("b.py", 'x: int = "old"\n')
    baseline.save(repo.root, Counter())
    repo.commit_all()
    repo.configure(NO_RUFF + '[mypy]\nenabled = true\ntargets = ["a.py", "b.py"]\n')
    baseline.save(repo.root, Counter({("mypy:assignment", "b.py", 'x: int = "old"'): 1}))
    assert run_guard(repo.root, "HEAD")[0]


def test_module_hook_installation_is_idempotent(repo: Repo) -> None:
    target = repo.root / ".claude/settings.json"
    command = "python -m vibe_engine.cli hook stop"
    agents.ensure_hook(target, agents.CLAUDE, command, "Stop")
    agents.ensure_hook(target, agents.CLAUDE, command, "Stop")
    assert len(agents.hook_entries(target, "Stop")) == 1


def test_extends_append_preserves_multiline_comments(repo: Repo) -> None:
    repo.write("a.toml", "")
    config = repo.configure('extends = [\n    "a.toml" # keep ] this comment\n]\n' + NO_RUFF)
    assert cli(repo, "rule", "ban", "os.path", "--why", "a", "--instead", "b", "--shared", "b.toml") == 0
    assert load_config(repo.root).extends == ("a.toml", "b.toml")
    assert "# keep ] this comment" in config.read_text(encoding="utf-8")


def test_failed_explicit_mypy_setup_removes_new_engine_config(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.write("a.py", "x = 1\n")
    monkeypatch.setattr(mypy, "version", lambda config: None)
    assert cli(repo, "init", "--with-mypy") == 2
    assert not (repo.root / "engine.toml").exists()
    assert not (repo.root / BASELINE_NAME).exists()


def test_feedback_accepts_mypy_docs_and_frozen_rules(repo: Repo) -> None:
    repo.configure()
    for rule in ("mypy:assignment", "docs:link", "frozen:README.md"):
        assert cli(repo, "feedback", rule) == 0


def test_report_rule_families_link_to_documentation_indexes(repo: Repo) -> None:
    repo.configure('languages = ["python", "shell"]\n[mypy]\nenabled = true\n')
    _, data = webreport.build(load_config(repo.root))
    assert data["rules"]["mypy:*"]["url"].endswith("error_code_list.html")
    assert data["rules"]["shellcheck:*"]["url"].endswith("/wiki/")


def test_mypy_diagnostic_via_symlink_maps_to_indexed_source(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    repo.configure(NO_RUFF + '[mypy]\nenabled = true\ntargets = ["src"]\n')
    repo.write("src/a.py", 'x: int = "old"\n')
    (repo.root / "alias").symlink_to(repo.root / "src", target_is_directory=True)
    diagnostic = json.dumps({"file": "alias/a.py", "line": 1, "severity": "error", "message": "wrong type", "code": "assignment"})
    monkeypatch.setattr(mypy, "_run", lambda *args: subprocess.CompletedProcess([], 1, diagnostic, ""))
    result = run_check(load_config(repo.root), "ci")
    assert [(item.rule, item.path) for item in result.new] == [("mypy:assignment", "src/a.py")]


def test_generated_workflow_passes_the_install_spec_as_one_argument(repo: Repo) -> None:
    spec = "vibe-engine @ git+https://example.org/project.git@release"
    repo.git("init", "-q")
    assert cli(repo, "init", "--install-spec", spec) == 0
    workflow = (repo.root / ".github/workflows/vibe-engine.yml").read_text(encoding="utf-8")
    command = next(line.strip() for line in workflow.splitlines() if line.strip().startswith("pip install"))
    assert shlex.split(command) == ["pip", "install", "--", spec]



def test_atomic_writes_keep_the_existing_mode_during_concurrent_replacement(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from vibe_engine.files import write_atomic

    target = tmp_path / "data"
    target.touch(mode=0o640)
    values = [str(number) * 4096 for number in range(32)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda value: write_atomic(target, value), values))
    assert target.read_text(encoding="utf-8") in values
    assert target.stat().st_mode & 0o777 == 0o640
    assert list(tmp_path.iterdir()) == [target]


def test_event_rotation_keeps_concurrent_appends(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(events, "MAX_BYTES", 6000)
    target = repo.write(events.EVENTS_NAME, (json.dumps({"old": "x" * 320}) + "\n") * 20)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda number: events.record(repo.root, {"new": number}), range(30)))
    assert {item["new"] for item in events.load(repo.root) if "new" in item} == set(range(30))
    assert target.stat().st_size <= events.MAX_BYTES


def test_hook_state_is_private_and_expires(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import time

    from vibe_engine import statefiles, touch

    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    state = statefiles.path(repo.root, "s", "state")
    assert state is not None
    statefiles.save(state, "{}")
    assert state.parent.stat().st_mode & 0o777 == 0o700
    assert state.stat().st_mode & 0o777 == 0o600
    old = time.time() - statefiles.MAX_AGE - 1
    os.utime(state, (old, old))
    statefiles.path(repo.root, "other", "snapshot")
    assert not state.exists()
    touch.save(repo.root, "")
    assert not list(state.parent.iterdir())
    assert touch.touched(repo.root, "") is None


def test_a_sessionless_hook_retry_uses_the_agents_active_flag(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.write("engine.toml", "not toml")
    payload = {"cwd": str(repo.root), "hook_event_name": "Stop"}
    assert hook.stop(json.dumps(payload)) == hook.BLOCK
    assert hook.stop(json.dumps({**payload, "stop_hook_active": True})) == 0
    assert "engine.toml 一直无法加载" in capsys.readouterr().out


def test_missing_git_allows_local_checks_but_reports_guard_failure(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.configure(NO_RUFF)
    repo.write("a.py", "x = 1\n")
    monkeypatch.setenv("PATH", "")
    config = load_config(repo.root)
    assert run_check(config).ok
    ok, messages = run_guard(repo.root, "HEAD")
    assert not ok and "Git 无法启动" in messages[0]


def test_shell_command_reports_undecodable_output_and_launch_failures(tmp_path: Path) -> None:
    from vibe_engine.runner import _run_shell

    assert _run_shell("printf '\\377'", tmp_path, 5) == (0, "�", False)
    exit_code, output, timed_out = _run_shell("true", tmp_path / "missing", 5)
    assert exit_code != 0 and "无法启动命令" in output and not timed_out


def test_ruff_fixes_partition_the_files_into_batches(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from vibe_engine import fixing

    repo.configure(NO_RUFF)
    config = load_config(repo.root)
    calls = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command[command.index("--") + 1:])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(fixing, "CHUNK", 2)
    monkeypatch.setattr(fixing.subprocess, "run", run)
    assert fixing._fix_ruff(config, {"F401"}, ["a.py", "b.py", "c.py"]) is None
    assert calls == [["a.py", "b.py"], ["c.py"]]


def test_commit_discovery_uses_only_indexed_sources_and_manifests(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from vibe_engine import staged
    from vibe_engine.files import find_named, python_stubs

    repo.configure(NO_RUFF)
    repo.write(".gitignore", "ignored.py\nignored.pyi\npackage.json\n")
    repo.write("a.py", "x = 1\n")
    repo.commit_all()
    repo.write("ignored.py", "x = 1  # local comment\n")
    repo.write("ignored.pyi", "x: int\n")
    repo.write("package.json", "{}\n")
    repo.write("scratch.txt", "untracked\n")
    config = load_config(repo.root)
    with staged.snapshot(repo.root, config) as result:
        assert result.config is not None
        assert (result.config.root / "ignored.py").is_symlink()
        assert python_stubs(result.config) == []
        assert find_named(result.config, ("package.json",)) == []
    assert cli(repo, "check", "--gate", "commit") == 0
    assert "新增违规 0" in capsys.readouterr().out


def test_test_runner_falls_back_to_python3(tmp_path: Path) -> None:
    import subprocess

    script = Path(__file__).resolve().parents[1] / "scripts/run-tests.sh"
    if not script.is_file():
        pytest.skip("source distribution omits repository scripts")
    python = tmp_path / "python3"
    python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    python.chmod(0o700)
    run = subprocess.run(["/bin/sh", str(script), "--version"], cwd=tmp_path,
                         env={"PATH": str(tmp_path)}, capture_output=True, text=True)
    assert run.returncode == 0 and run.stdout.splitlines() == ["-m", "pytest", "-q", "--version"]


@pytest.mark.parametrize("override", [False, True])
def test_verify_engine_resolves_cli_before_changing_directories(tmp_path: Path, override: bool) -> None:
    import os
    import subprocess
    import sys

    script = Path(__file__).resolve().parents[1] / "scripts/verify-engine.sh"
    if not script.is_file():
        pytest.skip("source distribution omits repository scripts")
    tools = tmp_path / "bin"
    tools.mkdir()
    engine = tools / "vibe-engine"
    engine.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m vibe_engine.cli "$@"\n', encoding="utf-8")
    engine.chmod(0o700)
    env = dict(os.environ)
    env.pop("VIBE_ENGINE", None)
    if override:
        env["VIBE_ENGINE"] = "bin/vibe-engine"
    else:
        env["PATH"] = "bin:" + env.get("PATH", os.defpath)
    run = subprocess.run(["/bin/sh", str(script), "check"], cwd=tmp_path,
                         env=env, capture_output=True, text=True)
    assert run.returncode == 0 and "通过：check" in run.stdout, run.stdout + run.stderr
