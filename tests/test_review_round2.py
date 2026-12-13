from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import GIT_IDENTITY, NO_RUFF, Repo

from vibe_engine import evidence, fixing, hook, loosening, scaffold, webreport
from vibe_engine.cli import main
from vibe_engine.config import load_config, parse_config
from vibe_engine.guard import run_guard
from vibe_engine.runner import run_check

RUFF_FIXES = "[tool.ruff]\nfix = true\nunsafe-fixes = true\n"
UNUSED = "import os\nx = 1\n"


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def test_checking_never_rewrites_source_even_when_the_repo_turns_ruff_fix_on(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure("")
    repo.write("pyproject.toml", RUFF_FIXES)
    repo.write("a.py", UNUSED)
    for gate in ("ci", "commit", "hook", None):
        result = run_check(load_config(repo.root), gate, with_commands=False)
        assert [violation.rule for violation in result.violations] == ["ruff:F401"], gate
        assert (repo.root / "a.py").read_text(encoding="utf-8") == UNUSED, gate
    assert cli(repo, "check", "--gate", "ci") == 1
    _, data = webreport.build(load_config(repo.root))
    assert data["summary"]["total"] == 1
    assert (repo.root / "a.py").read_text(encoding="utf-8") == UNUSED


def commit(repo: Repo, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", *args],
        cwd=repo.root,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_IDENTITY},
        check=False,
    )


def hooked_repo(repo: Repo, config: str = "[rules]\ncomment_ban = true\n" + NO_RUFF) -> None:
    repo.configure(config)
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()
    hook_file = repo.root / ".git/hooks/pre-commit"
    hook_file.write_text(f"#!/bin/sh\nexec {sys.executable} -m vibe_engine.cli check --gate commit\n", encoding="utf-8")
    hook_file.chmod(0o755)


def test_the_commit_gate_checks_what_is_staged_not_the_working_tree(repo: Repo) -> None:
    hooked_repo(repo)
    repo.write("a.py", "x = 1  # staged violation\n")
    repo.git("add", "a.py")
    repo.write("a.py", "x = 1\n")
    finished = commit(repo, "-m", "sneaky")
    assert finished.returncode != 0, finished.stdout + finished.stderr
    assert "engine:comment-ban" in finished.stdout + finished.stderr
    assert "sneaky" not in repo.git("log", "--format=%s")


def test_the_commit_gate_ignores_unstaged_violations(repo: Repo) -> None:
    hooked_repo(repo)
    repo.write("b.py", "y = 2\n")
    repo.git("add", "b.py")
    repo.write("a.py", "x = 1  # not staged\n")
    finished = commit(repo, "-m", "clean part")
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert repo.git("show", "HEAD:b.py") == "y = 2"


def test_the_commit_gate_sees_commit_dash_a_and_path_commits(repo: Repo) -> None:
    hooked_repo(repo)
    repo.write("a.py", "x = 1  # all\n")
    assert commit(repo, "-am", "all").returncode != 0
    assert commit(repo, "a.py", "-m", "by path").returncode != 0
    repo.write("a.py", "x = 2\n")
    assert commit(repo, "-am", "fine").returncode == 0


def test_init_does_not_disable_existing_git_hooks(repo: Repo) -> None:
    repo.git("init", "-q", "-b", "main")
    existing = repo.root / ".git/hooks/pre-push"
    existing.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    existing.chmod(0o755)
    lines = scaffold.init(repo.root)
    assert repo.git("config", "--default", "", "--get", "core.hooksPath") == ""
    installed = repo.root / ".git/hooks/pre-commit"
    assert "vibe-engine check --gate commit" in installed.read_text(encoding="utf-8") and os.access(installed, os.X_OK)
    assert any("没有改 core.hooksPath" in line for line in lines)
    assert not any("已加入" in line or "创建 .git" in line for line in scaffold.init(repo.root) if "提交关卡" in line and "pre-commit" in line and "创建" in line)


def test_init_leaves_an_existing_pre_commit_hook_alone_and_says_how_to_add_the_check(repo: Repo) -> None:
    repo.git("init", "-q", "-b", "main")
    existing = repo.root / ".git/hooks/pre-commit"
    existing.write_text("#!/bin/sh\nnpm run lint\n", encoding="utf-8")
    existing.chmod(0o755)
    lines = scaffold.init(repo.root)
    assert existing.read_text(encoding="utf-8") == "#!/bin/sh\nnpm run lint\n"
    assert repo.git("config", "--default", "", "--get", "core.hooksPath") == ""
    assert any("请手动加一行" in line for line in lines)


