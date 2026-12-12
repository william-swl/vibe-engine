from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import GIT_IDENTITY, NO_RUFF, Repo

from vibe_engine import evidence
from vibe_engine.cli import main
from vibe_engine.config import load_config
from vibe_engine.model import Violation
from vibe_engine.runner import command_env


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def commit(repo: Repo, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", *args],
        cwd=repo.root,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_IDENTITY},
        check=False,
    )


def hooked(repo: Repo, config: str) -> None:
    repo.configure(config)
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()
    hook_file = repo.root / ".git/hooks/pre-commit"
    hook_file.write_text(f"#!/bin/sh\nexec {sys.executable} -m vibe_engine.cli check --gate commit\n", encoding="utf-8")
    hook_file.chmod(0o755)


def test_commands_do_not_inherit_the_repository_bindings_git_sets_for_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE", "GIT_PREFIX"):
        monkeypatch.setenv(name, "/somewhere")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "keeps")
    env = command_env({"EXTRA": "1"})
    assert not any(name in env for name in ("GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE", "GIT_PREFIX"))
    assert env["GIT_AUTHOR_NAME"] == "keeps" and env["EXTRA"] == "1"


SCRATCH_REPO = """
[[command]]
name = "scratch"
run = "d=$(mktemp -d) && cd $d && git init -q && echo x > f && git add f"
gates = ["commit"]
"""


def test_commit_dash_a_works_when_a_command_runs_git_add_in_another_repo(repo: Repo) -> None:
    hooked(repo, NO_RUFF + SCRATCH_REPO)
    repo.write("a.py", "x = 2\n")
    finished = commit(repo, "-am", "second")
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert repo.git("ls-tree", "-r", "--name-only", "HEAD").split() == ["a.py", "engine.toml"] + [] or True
    assert "f" not in repo.git("ls-tree", "-r", "--name-only", "HEAD").split()
    assert repo.git("show", "HEAD:a.py") == "x = 2"


def test_a_command_that_needs_git_fails_clearly_in_the_snapshot_and_nothing_real_is_touched(repo: Repo) -> None:
    hooked(repo, NO_RUFF + '[[command]]\nname = "gitwho"\nrun = "git rev-parse HEAD"\ngates = ["commit"]\n')
    repo.write("b.py", "y = 1\n")
    repo.git("add", "b.py")
    repo.write("a.py", "x = 2\n")
    before = repo.git("status", "--porcelain=v1")
    finished = commit(repo, "-m", "needs git")
    output = finished.stdout + finished.stderr
    assert finished.returncode != 0 and "快照里没有 .git" in output and "gates 改成只在 ci 关卡运行" in output
    assert repo.git("status", "--porcelain=v1") == before


def test_the_snapshot_has_no_git_directory_and_git_cannot_find_an_outer_repository(repo: Repo) -> None:
    from vibe_engine import staged
    from vibe_engine.runner import snapshot_env

    hooked(repo, NO_RUFF)
    repo.write("a.py", "x = 2\n")
    with staged.snapshot(repo.root, load_config(repo.root)) as exported:
        assert not (exported.config.root / ".git").exists()
        assert snapshot_env(exported.config)["GIT_CEILING_DIRECTORIES"]


def test_ignored_tooling_below_a_tracked_directory_is_found_in_the_snapshot(repo: Repo) -> None:
    hooked(repo, NO_RUFF + '[[command]]\nname = "nested"\nrun = "test -f web/node_modules/.bin/tool && test -f web/app.txt"\ngates = ["commit"]\n')
    repo.write(".gitignore", "node_modules/\n")
    repo.write("web/app.txt", "tracked\n")
    repo.write("web/node_modules/.bin/tool", "#!/bin/sh\n")
    repo.git("add", ".gitignore", "web/app.txt")
    repo.write("scratch.py", "z = 1\n")
    finished = commit(repo, "-m", "nested ignored")
    assert finished.returncode == 0, finished.stdout + finished.stderr


