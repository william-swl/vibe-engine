from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from conftest import Repo

from vibe_engine import baseline, detect, doctor, init_wizard
from vibe_engine.cli import main
from vibe_engine.config import BASELINE_NAME, ConfigError, load_config
from vibe_engine.guard import run_guard
from vibe_engine.runner import run_check, run_files

CONFIG = '[tsc]\nenabled = true\n'
BAD = 'const count: number = "wrong";'
GOOD = 'const count: number = 1;'
COMPILER = """
import sys
from pathlib import Path

if sys.argv[1:] == ["--version"]:
    print("Version 5.9.3")
    raise SystemExit(0)

assert sys.argv[1:5] == ["--noEmit", "--pretty", "false", "-p"]
assert Path(sys.argv[5]).is_file()
assert sys.argv[6:9] == ["--incremental", "true", "--tsBuildInfoFile"]
cache = Path(sys.argv[9])
assert not cache.is_relative_to(Path.cwd())
cache.write_text("build info")
exit_code = 0
for path in sorted(Path("src").glob("*.ts")):
    for line, value in enumerate(path.read_text().splitlines(), 1):
        if 'number = "' in value:
            print(f"{path.resolve()}({line},7): error TS2322: Wrong type")
            print("  More diagnostic detail")
            exit_code = 2
raise SystemExit(exit_code)
"""


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def stub(repo: Repo, body: str = COMPILER) -> Path:
    path = repo.write("node_modules/.bin/tsc", f"#!{sys.executable}\n" + body)
    path.chmod(0o755)
    repo.write("tsconfig.json", '{}\n')
    repo.write(".gitignore", "/node_modules/\n")
    return path


@pytest.mark.parametrize("invalid", [
    'command = "tsc"', 'command = []', 'command = [""]', 'project = "/tsconfig.json"',
    'project = "../tsconfig.json"', 'gates = []', 'gates = ["edit"]', 'timeout = true', 'timeout = 0',
])
def test_tsc_rejects_invalid_config(repo: Repo, invalid: str) -> None:
    repo.configure(CONFIG + invalid)
    with pytest.raises(ConfigError, match=r"\[tsc\]"):
        load_config(repo.root)


def test_tsc_baseline_survives_moving_a_line_and_records_the_version(repo: Repo) -> None:
    repo.configure()
    stub(repo)
    path = repo.write("src/old.ts", BAD + "\n")
    assert cli(repo, "baseline") == 0
    repo.commit_all()
    repo.configure(CONFIG)
    assert cli(repo, "baseline", "--rule", "tsc:") == 0
    ledger = repo.root / BASELINE_NAME
    assert baseline.recorded_tools(ledger.read_text())["tsc"] == "5.9.3"
    assert run_guard(repo.root, "HEAD")[0]
    path.write_text("\n\n  " + BAD + "\n")
    config = load_config(repo.root)
    allowed = run_check(config, "ci")
    assert allowed.ok and [(item.path, item.line, item.fingerprint) for item in allowed.violations] == [("src/old.ts", 3, BAD)]
    repo.write("src/new.ts", BAD + "\n")
    assert run_check(config, "hook", only={"src/old.ts"}).ok
    assert [item.path for item in run_check(config, "hook", only={"src/new.ts"}).new] == ["src/new.ts"]
    assert [item.path for item in run_check(config, "ci").new] == ["src/new.ts"]
    assert run_files(config, {"src/new.ts"}).ok
    assert not list(repo.root.rglob("*.tsbuildinfo"))