def test_init_still_uses_githooks_when_no_hook_is_active(repo: Repo) -> None:
    repo.git("init", "-q", "-b", "main")
    scaffold.init(repo.root)
    assert repo.git("config", "--get", "core.hooksPath") == ".githooks"


def test_fix_commands_keep_the_selected_files_and_quote_every_name() -> None:
    many = [f"scripts/s{index}.sh" for index in range(40)] + ["scripts/odd name;rm -rf x.sh", "scripts/it's.sh"]
    command = fixing.auto_fix_command("shellcheck:SC2086", many)
    assert "git ls-files" not in command and "xargs" not in command
    assert "'scripts/odd name;rm -rf x.sh'" in command and "'scripts/it'\"'\"'s.sh'" in command
    assert all(name in command for name in many[:40])
    python = [f"pkg/m{index}.py" for index in range(40)]
    ruff = fixing.auto_fix_command("ruff:F401", python)
    assert ruff.endswith(" ".join(sorted(python))) and " -- " in ruff and not ruff.endswith(" .")


def test_the_report_page_never_suggests_a_repo_wide_fix_command() -> None:
    page = webreport.TEMPLATE.read_text(encoding="utf-8")
    assert "git ls-files" not in page and "xargs" not in page


SHARED = '[[banned]]\napi = "os.system"\nwhy = "shell"\ninstead = "subprocess"\n'


def shared_repo(repo: Repo) -> None:
    repo.write("rules/shared.toml", SHARED)
    repo.configure('extends = ["rules/shared.toml"]\n' + NO_RUFF)
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()


def test_guard_sees_a_rule_removed_from_a_shared_file(repo: Repo) -> None:
    shared_repo(repo)
    repo.git("checkout", "-q", "-b", "feature")
    repo.write("rules/shared.toml", "")
    repo.commit_all("drop shared rule")
    ok, lines = run_guard(repo.root, "main")
    assert not ok and any("banned:os.system removed" in line for line in lines)


def test_guard_sees_a_shared_file_being_unlinked_from_the_config(repo: Repo) -> None:
    shared_repo(repo)
    repo.git("checkout", "-q", "-b", "feature")
    repo.configure(NO_RUFF)
    repo.git("rm", "-q", "rules/shared.toml")
    repo.commit_all("unlink")
    ok, lines = run_guard(repo.root, "main")
    assert not ok and any("banned:os.system removed" in line for line in lines)


def test_stop_hook_sees_a_shared_rule_weakened_during_the_turn(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    shared_repo(repo)
    start = json.dumps({"cwd": str(repo.root), "session_id": "sh", "hook_event_name": "UserPromptSubmit"})
    hook.prompt(start)
    repo.write("rules/shared.toml", "")
    assert hook.stop(start.replace("UserPromptSubmit", "Stop")) == hook.BLOCK
    assert "banned:os.system removed" in capsys.readouterr().err


VERIFIED = '[[command]]\nname = "flow"\nrun = "true"\ngates = ["commit"]\nfiles = ["src/*"]\nverify = true\n'


def differences(old: str, new: str) -> list[str]:
    return loosening.diff(parse_config(old, Path(".")), parse_config(new, Path(".")))


def test_turning_verification_off_is_loosening() -> None:
    assert differences(VERIFIED, VERIFIED.replace("verify = true", "verify = false")) == ["command:flow disabled verify"]
    assert differences(VERIFIED.replace("verify = true", "verify = false"), VERIFIED) == []


def test_narrowing_the_files_of_a_verified_command_is_loosening_even_outside_the_hook_gate() -> None:
    assert differences(VERIFIED, VERIFIED.replace('files = ["src/*"]', 'files = ["src/a.py"]')) == ["command:flow restricted files"]


def test_verification_records_follow_content_for_large_files(repo: Repo) -> None:
    repo.configure(NO_RUFF + '[[command]]\nname = "big"\nrun = "true"\ngates = ["commit"]\nfiles = ["data.bin"]\nverify = true\n')
    target = repo.root / "data.bin"
    target.write_bytes(b"a" * (5 * 1024 * 1024))
    assert cli(repo, "verify", "big") == 0
    config = load_config(repo.root)
    command = config.commands[0]
    stamp = target.stat()
    os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 5_000_000_000))
    assert evidence.is_fresh(config, command)
    target.write_bytes(b"b" * (5 * 1024 * 1024))
    os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert not evidence.is_fresh(config, command)