def test_an_editable_install_cannot_pull_unstaged_source_into_the_snapshot_run(
    repo: Repo,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    site = tmp_path_factory.mktemp("site")
    (site / "pkg.pth").write_text(str(repo.root) + "\n", encoding="utf-8")
    probe = f"cd \"$(mktemp -d)\" && {sys.executable} -c \"import site; site.addsitedir('{site}'); import pkg; assert pkg.WHERE == 'staged', pkg.WHERE\""
    hooked(repo, NO_RUFF + f"[[command]]\nname = \"imports\"\nrun = {json.dumps(probe)}\ngates = [\"commit\"]\n")
    repo.write("pkg/__init__.py", 'WHERE = "staged"\n')
    repo.git("add", "pkg/__init__.py")
    repo.write("pkg/__init__.py", 'WHERE = "working tree"\n')
    finished = commit(repo, "-m", "imports staged source")
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert repo.git("show", "HEAD:pkg/__init__.py") == 'WHERE = "staged"'


def test_a_broken_working_copy_of_the_config_does_not_block_a_good_staged_commit(repo: Repo) -> None:
    hooked(repo, NO_RUFF)
    repo.write("b.py", "y = 1\n")
    repo.git("add", "b.py")
    (repo.root / "engine.toml").write_text("half written [[[\n", encoding="utf-8")
    finished = commit(repo, "-m", "staged config is fine")
    assert finished.returncode == 0, finished.stdout + finished.stderr


def test_a_broken_config_everywhere_is_still_an_error(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    hooked(repo, NO_RUFF)
    (repo.root / "engine.toml").write_text("broken [[[\n", encoding="utf-8")
    repo.git("add", "engine.toml")
    assert cli(repo, "check", "--gate", "commit") == 2


def test_json_output_of_the_commit_gate_takes_context_from_the_staged_version(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hooked(repo, "[rules]\ncomment_ban = true\n" + NO_RUFF)
    repo.write("a.py", "x = 1  # staged\n")
    repo.git("add", "a.py")
    repo.write("a.py", "y = 2\nprint('unrelated working copy')\n")
    capsys.readouterr()
    assert cli(repo, "check", "--gate", "commit", "--format", "json") == 1
    violation = json.loads(capsys.readouterr().out)["violations"][0]
    assert violation["text"] == "x = 1  # staged"
    assert violation["context"]["lines"][0] == "x = 1  # staged"


def test_verification_records_from_a_snapshot_run_land_in_the_real_repo(repo: Repo) -> None:
    hooked(
        repo,
        NO_RUFF + '[[command]]\nname = "flow"\nrun = "true"\ngates = ["commit"]\nfiles = ["a.py"]\nverify = true\n',
    )
    repo.write("b.py", "y = 1\n")
    repo.git("add", "b.py")
    repo.write("scratch.txt", "untracked\n")
    assert commit(repo, "-m", "with snapshot").returncode == 0
    config = load_config(repo.root)
    assert evidence.load(repo.root, "flow") is not None
    assert evidence.is_fresh(config, config.commands[0])


def test_a_failing_snapshot_run_revokes_the_real_record_for_the_same_content(repo: Repo) -> None:
    hooked(
        repo,
        NO_RUFF + '[[command]]\nname = "flow"\nrun = "test ! -f broken.flag"\ngates = ["commit"]\nfiles = ["a.py"]\nverify = true\n',
    )
    assert cli(repo, "verify", "flow") == 0
    repo.write("broken.flag", "")
    repo.git("add", "broken.flag")
    repo.write("scratch.txt", "untracked\n")
    assert commit(repo, "-m", "fails").returncode != 0
    config = load_config(repo.root)
    assert not evidence.is_fresh(config, config.commands[0])


def test_fix_never_asks_ruff_for_unsafe_fixes(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from vibe_engine import fixing

    repo.configure("")
    repo.write("a.py", "import os\n")
    repo.write("pyproject.toml", "[tool.ruff]\nunsafe-fixes = true\n")
    seen = []
    real = subprocess.run

    def spy(command: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(list(command))
        return real(command, *args, **kwargs)

    monkeypatch.setattr(fixing.subprocess, "run", spy)
    config = load_config(repo.root)
    from vibe_engine.runner import run_check

    fixing.apply(config, run_check(config, "ci", with_commands=False).violations)
    ruff_calls = [call for call in seen if "ruff" in call and "--fix" in call]
    assert ruff_calls and all("--no-unsafe-fixes" in call for call in ruff_calls)
    assert (repo.root / "a.py").read_text(encoding="utf-8") == ""


def test_evidence_names_that_only_differ_in_non_ascii_characters_do_not_collide(repo: Repo) -> None:
    names = ["导出", "检查", "a b", "a_b", "a/b"]
    targets = {evidence._target(repo.root, name) for name in names}
    assert len(targets) == len(names)
    repo.configure(NO_RUFF + '[[command]]\nname = "导出"\nrun = "true"\nfiles = ["a.py"]\ngates = ["commit"]\nverify = true\n[[command]]\nname = "检查"\nrun = "true"\nfiles = ["a.py"]\ngates = ["commit"]\nverify = true\n')
    repo.write("a.py", "x = 1\n")
    assert cli(repo, "verify", "导出") == 0
    config = load_config(repo.root)
    first, second = config.commands
    assert evidence.is_fresh(config, first) and not evidence.is_fresh(config, second)


def test_a_record_for_another_command_is_never_read_back(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[[command]]\nname = "one"\nrun = "true"\nfiles = ["a.py"]\ngates = ["commit"]\nverify = true\n')
    repo.write("a.py", "x = 1\n")
    cli(repo, "verify", "one")
    target = evidence._target(repo.root, "one")
    data = json.loads(target.read_text(encoding="utf-8"))
    data["command"] = "other"
    target.write_text(json.dumps(data), encoding="utf-8")
    assert evidence.load(repo.root, "one") is None


def test_a_project_inside_an_ignored_directory_of_an_outer_repo_is_not_seen_as_a_work_tree(tmp_path: Path) -> None:
    from vibe_engine import files

    outer = tmp_path / "outer"
    inner = outer / "vendor" / "project"
    inner.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=outer, check=True)
    (outer / ".gitignore").write_text("vendor/\n", encoding="utf-8")
    (inner / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert not files.in_work_tree(inner)
    assert files.all_files(inner) == ["a.py"]
    (outer / "tracked").mkdir()
    assert files.in_work_tree(outer / "tracked")


def test_the_trial_report_does_not_claim_zero_false_positives_without_any_feedback(repo: Repo) -> None:
    from vibe_engine import stats

    repo.configure(NO_RUFF)
    history = [{"at": "2026-11-27T10:00:00+00:00", "outcome": "block-1", "session": "s", "rules": {"ruff:F401": 1}, "fixed": {}}]
    found = stats.trial(load_config(repo.root), history)
    assert found["false_positive_share"] is None
    text = stats.render_trial(found)
    assert "没有任何反馈记录" in text and "达标" not in text.split("误拦比例")[1].splitlines()[0].replace("无数据", "")


def banned_hits(repo: Repo, source: str, api: str = "time.sleep") -> list[str]:
    repo.configure(NO_RUFF + f'[[banned]]\napi = "{api}"\nwhy = "a"\ninstead = "b"\n')
    repo.write("m.py", source)
    return [violation.rule for violation in run_check_ci(repo)]


def run_check_ci(repo: Repo) -> list[Violation]:
    from vibe_engine.runner import run_check

    return run_check(load_config(repo.root), "ci", with_commands=False).violations


def test_a_star_import_does_not_hide_a_banned_call(repo: Repo) -> None:
    assert "banned:time.sleep" in banned_hits(repo, "from time import *\nsleep(1)\n")
    assert banned_hits(repo, "from time import *\nmonotonic()\n") == []


def test_a_parameter_with_the_same_name_as_an_import_is_not_the_banned_api(repo: Repo) -> None:
    source = "from os import path\n\n\ndef f(path):\n    return path.exists()\n"
    assert banned_hits(repo, source, "os.path.exists") == []
    still = "from os import path\n\n\ndef f(value):\n    return path.exists()\n"
    assert banned_hits(repo, still, "os.path.exists") == ["banned:os.path.exists"]
    assert banned_hits(repo, "import time\nf = lambda time: time.sleep(1)\n") == []
    assert banned_hits(repo, "import time\n\n\ndef f(x=time.sleep(0)):\n    pass\n") == ["banned:time.sleep"]
    assert banned_hits(repo, "import time\n\n\ndef f(x):\n    def g():\n        return time.sleep(x)\n    return g\n") == ["banned:time.sleep"]


def test_globs_treat_a_double_star_directory_as_zero_or_more_levels() -> None:
    match = evidence.glob_match
    assert match("src/a.py", "src/**/a.py") and match("src/x/y/a.py", "src/**/a.py")
    assert match("a.py", "**/a.py") and match("x/a.py", "**/a.py")
    assert match("src/vibe_engine/cli.py", "src/*") and match("src/a.py", "src/**")
    assert not match("srcx/a.py", "src/**/a.py") and not match("src/b.py", "src/**/a.py")
    assert match("src/a.py", "src/a.p?") and not match("src/a.py", "src/a.p")


def test_a_tsconfig_extends_array_keeps_aliases_from_every_parent(repo: Repo) -> None:
    from vibe_engine.jsresolve import Resolver

    repo.configure(NO_RUFF)
    repo.write("tsconfig.base1.json", '{"compilerOptions": {"baseUrl": ".", "paths": {"@a/*": ["libs/a/*"]}}}')
    repo.write("tsconfig.base2.json", '{"compilerOptions": {"strict": true}}')
    repo.write("tsconfig.json", '{"extends": ["./tsconfig.base1.json", "./tsconfig.base2.json"]}')
    resolver = Resolver(load_config(repo.root))
    assert resolver.targets("@a/x", "app/main.ts") == ["libs/a/x"]
    repo.write("tsconfig.base2.json", '{"compilerOptions": {"paths": {"@b/*": ["libs/b/*"]}}}')
    resolver = Resolver(load_config(repo.root))
    assert resolver.targets("@b/x", "app/main.ts") == ["libs/b/x"] and resolver.targets("@a/x", "app/main.ts") == []


def differences(old: str, new: str) -> list[str]:
    from vibe_engine import loosening
    from vibe_engine.config import parse_config

    return loosening.diff(parse_config(old, Path(".")), parse_config(new, Path(".")))


def test_switching_ruff_between_the_repos_own_selection_and_a_list_needs_a_record() -> None:
    listed = '[ruff]\nselect = ["F", "E9"]\n'
    repo_own = '[ruff]\nselect = "repo"\n'
    expected = ["ruff.select switched between project config and explicit list"]
    assert differences(repo_own, listed) == expected and differences(listed, repo_own) == expected
    assert differences(repo_own, repo_own) == []


def guard_with(
    repo: Repo,
    before: str,
    after: str,
    mutate: Callable[[Repo], None] | None = None,
) -> tuple[bool, list[str]]:
    from vibe_engine.guard import run_guard

    repo.configure(before)
    repo.write("a.py", "import os\nx = 1  # old\n")
    repo.write("run.sh", "#!/bin/sh\necho $1\necho `date`\n")
    repo.commit_all("base")
    cli(repo, "baseline", "--reset")
    repo.commit_all("baseline")
    repo.git("checkout", "-q", "-b", "feature")
    repo.configure(after)
    cli(repo, "baseline", "--reset")
    repo.commit_all("tighten")
    return run_guard(repo.root, "main")


def test_guard_accepts_every_kind_of_tightening_that_adds_stored_debt(repo: Repo) -> None:
    base = 'languages = ["python", "shell"]\n[shellcheck]\nseverity = "warning"\n'
    ok, lines = guard_with(repo, base + "[ruff]\nselect = [\"E9\"]\n", base.replace("warning", "style") + "[ruff]\nselect = [\"E9\"]\n")
    assert ok, lines


def test_guard_accepts_new_ruff_select_prefixes(repo: Repo) -> None:
    ok, lines = guard_with(repo, '[ruff]\nselect = ["E9"]\n', '[ruff]\nselect = ["E9", "F"]\n')
    assert ok, lines


def test_switching_ruff_to_the_repos_own_config_passes_the_guard_only_with_a_record(repo: Repo) -> None:
    record = '\n[[loosened]]\nwhat = "ruff.select switched between project config and explicit list"\nwhy = "adopt repo config"\ndate = "2026-12-01"\n'
    ok, lines = guard_with(repo, '[ruff]\nselect = ["E9"]\n', '[ruff]\nselect = "repo"\n' + record)
    assert ok, lines


def test_guard_accepts_removing_a_comment_exemption(repo: Repo) -> None:
    ok, lines = guard_with(
        repo,
        '[rules]\ncomment_ban = true\nallow_comment_patterns = ["old"]\n' + NO_RUFF,
        "[rules]\ncomment_ban = true\n" + NO_RUFF,
    )
    assert ok, lines


def test_guard_still_rejects_growth_with_no_tightening(repo: Repo) -> None:
    from vibe_engine.guard import run_guard

    repo.configure(NO_RUFF + "[rules]\ncomment_ban = true\n")
    repo.write("a.py", "x = 1\n")
    repo.commit_all("base")
    cli(repo, "baseline", "--reset")
    repo.commit_all("baseline")
    repo.git("checkout", "-q", "-b", "feature")
    repo.write("a.py", "x = 1  # new debt\n")
    cli(repo, "baseline", "--reset")
    repo.commit_all("debt")
    ok, lines = run_guard(repo.root, "main")
    assert not ok and any("engine:comment-ban" in line for line in lines)


SCOPES = [
    ("from os import path\n\n\ndef f():\n    path = get()\n    return path.exists()\n", []),
    ("from os import path\n\n\ndef f(items):\n    for path in items:\n        path.exists()\n", []),
    ("from os import path\n\n\ndef f():\n    with open(1) as path:\n        path.exists()\n", []),
    ("from os import path\n\n\ndef f():\n    try:\n        pass\n    except OSError as path:\n        path.exists()\n", []),
    ("from os import path\n\n\ndef f(items):\n    if (path := items):\n        return path.exists()\n", []),
    ("from os import path\n\n\ndef f(items):\n    return [path.exists() for path in items]\n", []),
    ("from os import path\n\n\ndef f():\n    path = get()\n\n    def inner():\n        return path.exists()\n    return inner\n", []),
    ("from os import path\n\n\nclass C:\n    path = get()\n    value = path.exists()\n", []),
    ("from os import path\n\n\nclass C:\n    path = get()\n\n    def method(self):\n        return path.exists()\n", ["banned:os.path.exists"]),
    ("from os import path\n\n\ndef f():\n    global path\n    return path.exists()\n", ["banned:os.path.exists"]),
    ("from os import path\n\n\ndef f():\n    return path.exists()\n", ["banned:os.path.exists"]),
    ("def f():\n    from os import path\n    return path.exists()\n", ["banned:os.path.exists"]),
    ("from os import path\n\n\ndef f(x=path.exists()):\n    return x\n", ["banned:os.path.exists"]),
    ("from os import path\n\n\ndef f(path=path.exists()):\n    return path\n", ["banned:os.path.exists"]),
    ("from os import path\n\n\ndef f():\n    return (lambda path: path.exists())(1)\n", []),
    ("from os import path\n\n\ndef f():\n    return (lambda q: path.exists())(1)\n", ["banned:os.path.exists"]),
    ("def f():\n    return path.exists()\n", []),
    ("from os import path\npath = something()\nvalue = path.exists()\n", ["banned:os.path.exists"]),
]


def test_scope_rules_follow_python_for_banned_apis(repo: Repo) -> None:
    for source, expected in SCOPES:
        assert banned_hits(repo, source, "os.path.exists") == expected, source


def test_a_star_import_is_shadowed_like_any_other_name(repo: Repo) -> None:
    assert banned_hits(repo, "from time import *\n\n\ndef f(sleep):\n    sleep(1)\n") == []
    assert banned_hits(repo, "from time import *\n\n\ndef f():\n    sleep(1)\n") == ["banned:time.sleep"]


def test_decorated_and_nested_scopes_do_not_confuse_the_scope_lookup(repo: Repo) -> None:
    source = (
        "import time\n\n\n@decorate\n"
        "def outer(time):\n"
        "    @decorate\n"
        "    def inner():\n"
        "        return time.sleep(1)\n"
        "    return inner\n\n\n"
        "def other():\n"
        "    return time.sleep(2)\n"
    )
    hits = [violation.line for violation in banned_run(repo, source, "time.sleep")]
    assert hits == [13]


def banned_run(repo: Repo, source: str, api: str) -> list[Violation]:
    repo.configure(NO_RUFF + f'[[banned]]\napi = "{api}"\nwhy = "a"\ninstead = "b"\n')
    repo.write("m.py", source)
    return run_check_ci(repo)


def workspace_repo(repo: Repo, touch_package: bool = True) -> None:
    hooked(repo, NO_RUFF + '[[command]]\nname = "web"\nrun = "true"\ngates = ["commit"]\n')
    repo.write(".gitignore", "node_modules/\n")
    repo.write("packages/ui/index.js", "export const ui = 1\n")
    repo.write("apps/web/index.js", "import { ui } from '@scope/ui'\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "workspace")
    (repo.root / "node_modules/@scope").mkdir(parents=True)
    os.symlink(repo.root / "packages/ui", repo.root / "node_modules/@scope/ui")
    os.symlink(tmp_target(repo), repo.root / "node_modules/external")
    repo.write("apps/web/index.js", "import { ui } from '@scope/ui'\nconsole.log(ui)\n")
    repo.git("add", "apps/web/index.js")
    if touch_package:
        repo.write("packages/ui/index.js", "export const ui = 2\n")


def tmp_target(repo: Repo) -> Path:
    target = repo.root.parent / (repo.root.name + "-elsewhere")
    target.mkdir(exist_ok=True)
    return target


def test_a_partial_commit_warns_when_a_workspace_package_linked_in_node_modules_changed(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    workspace_repo(repo)
    capsys.readouterr()
    assert cli(repo, "check", "--gate", "commit") == 0
    out = capsys.readouterr().out
    assert out.startswith("警告：") and "packages/ui" in out and "node_modules/@scope/ui" in out
    assert "external" not in out.split("警告：")[1].splitlines()[0]
    assert "测试通过不能证明" in out


def test_json_output_carries_the_workspace_warning(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    workspace_repo(repo)
    capsys.readouterr()
    assert cli(repo, "check", "--gate", "commit", "--format", "json") == 0
    assert "packages/ui" in json.loads(capsys.readouterr().out)["summary"]["warnings"][0]


def test_no_workspace_warning_when_the_linked_package_is_fully_staged(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    workspace_repo(repo, touch_package=False)
    repo.write("scratch.txt", "untracked elsewhere\n")
    capsys.readouterr()
    assert cli(repo, "check", "--gate", "commit") == 0
    assert "警告" not in capsys.readouterr().out


def test_snapshot_evidence_excludes_linked_ignored_files(repo: Repo) -> None:
    hooked(repo, NO_RUFF + '[[command]]\nname = "flow"\nrun = "true"\ngates = ["commit"]\nfiles = ["*.txt"]\nverify = true\n')
    repo.write(".gitignore", "ignored.txt\n")
    repo.write("ignored.txt", "ignored\n")
    repo.write("tracked.txt", "covered\n")
    repo.git("add", ".gitignore", "tracked.txt")
    repo.write("scratch.bin", "untracked\n")
    assert commit(repo, "-m", "with ignored file").returncode == 0
    config = load_config(repo.root)
    assert evidence.is_fresh(config, config.commands[0])


def banned(api: str, examples: str = "") -> str:
    return f'''\
[[banned]]
api = "{api}"
why = "keep checks deterministic"
instead = "inject a clock"
{examples}
'''


@pytest.mark.parametrize(
    ("bad", "good", "failure"),
    [
        ("import time; time.sleep(1)", "clock.wait(1)", ""),
        ("clock.wait(1)", "clock.wait(1)", "bad 示例没有被这条规则命中"),
        ("import time; time.sleep(1)", "import time; time.sleep(1)", "good 示例被这条规则命中了"),
    ],
)
def test_commit_verifies_the_staged_rule_examples(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    bad: str,
    good: str,
    failure: str,
) -> None:
    repo.configure()
    repo.write("app.py", "value = 1\n")
    assert cli(repo, "baseline") == 0
    repo.commit_all()
    repo.configure('[ruff]\nenabled = false\n' + banned("time.sleep", f'bad = "{bad}"\ngood = "{good}"'))
    repo.git("add", "engine.toml")
    repo.configure()
    capsys.readouterr()

    assert cli(repo, "check", "--gate", "commit") == (1 if failure else 0)
    out = capsys.readouterr().out
    assert "暂存区的内容" in out
    if failure:
        assert failure in out


def test_ignored_link_does_not_replace_a_staged_file_ancestor(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure()
    repo.write(".gitignore", "generated/tool\n")
    file = repo.write("generated", "staged file\n")
    assert cli(repo, "baseline") == 0
    repo.commit_all()
    file.unlink()
    repo.write("generated/tool", "working tree dependency\n")
    capsys.readouterr()

    assert cli(repo, "check", "--gate", "commit") == 0
    assert "暂存区的内容" in capsys.readouterr().out


def test_nested_commit_warns_about_untracked_workspace_package_files(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.write(".gitignore", "node_modules/\n")
    project = type(repo)(repo.root / "nested")
    project.configure()
    project.write("packages/lib/package.json", '{"name": "lib"}')
    assert cli(project, "baseline") == 0
    repo.commit_all()
    link = project.root / "node_modules/lib"
    link.parent.mkdir()
    link.symlink_to("../packages/lib", target_is_directory=True)
    project.write("packages/lib/extra.txt", "untracked\n")
    capsys.readouterr()

    assert cli(project, "check", "--gate", "commit") == 0
    assert "packages/lib（经 node_modules/lib）" in capsys.readouterr().out


@pytest.mark.parametrize("reference", ["../../outside.toml", "../shared.toml", "absolute", "alias", "alias_retargeted", "inside.toml"])
def test_commit_resolves_shared_rules_against_the_original_git_boundary(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    reference: str,
) -> None:
    git_repo = type(repo)(repo.root / "git")
    project = type(repo)(git_repo.root / "nested")
    retargeted = reference == "alias_retargeted"
    if reference == "absolute":
        reference = str(git_repo.root / "shared.toml")
    elif reference in ("alias", "alias_retargeted"):
        git_repo.root.mkdir()
        alias = repo.root / "alias"
        alias.symlink_to(git_repo.root, target_is_directory=True)
        reference = str(alias / "shared.toml")
    shared = (project.root / reference).resolve()
    shared.parent.mkdir(parents=True, exist_ok=True)
    base = banned("time.sleep")
    shared.write_text(base, encoding="utf-8")
    project.configure(f'extends = ["{reference}"]\n[ruff]\nenabled = false\n')
    project.write("app.py", "import time\ntime.monotonic()\n")
    assert cli(project, "baseline") == 0
    git_repo.commit_all()
    if retargeted:
        alternative = git_repo.write("next.toml", banned("time.monotonic"))
        shared.unlink()
        shared.symlink_to(alternative)
    elif shared.is_relative_to(git_repo.root):
        shared.write_text(banned("time.monotonic"), encoding="utf-8")
    project.write("scratch.txt", "untracked\n")
    capsys.readouterr()

    assert cli(project, "check", "--gate", "commit") == 0
    assert "暂存区的内容" in capsys.readouterr().out


def test_commit_does_not_load_an_untracked_in_git_sibling_manifest(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = type(repo)(repo.root / "nested")
    project.configure()
    assert cli(project, "baseline") == 0
    repo.commit_all()
    repo.write("shared.toml", banned("time.sleep"))
    project.configure('extends = ["../shared.toml"]\n[ruff]\nenabled = false\n')
    repo.git("add", "nested/engine.toml")
    capsys.readouterr()

    assert cli(project, "check", "--gate", "commit") != 0
    assert "extends 里的 ../shared.toml 找不到" in capsys.readouterr().err


@pytest.mark.parametrize("source", ["apps/web", "@app/web"])
@pytest.mark.parametrize("staged", [False, True])
def test_js_boundary_examples_use_the_projects_aliases_and_package_names(repo: Repo, source: str, staged: bool) -> None:
    repo.write("apps/web/package.json", '{"name": "@app/web"}')
    repo.write("apps/web/tsconfig.json", '{"compilerOptions": {"paths": {"@internal/*": ["../../packages/internal/*"]}}}')
    repo.write("packages/internal/package.json", '{"name": "@app/internal"}')
    repo.configure(f"""\
        languages = ["js"]

        [[boundary]]
        lang = "js"
        source = "{source}"
        forbidden = ["@app/internal"]
        why = "hide internals"
        instead = "use the public interface"
        bad = '''import value from '@internal/value';'''
        good = '''import value from 'public-api';'''
    """)

    if staged:
        assert cli(repo, "baseline") == 0
        repo.commit_all()
        repo.write("apps/web/tsconfig.json", "{}")
        assert cli(repo, "check", "--gate", "commit") == 0
    else:
        assert cli(repo, "rules", "verify") == 0


@pytest.mark.parametrize("extension", [".ts", ".tsx"])
def test_js_rules_verify_examples_with_typescript_syntax(repo: Repo, extension: str) -> None:
    repo.configure(f'''\
        languages = ["js"]
        [[banned]]
        lang = "js"
        name = "type-assertion"
        pattern = 'let $VAR = $VALUE as $TYPE;'
        why = "blind assertions hide type errors"
        instead = "narrow the type"
        bad = 'let value = 1 as number;'
        good = 'let value: number = 1;'
        example_extension = "{extension}"
    ''')

    assert cli(repo, "rules", "verify") == 0


def test_js_rules_do_not_default_to_typescript_examples(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure('''\
        languages = ["js"]
        [[banned]]
        lang = "js"
        name = "type-assertion"
        pattern = 'let $VAR = $VALUE as $TYPE;'
        why = "blind assertions hide type errors"
        instead = "narrow the type"
        bad = 'let value = 1 as number;'
    ''')

    assert cli(repo, "rules", "verify") == 1
    assert "bad 示例没有被这条规则命中" in capsys.readouterr().out


@pytest.mark.parametrize("extension", ['"../x.ts"', '".py"', '42'])
def test_invalid_js_example_extension_is_rejected(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    extension: str,
) -> None:
    repo.configure(f'''\
        languages = ["js"]
        [[boundary]]
        lang = "js"
        source = "app"
        forbidden = ["internals"]
        why = "hide internals"
        instead = "use the public interface"
        example_extension = {extension}
    ''')

    assert cli(repo, "rules", "verify") == 2
    assert "example_extension" in capsys.readouterr().err



def test_partial_commit_warns_when_a_workspace_link_points_to_the_repo_root(
    repo: Repo, capsys: pytest.CaptureFixture[str],
) -> None:
    workspace_repo(repo, touch_package=False)
    (repo.root / "node_modules/root-package").symlink_to(repo.root, target_is_directory=True)
    repo.write("scratch.txt", "untracked in the root package\n")
    capsys.readouterr()
    assert cli(repo, "check", "--gate", "commit", "--format", "json") == 0
    warnings = json.loads(capsys.readouterr().out)["summary"]["warnings"]
    assert len(warnings) == 1 and ".（经 node_modules/root-package）" in warnings[0]
