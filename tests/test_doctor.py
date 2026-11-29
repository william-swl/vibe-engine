from __future__ import annotations

import pytest
from conftest import NO_RUFF

from vibe_engine import astgrep, doctor
from vibe_engine.cli import main
from vibe_engine.config import load_config
from vibe_engine.doctor import report


def test_report_counts_files_and_confirms_the_installed_tools(repo):
    repo.configure(NO_RUFF)
    repo.write("a.py", "x = 1\n")
    repo.write("run.sh", "echo a\n")
    repo.write("a.ts", "const a = 1;\n")
    repo.write("b.ts", "const b = 1;\n")
    lines, ok = report(load_config(repo.root))
    text = "\n".join(lines)
    assert ok and "python 1，shell 1，js 2" in text
    assert "ast-grep" in text and "shellcheck" in text and "环境完整" in text
    assert "基线：还没有" in text


def test_report_fails_only_for_tools_that_some_file_needs(repo, monkeypatch):
    repo.configure(NO_RUFF)
    repo.write("a.py", "x = 1\n")
    monkeypatch.setattr(astgrep, "find_tool", lambda name: None)
    monkeypatch.setattr(astgrep, "distribution_version", lambda name: None)
    assert report(load_config(repo.root))[1] is True
    repo.write("a.ts", "const a = 1;\n")
    lines, ok = report(load_config(repo.root))
    assert not ok and any("缺失" in line and "ast-grep" in line for line in lines)


def test_doctor_command_sets_the_exit_code(repo, capsys):
    repo.configure(NO_RUFF)
    repo.write("a.py", "x = 1\n")
    assert main(["doctor", "--root", str(repo.root)]) == 0
    assert "vibe-engine" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("script", "files", "suggested"),
    [
        ('exec .venv/bin/python -m pytest -q "$@"', '["src/*", "tests/*"]', False),
        ('exec python -m pytest -q "$@"', '[]', False),
        ('exec python -m pytest -q "$@"', '["tests/test_one.py"]', True),
        ('echo "python -m pytest"', '["tests/*"]', True),
    ],
)
def test_doctor_checks_whether_a_configured_wrapper_covers_pytest(repo, capsys, script, files, suggested):
    repo.write("tests/test_one.py", "def test_one(): pass\n")
    repo.write("tests/test_two.py", "def test_two(): pass\n")
    repo.write("scripts/run-tests.sh", f"#!/bin/sh\n{script}\n")
    repo.configure(NO_RUFF + f'[[command]]\nname = "tests"\nrun = "sh scripts/run-tests.sh"\nfiles = {files}\n')
    config = load_config(repo.root)

    lines, _ = report(config)
    health = doctor.health(config, {"python": 2}, [])
    assert any("vibe-engine commands" in line for line in lines) is suggested
    assert any("vibe-engine commands" in task for task in health["tasks"]) is suggested
    if not suggested:
        assert main(["commands", "--apply", "--root", str(repo.root)]) == 0
        assert "已配置：tests（sh scripts/run-tests.sh）" in capsys.readouterr().out
        assert load_config(repo.root).commands == config.commands


def test_doctor_warns_when_an_instead_points_at_a_missing_file(repo):
    repo.configure(
        NO_RUFF
        + '[[banned]]\napi = "time.sleep"\nwhy = "slow"\ninstead = "call wait_until in src/app/waiting.py"\n'
        + '[[guidance]]\nrule = "ruff:F401"\ninstead = "see docs/imports.md for the policy"\n'
    )
    repo.write("docs/imports.md", "x")
    found = doctor.missing_references(load_config(repo.root))
    assert found == ["banned:time.sleep 的“改用”写了 src/app/waiting.py，仓里没有这个文件"]


def test_doctor_reports_a_skill_copy_that_no_longer_matches_the_template(repo):
    from vibe_engine import agents, scaffold

    scaffold.init(repo.root, agents=agents.AGENTS)
    config = load_config(repo.root)
    assert doctor.stale_skills(config) == []
    stale = repo.root / agents.skill_path(agents.CODEX, "verify-feature")
    stale.write_text("old text\n", encoding="utf-8")
    assert [line.split(" ")[0] for line in doctor.stale_skills(config)] == [".agents/skills/verify-feature/SKILL.md"]
