from __future__ import annotations

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import astgrep, doctor
from vibe_engine.cli import main
from vibe_engine.config import load_config
from vibe_engine.doctor import report


def test_report_counts_files_and_confirms_the_installed_tools(repo: Repo) -> None:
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
    sections = ["✅ 工具环境完整", "🛠 工具", "🪝 Agent 钩子 · 收工时自动检查", "📦 基线", "下一步"]
    assert [text.index(section) for section in sections] == sorted(text.index(section) for section in sections)
    assert any(line.split()[:2] == ["工具", "状态"] for line in lines)
    assert any(line.split()[:2] == ["shellcheck", "正常"] for line in lines)


def test_report_fails_only_for_tools_that_some_file_needs(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.configure(NO_RUFF)
    repo.write("a.py", "x = 1\n")
    monkeypatch.setattr(astgrep, "find_tool", lambda name: None)
    monkeypatch.setattr(astgrep, "distribution_version", lambda name: None)
    unused, ok = report(load_config(repo.root))
    assert ok and any(line.split()[:2] == ["ast-grep", "无需"] for line in unused)
    repo.write("a.ts", "const a = 1;\n")
    lines, ok = report(load_config(repo.root))
    assert not ok and any(line.split()[:2] == ["ast-grep", "缺失"] for line in lines)
    assert any(line.startswith("❌ 工具环境不完整") for line in lines)
    assert main(["doctor", "--root", str(repo.root)]) == 1


def test_doctor_separates_codex_review_and_config_warnings(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.configure(NO_RUFF + '[[guidance]]\nrule = "ruff:F401"\ninstead = "see docs/nope.md"\n')
    state = {"enabled": True, "project": "unknown", "hooks": [
        {"scope": "project", "event": "UserPromptSubmit", "status": "unreviewed"},
        {"scope": "user", "event": "Stop", "status": "trusted"},
    ]}
    monkeypatch.setattr(doctor.codex_status, "inspect", lambda root: state)
    monkeypatch.setattr(doctor.codex_status, "todo", lambda state: "先审查钩子")
    lines, ok = report(load_config(repo.root))
    assert ok
    review = lines.index("Codex 钩子审查")
    assert "项目信任：无法确认" in lines[review + 1]
    assert lines[review + 2].split() == ["范围", "事件", "审查状态"]
    assert lines[review + 3].split() == ["项目", "UserPromptSubmit", "未审查"]
    assert lines[review + 4].split() == ["用户", "Stop", "已信任"]
    assert "先审查钩子" in lines[review + 5]
    warning = lines.index("⚠️ 配置提醒")
    assert "docs/nope.md" in lines[warning + 1]
    assert warning > review


def test_doctor_inherits_codex_trust_from_the_nearest_configured_directory(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = repo.root.resolve()
    projects = {str(root.parent.parent): {"trust_level": "trusted"}}
    monkeypatch.setattr(doctor.codex_status, "_read_user_config", lambda: {"projects": projects})
    repo.configure(NO_RUFF)
    repo.write(".codex/hooks.json", '{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"vibe-engine hook stop"}]}]}}')
    config = load_config(repo.root)
    assert "项目信任：已信任" in "\n".join(report(config)[0])
    projects[str(root.parent)] = {"trust_level": "untrusted"}
    assert doctor.diagnose(config)["codex"]["project"] == "untrusted"
    projects[str(root)] = {"trust_level": "trusted"}
    assert doctor.diagnose(config)["codex"]["project"] == "trusted"


@pytest.mark.parametrize("recorded", [None, "1.2.0", "1.1.0"])
def test_doctor_warns_about_a_mypy_version_change_without_writing_the_baseline(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    recorded: str | None,
) -> None:
    import json

    repo.configure(NO_RUFF + '[mypy]\nenabled = true\n')
    repo.write("a.py", "x = 1\n")
    tools = {} if recorded is None else {"mypy": recorded}
    path = repo.write(".engine/baseline.json", json.dumps({"tools": tools, "entries": {}}))
    before = path.read_bytes()
    monkeypatch.setattr(doctor.mypy, "version", lambda config: "1.2.0")
    config = load_config(repo.root)
    diagnostics = doctor.diagnose(config)
    lines, ok = report(config, data=diagnostics)
    warnings = [warning for warning in diagnostics["warnings"] if "Mypy 版本已变化" in warning]
    assert ok and path.read_bytes() == before
    if recorded == "1.1.0":
        assert len(warnings) == 1 and warnings[0] in "\n".join(lines)
        assert "1.1.0" in warnings[0] and "1.2.0" in warnings[0] and "vibe-engine baseline --rule mypy:" in warnings[0]
        assert any(item["title"] == warnings[0] for item in diagnostics["items"])
    else:
        assert not warnings


def test_doctor_command_sets_the_exit_code(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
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
def test_doctor_checks_whether_a_configured_wrapper_covers_pytest(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    script: str,
    files: str,
    suggested: bool,
) -> None:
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


def test_doctor_warns_when_an_instead_points_at_a_missing_file(repo: Repo) -> None:
    repo.configure(
        NO_RUFF
        + '[[banned]]\napi = "time.sleep"\nwhy = "slow"\ninstead = "call wait_until in src/app/waiting.py"\n'
        + '[[guidance]]\nrule = "ruff:F401"\ninstead = "see docs/imports.md for the policy"\n'
    )
    repo.write("docs/imports.md", "x")
    found = doctor.missing_references(load_config(repo.root))
    assert found == ["banned:time.sleep 的“改用”写了 src/app/waiting.py，仓里没有这个文件"]


def test_doctor_reports_a_skill_copy_that_no_longer_matches_the_template(repo: Repo) -> None:
    from vibe_engine import agents, scaffold

    scaffold.init(repo.root, agents=agents.AGENTS)
    config = load_config(repo.root)
    assert doctor.stale_skills(config) == []
    stale = repo.root / agents.skill_path(agents.CODEX, "verify-feature")
    stale.write_text("old text\n", encoding="utf-8")
    assert [line.split(" ")[0] for line in doctor.stale_skills(config)] == [".agents/skills/verify-feature/SKILL.md"]


def test_doctor_exit_tracks_effective_commit_hook(repo: Repo) -> None:
    from vibe_engine.scaffold import GIT_HOOK

    repo.configure(NO_RUFF)
    repo.git("init", "-q")
    repo.write(".githooks/pre-commit", GIT_HOOK).chmod(0o755)
    assert main(["doctor", "--root", str(repo.root)]) == 1
    repo.git("config", "core.hooksPath", ".githooks")
    assert main(["doctor", "--root", str(repo.root)]) == 0


@pytest.mark.parametrize(("event", "guard", "status"), [
    ("workflow_dispatch", "run: vibe-engine guard --base origin/main", "unknown"),
    ("[push, pull_request]", "run: echo guard", "unknown"),
    ("pull_request", "if: false\n        run: vibe-engine guard --base origin/main", "unknown"),
    ("[pull_request]", "run: vibe-engine guard --base origin/main", "configured"),
])
def test_doctor_checks_pr_trigger_check_and_guard(repo: Repo, event: str, guard: str, status: str) -> None:
    repo.configure(NO_RUFF)
    repo.write(".github/workflows/check.yml", f"on: {event}\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n"
               f"      - run: vibe-engine check --gate ci\n      - {guard}\n")
    assert doctor.diagnose(load_config(repo.root))["gates"]["ci"]["status"] == status


def test_commit_gate_distinguishes_shared_hook_from_active_hook(repo: Repo) -> None:
    from vibe_engine.scaffold import GIT_HOOK

    repo.git("init", "-q")
    repo.write(".githooks/pre-commit", GIT_HOOK)
    (repo.root / ".githooks/pre-commit").chmod(0o755)
    inactive = doctor.commit_gate(repo.root)
    assert inactive["configured"] and not inactive["active"]
    assert inactive["command"] == "git config core.hooksPath .githooks"
    repo.git("config", "core.hooksPath", "custom")
    assert not doctor.commit_gate(repo.root)["active"]
    assert not doctor.commit_gate(repo.root)["command"]
    repo.git("config", "core.hooksPath", ".githooks")
    assert doctor.commit_gate(repo.root)["active"]
    (repo.root / ".githooks/pre-commit").chmod(0o644)
    assert not doctor.commit_gate(repo.root)["active"]


@pytest.mark.parametrize(("command", "active"), [
    ("exec sh scripts/vibe-engine.sh check --gate commit", True),
    ("python -m vibe_engine.cli check --gate=commit", True),
    ("# exec sh scripts/vibe-engine.sh check --gate commit", False),
    ("exec sh scripts/vibe-engine.sh check --gate ci", False),
    ("echo python -m vibe_engine.cli check --gate commit", False),
])
def test_commit_gate_recognizes_supported_entry_points(repo: Repo, command: str, active: bool) -> None:
    repo.git("init", "-q")
    path = repo.write(".git/hooks/pre-commit", "#!/bin/sh\n" + command + "\n")
    path.chmod(0o755)
    assert doctor.commit_gate(repo.root)["active"] is active


def test_commit_gate_detects_installed_pre_commit_framework(repo: Repo) -> None:
    from vibe_engine.scaffold import PRE_COMMIT_SNIPPET

    repo.git("init", "-q")
    repo.write(".pre-commit-config.yaml", "repos:\n" + PRE_COMMIT_SNIPPET + "\n")
    state = doctor.commit_gate(repo.root)
    assert state["configured"] and not state["active"] and not state["command"]
    hook = repo.root / ".git/hooks/pre-commit"
    hook.write_text('python -mpre_commit hook-impl --config=.pre-commit-config.yaml\n', encoding="utf-8")
    hook.chmod(0o755)
    assert doctor.commit_gate(repo.root)["active"]



def test_doctor_checks_local_references_alongside_web_urls(repo: Repo) -> None:
    repo.configure(
        NO_RUFF
        + '[[guidance]]\nrule = "ruff:F401"\n'
        + 'instead = "See `https://example.com/guide/start.md`, [the script](http://example.org/bin/run.sh), '
        + 'and `docs/local.md`."\n'
    )
    assert doctor.missing_references(load_config(repo.root)) == [
        "ruff:F401 的“改用”写了 docs/local.md，仓里没有这个文件",
    ]