def test_the_commit_gate_does_not_rewrite_the_baseline_from_a_staged_snapshot(repo: Repo) -> None:
    hooked_repo(repo)
    repo.write("a.py", "x = 1  # debt\n")
    main(["baseline", "--root", str(repo.root), "--reset"])
    repo.commit_all("debt")
    before = (repo.root / ".engine/baseline.json").read_text(encoding="utf-8")
    repo.write("b.py", "y = 1\n")
    repo.git("add", "b.py")
    repo.write("a.py", "x = 1\n")
    assert commit(repo, "-m", "partial").returncode == 0
    assert (repo.root / ".engine/baseline.json").read_text(encoding="utf-8") == before


def test_the_commit_gate_uses_the_staged_config(repo: Repo) -> None:
    hooked_repo(repo)
    repo.write("a.py", "x = 1  # now a comment\n")
    repo.git("add", "a.py")
    repo.configure(NO_RUFF + "[rules]\ncomment_ban = false\n")
    assert commit(repo, "-m", "config edit is not staged").returncode != 0


def test_the_commit_gate_runs_commands_against_the_staged_content(repo: Repo) -> None:
    hooked_repo(repo, NO_RUFF + '[[command]]\nname = "marker"\nrun = "test ! -f marker.txt"\ngates = ["commit"]\n')
    repo.write("marker.txt", "x\n")
    repo.git("add", "marker.txt")
    repo.write("b.py", "y = 1\n")
    repo.git("add", "b.py")
    (repo.root / "marker.txt").unlink()
    finished = commit(repo, "-m", "staged marker")
    assert finished.returncode != 0 and "命令 marker 失败" in finished.stdout + finished.stderr
    repo.git("rm", "-q", "--cached", "marker.txt")
    assert commit(repo, "-m", "without marker").returncode == 0


def test_commands_that_need_ignored_tooling_still_find_it_in_the_snapshot(repo: Repo) -> None:
    hooked_repo(repo, NO_RUFF + '[[command]]\nname = "tool"\nrun = "test -f .tools/ready"\ngates = ["commit"]\n')
    repo.write(".gitignore", ".tools/\n")
    repo.write(".tools/ready", "1\n")
    repo.git("add", ".gitignore")
    repo.write("scratch.py", "z = 1\n")
    assert commit(repo, "-m", "uses ignored tooling").returncode == 0


def test_untracked_files_do_not_take_part_in_the_commit_gate(repo: Repo) -> None:
    hooked_repo(repo)
    repo.write("notes_for_later.py", "x = 1  # stray comment in an untracked file\n")
    repo.write("b.py", "y = 1\n")
    repo.git("add", "b.py")
    finished = commit(repo, "-m", "tracked only")
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert "notes_for_later" not in finished.stdout + finished.stderr


def test_a_clean_tree_is_checked_in_place(repo: Repo) -> None:
    from vibe_engine import staged

    hooked_repo(repo)
    assert not staged.needs_snapshot(repo.root)
    repo.write("new.py", "x = 1\n")
    assert staged.needs_snapshot(repo.root)


def test_the_page_gets_its_fix_command_template_from_the_python_side(repo: Repo) -> None:
    from vibe_engine import export, fixing

    repo.configure("")
    repo.write("a.py", "import os\n")
    config = load_config(repo.root)
    data = export.build(config, run_check(config, "ci", with_commands=False))
    assert data["rules"]["ruff:F401"]["fix_template"] == fixing.auto_fix_template("ruff:F401")
    assert "{files}" in data["rules"]["ruff:F401"]["fix_template"]
    page = webreport.TEMPLATE.read_text(encoding="utf-8")
    assert "ruff check --fix" not in page and "shellcheck -f diff" not in page