def test_tsc_uses_the_staged_project_sources_and_local_compiler(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(CONFIG + 'project = "configs/app.json"\n')
    stub(repo)
    repo.write("configs/app.json", '{}\n')
    repo.write("src/a.ts", GOOD + "\n")
    repo.commit_all()
    repo.write("src/a.ts", BAD + "\n")
    repo.git("add", "src/a.ts")
    repo.write("src/a.ts", GOOD + "\n")
    (repo.root / "configs/app.json").unlink()
    assert cli(repo, "check", "--gate", "commit", "--format", "json") == 1
    result = json.loads(capsys.readouterr().out)
    assert [(item["rule"], item["path"], item["status"]) for item in result["violations"]] == [
        ("tsc:TS2322", "src/a.ts", "new"),
    ]
    assert not result["summary"]["errors"]
    assert not list(repo.root.rglob("*.tsbuildinfo"))


def test_tsc_ignores_external_diagnostics_and_handles_no_line(repo: Repo) -> None:
    repo.configure(CONFIG)
    stub(repo, '''
print("../external.ts(1,2): error TS2322: Outside")
print("node_modules/dep/index.d.ts(1,1): error TS2322: Dependency")
print("src/with spaces.ts: error TS1000: No position")
raise SystemExit(2)
''')
    repo.write("src/with spaces.ts", GOOD + "\n")
    repo.write("node_modules/dep/index.d.ts", GOOD + "\n")
    result = run_check(load_config(repo.root), "ci")
    assert not result.errors
    assert [(item.path, item.line, item.rule) for item in result.new] == [("src/with spaces.ts", 1, "tsc:TS1000")]


@pytest.mark.parametrize(("body", "error"), [
    ("raise SystemExit(2)", "没有诊断输出"),
    ("print('error TS18003: No inputs'); raise SystemExit(2)", "项目或编译器错误"),
    ("import time\ntime.sleep(3)", "超过 1 秒"),
])
def test_tsc_runtime_failures_do_not_rewrite_baseline(repo: Repo, body: str, error: str) -> None:
    repo.configure(CONFIG + "timeout = 1\n")
    stub(repo)
    repo.write("src/a.ts", BAD + "\n")
    assert cli(repo, "baseline", "--rule", "tsc:") == 0
    ledger = repo.root / BASELINE_NAME
    before = ledger.read_bytes()
    stub(repo, body)
    result = run_check(load_config(repo.root))
    assert not result.ok and error in result.errors[0]
    assert ledger.read_bytes() == before


def test_missing_tsc_error_and_skipped_gates(repo: Repo) -> None:
    repo.configure(CONFIG + 'command = ["vibe-missing-test-compiler"]\ngates = ["ci"]\n')
    config = load_config(repo.root)
    assert run_check(config, "commit").ok
    assert "无法运行" in run_check(config, "ci").errors[0]
    assert any(tool["name"] == "tsc" and tool["status"] == "missing" for tool in doctor.tool_checks(config, {}))


def test_guard_flags_tsc_loosening_and_tsconfig_changes(repo: Repo) -> None:
    repo.configure(CONFIG)
    stub(repo)
    repo.write("src/a.ts", BAD + "\n")
    assert cli(repo, "baseline", "--rule", "tsc:") == 0
    repo.commit_all()
    for options, expected in (
        ("enabled = false", ["tsc.enabled off"]),
        ('enabled = true\ngates = ["ci"]\nproject = "app.json"\ncommand = ["other-tsc"]\ntimeout = 30',
         ["tsc.gates reduced", "tsc.project changed project", "tsc.command changed command", "tsc.timeout reduced"]),
    ):
        repo.configure("[tsc]\n" + options + "\n")
        repo.write("tsconfig.json", '{"compilerOptions": {"strict": false}}\n')
        ok, lines = run_guard(repo.root, "HEAD")
        assert not ok
        assert all(item in "\n".join(lines) for item in [*expected, "工具配置 tsconfig.json"])


def test_init_prefers_native_tsc_and_does_not_probe_typecheck_script(
    repo: Repo, capsys: pytest.CaptureFixture[str],
) -> None:
    stub(repo)
    repo.write("src/a.ts", BAD + "\n")
    repo.write("package.json", '{"scripts":{"typecheck":"touch executed && exit 1"}}')
    assert cli(repo, "init", "--yes") == 0
    config = load_config(repo.root)
    assert config.tsc.enabled and not config.commands
    assert not (repo.root / "executed").exists()
    assert "原生 [tsc]" in capsys.readouterr().out
    assert baseline.recorded_tools((repo.root / BASELINE_NAME).read_text())["tsc"] == "5.9.3"


def test_solution_config_requires_an_explicit_source_project(repo: Repo) -> None:
    repo.configure(CONFIG)
    stub(repo)
    repo.write("tsconfig.json", '{"files": [], "references": [{"path": "./app"}]}\n')
    result = run_check(load_config(repo.root), "ci")
    assert "只列出了引用" in result.errors[0]


def test_existing_custom_typecheck_blocks_automatic_native_enrollment(repo: Repo) -> None:
    stub(repo)
    repo.write("src/a.ts", BAD + "\n")
    repo.configure('[[command]]\nname = "web-types"\nrun = "npm run typecheck"\n')
    config = load_config(repo.root)
    assert detect.has_custom_typecheck(config)
    pages = init_wizard.pages(config, {}, True, False)
    choice = next(option for _, options in pages for option in options if option.key == "tsc")
    assert choice.locked and not choice.recommended


def test_doctor_reports_changed_tsc_version(repo: Repo) -> None:
    stub(repo)
    repo.configure(CONFIG)
    baseline.save(repo.root, baseline.count([]), tsc_version="5.0.0")
    warnings = doctor.diagnose(load_config(repo.root))["warnings"]
    assert any("5.0.0" in warning and "5.9.3" in warning and "baseline --rule tsc:" in warning for warning in warnings)