def test_guard_sees_a_rule_removed_from_a_shared_file_outside_the_repo(
    repo: Repo,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    outside = tmp_path_factory.mktemp("elsewhere") / "shared.toml"
    outside.write_text(SHARED, encoding="utf-8")
    repo.configure(f'extends = ["{outside}"]\n' + NO_RUFF)
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()
    assert json.loads((repo.root / ".engine/baseline.json").read_text(encoding="utf-8"))["shared_rules"] == {str(outside): ["banned:os.system"]}
    repo.git("checkout", "-q", "-b", "feature")
    outside.write_text("", encoding="utf-8")
    cli(repo, "baseline", "--reset")
    repo.commit_all("shared rule gone")
    ok, lines = run_guard(repo.root, "main")
    assert not ok and any("banned:os.system removed" in line for line in lines)


def test_a_shared_rule_copied_into_the_local_config_is_not_a_removal(repo: Repo) -> None:
    shared_repo(repo)
    repo.git("checkout", "-q", "-b", "feature")
    repo.configure(NO_RUFF + SHARED)
    repo.git("rm", "-q", "rules/shared.toml")
    repo.commit_all("inline")
    assert run_guard(repo.root, "main")[0]


def test_a_slow_snapshot_export_is_reported_with_its_duration(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from vibe_engine import staged

    hooked_repo(repo)
    repo.write("b.py", "y = 1\n")
    repo.git("add", "b.py")
    repo.write("a.py", "x = 2\n")
    monkeypatch.setattr(staged, "SLOW_EXPORT_SECONDS", 0.0)
    assert cli(repo, "check", "--gate", "commit") == 0
    assert "导出暂存区用了" in capsys.readouterr().out
    monkeypatch.setattr(staged, "SLOW_EXPORT_SECONDS", 3600.0)
    assert cli(repo, "check", "--gate", "commit") == 0
    out = capsys.readouterr().out
    assert "提交关卡检查的是暂存区" in out and "导出暂存区用了" not in out



def test_touched_detects_retargeted_broken_symlinks(repo: Repo) -> None:
    from vibe_engine import touch

    repo.configure()
    repo.commit_all()
    link = repo.root / "link.txt"
    link.symlink_to("missing-first")
    touch.save(repo.root, "retarget")
    assert touch.touched(repo.root, "retarget") == set()
    link.unlink()
    link.symlink_to("missing-second")
    assert touch.touched(repo.root, "retarget") == {"link.txt"}


def test_touched_detects_a_commit_change_in_an_already_dirty_submodule(repo: Repo) -> None:
    from vibe_engine import touch

    source = Repo(repo.root.parent / f"{repo.root.name}-submodule-source")
    source.root.mkdir()
    source.write("file.txt", "first\n")
    source.commit_all()
    source.write("file.txt", "second\n")
    source.commit_all("second")
    repo.configure()
    repo.commit_all()
    repo.git("-c", "protocol.file.allow=always", "submodule", "add", str(source.root), "module")
    repo.commit_all("add submodule")
    module = Repo(repo.root / "module")
    module.write("scratch.txt", "untracked before checkout\n")
    touch.save(repo.root, "submodule")
    assert touch.touched(repo.root, "submodule") == set()
    module.git("checkout", "--detach", "HEAD^")
    assert touch.touched(repo.root, "submodule") == {"module"}
    touch.save(repo.root, "submodule")
    module.write("another.txt", "more untracked files\n")
    assert touch.touched(repo.root, "submodule") == {"module"}


def test_dirty_submodule_reedit_blocks_stop(repo: Repo) -> None:
    from vibe_engine import touch

    source = Repo(repo.root.parent / "source")
    source.write("file.txt", "base\n")
    source.commit_all()
    repo.configure(NO_RUFF + '[[command]]\nname="module"\nrun="grep -q good module/file.txt"\ngates=["hook"]\n')
    repo.commit_all()
    repo.git("-c", "protocol.file.allow=always", "submodule", "add", str(source.root), "module")
    repo.commit_all("module")
    module = Repo(repo.root / "module")
    module.write("file.txt", "good\n")
    touch.save(repo.root, "edit")
    assert touch.touched(repo.root, "edit") == set()
    module.write("file.txt", "oops\n")
    assert touch.touched(repo.root, "edit") == {"module"}
    assert hook.stop(json.dumps({"cwd": str(repo.root), "session_id": "edit"})) == hook.BLOCK
    module.write("new.txt", "a")
    touch.save(repo.root, "edit")
    extra = module.write("new.txt", "b")
    assert touch.touched(repo.root, "edit") == {"module"}
    touch.save(repo.root, "edit")
    extra.unlink()
    assert touch.touched(repo.root, "edit") == {"module"}


def test_one_unreadable_file_does_not_end_incremental_tracking(repo: Repo) -> None:
    from vibe_engine import touch

    repo.configure()
    repo.commit_all()
    locked = repo.root / "locked.txt"
    locked.write_text("secret\n", encoding="utf-8")
    locked.chmod(0)
    try:
        touch.save(repo.root, "unreadable")
        (repo.root / "later.txt").write_text("new\n", encoding="utf-8")
        assert touch.touched(repo.root, "unreadable") == {"later.txt"}
    finally:
        locked.chmod(0o644)
