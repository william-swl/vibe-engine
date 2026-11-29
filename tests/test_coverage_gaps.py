from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import textwrap

import pytest
from conftest import NO_RUFF

from vibe_engine import events, fixing, rules_table, staged, stats, webreport
from vibe_engine.cli import main
from vibe_engine.config import load_config


def cli(repo, *args):
    return main([*args, "--root", str(repo.root)])


def test_the_rules_table_default_text_lists_builtin_and_declared_rules(repo, capsys):
    repo.configure(
        'languages = ["python", "shell"]\n[rules]\ncomment_ban = true\ndocstrings = "public"\n[ruff]\nselect = "repo"\n'
        + '[[banned]]\napi = "time.sleep"\nwhy = "slow"\ninstead = "wait"\n'
    )
    events.record(repo.root, {"outcome": "block-1", "session": "s", "rules": {"banned:time.sleep": 2, "ruff:F401": 1}, "fixed": {}})
    assert cli(repo, "rules") == 0
    out = capsys.readouterr().out
    for expected in ("engine:comment-ban", "engine:docstring-ban", "ruff:*", "shellcheck:*", "banned:time.sleep", "被拦 1", "来源 本仓"):
        assert expected in out
    rows = {row.rule: row for row in rules_table.build(load_config(repo.root))}
    assert rows["ruff:*"].blocked == 1 and rows["banned:time.sleep"].last_blocked


def test_the_event_log_is_trimmed_when_it_grows_and_skips_damaged_lines(repo, monkeypatch):
    monkeypatch.setattr(events, "MAX_BYTES", 2000)
    monkeypatch.setattr(events, "KEEP_LINES", 5)
    for index in range(100):
        events.record(repo.root, {"outcome": "pass", "session": f"s{index}", "note": "x" * 40})
    target = repo.root / events.EVENTS_NAME
    assert len(target.read_text(encoding="utf-8").splitlines()) <= 100 and len(events.load(repo.root)) <= 100
    target.write_text('{"outcome": "pass"}\nnot json\n[1, 2]\n{"outcome": "block-1"}\n', encoding="utf-8")
    assert [event["outcome"] for event in events.load(repo.root)] == ["pass", "block-1"]


def test_a_directory_that_is_not_a_git_repository_never_needs_a_snapshot(tmp_path):
    assert not staged.needs_snapshot(tmp_path)


def test_a_failed_export_stops_the_commit_check(repo, monkeypatch, capsys):
    repo.configure(NO_RUFF)
    repo.write("a.py", "x = 1\n")
    repo.commit_all()
    repo.write("a.py", "x = 2\n")
    real = staged.git

    def failing(root, *args):
        if args and args[0] == "checkout-index":
            return subprocess.CompletedProcess(args, 1, "", "boom")
        return real(root, *args)

    monkeypatch.setattr(staged, "git", failing)
    assert cli(repo, "check", "--gate", "commit") != 0
    assert "无法导出暂存区：boom" in capsys.readouterr().err


def test_the_snapshot_carries_a_baseline_that_is_not_staged_yet(repo):
    repo.configure(NO_RUFF)
    repo.write("a.py", "x = 1\n")
    repo.commit_all()
    cli(repo, "baseline")
    repo.write("a.py", "x = 2\n")
    with staged.snapshot(repo.root, load_config(repo.root)) as exported:
        assert exported.config is not None
        assert (exported.config.root / ".engine/baseline.json").is_file()
    assert not exported.config.root.exists()


def test_the_trial_report_counts_released_runs_per_week(repo):
    repo.configure(NO_RUFF)
    history = [
        {"at": f"2026-11-{day:02d}T10:00:00+00:00", "outcome": "released", "session": f"s{day}", "rules": {}, "fixed": {}}
        for day in (2, 3, 4, 20)
    ]
    found = stats.trial(load_config(repo.root), history)
    assert found["worst_week_releases"] == 3
    assert "不达标" in stats.render_trial(found).split("每周不超过 2 次")[1].splitlines()[0]
    assert stats._week("not a date") == "not a date"


def test_a_project_in_a_subdirectory_of_a_larger_repo_uses_the_staged_snapshot(repo):
    project = repo.root / "services" / "api"
    project.mkdir(parents=True)
    (project / "engine.toml").write_text("[rules]\ncomment_ban = true\n" + NO_RUFF, encoding="utf-8")
    (project / "a.py").write_text("x = 1\n", encoding="utf-8")
    (repo.root / "other.py").write_text("y = 1\n", encoding="utf-8")
    repo.commit_all()
    main(["baseline", "--root", str(project)])
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "baseline")
    (project / "a.py").write_text("x = 1  # staged violation\n", encoding="utf-8")
    repo.git("add", "services/api/a.py")
    (project / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert main(["check", "--gate", "commit", "--root", str(project)]) == 1
    (project / "a.py").write_text("x = 1\n", encoding="utf-8")
    repo.git("add", "services/api/a.py")
    assert main(["check", "--gate", "commit", "--root", str(project)]) == 0


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="没有 node，跳过页面脚本的测试")
def test_the_page_script_assembles_fix_commands_from_the_python_template(tmp_path):
    page = webreport.TEMPLATE.read_text(encoding="utf-8")
    start = page.index("function quote(")
    quote = page[start : page.index("\n", start)]
    begin = page.index("function ruleFiles(")
    helpers = page[begin : page.index("function buildTask")]
    script = tmp_path / "probe.js"
    template = fixing.auto_fix_template("shellcheck:SC2086")
    script.write_text(
        textwrap.dedent(
            f"""
            const R = {{"shellcheck:SC2086": {{fix_template: {json.dumps(template)}}}, "engine:comment-ban": {{fix_template: null}}}};
            {quote}
            {helpers}
            const items = [{{path: "a b.sh", fix: "safe"}}, {{path: "it's.sh", fix: "safe"}}, {{path: "x.sh", fix: "safe"}}, {{path: "x.sh", fix: "safe"}}, {{path: "z.sh", fix: null}}];
            process.stdout.write(JSON.stringify([autoFixCommand("shellcheck:SC2086", items), autoFixCommand("engine:comment-ban", items), autoFixCommand("shellcheck:SC2086", [{{path: "q.sh", fix: null}}])]));
            """
        ),
        encoding="utf-8",
    )
    finished = subprocess.run([NODE, str(script)], capture_output=True, text=True, check=True)
    command, none_template, none_safe = json.loads(finished.stdout)
    assert command.startswith("for f in 'a b.sh' 'it'\\''s.sh' x.sh;") and "z.sh" not in command
    assert "$&" not in command and none_template is None and none_safe is None


@pytest.mark.skipif(NODE is None, reason="没有 node，跳过页面脚本的测试")
def test_the_report_builds_a_scoped_docs_fix_command(repo):
    names = ["-option.md", "a b.md", "it's.md"]
    paths = json.dumps([*names, "unselected.md"])
    repo.configure(NO_RUFF + f'[docs]\nenabled = true\nabsolute = "ban"\npaths = {paths}\n')
    target = "[target](/target.md)\n"
    repo.write("target.md", "Target\n")
    for name in [*names, "unselected.md"]:
        repo.write(name, target)
    assert cli(repo, "report") == 0
    page = (repo.root / webreport.DEFAULT_OUTPUT).read_text(encoding="utf-8")
    data = page.partition('<script type="application/json" id="data">')[2].partition("</script>")[0]
    start = page.index("function quote(")
    quote = page[start : page.index("\n", start)]
    helpers = page[page.index("function ruleFiles(") : page.index("function buildTask")]
    script = f"""const D = {data};
const R = D.rules;
{quote}
{helpers}
const items = D.violations.filter((v) => {json.dumps(names)}.includes(v.path));
process.stdout.write(JSON.stringify(autoFixCommand("docs:absolute-link", [...items, items[0]])));
"""
    command = json.loads(subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True).stdout)
    expected = "vibe-engine fix --rule docs:absolute-link --path ./-option.md --path 'a b.md' --path 'it'\\''s.md'"
    assert command == expected
    assert shlex.split(fixing.auto_fix_command("docs:absolute-link", names)) == shlex.split(expected)
    assert cli(repo, *shlex.split(command)[1:]) == 1
    assert [(repo.root / name).read_text() for name in names] == ["[target](target.md)\n"] * len(names)
    assert (repo.root / "unselected.md").read_text() == target


@pytest.mark.skipif(NODE is None, reason="没有 node，跳过页面脚本的测试")
def test_the_report_filter_offers_other_only_when_observed(repo):
    repo.configure(NO_RUFF + '[docs]\nenabled = true\nabsolute = "ban"\n')
    repo.write("a.py", "x = 1  # comment\n")
    doc = repo.write("README.md", "[target](/target.md)\n")
    repo.write("target.md", "Target\n")

    def options():
        assert cli(repo, "report") == 0
        page = (repo.root / webreport.DEFAULT_OUTPUT).read_text(encoding="utf-8")
        data = page.partition('<script type="application/json" id="data">')[2].partition("</script>")[0]
        filters = page[page.index("function renderFilters(") : page.index("const TABS")]
        names = next(line for line in page.splitlines() if line.startswith("const LANG_NAMES"))
        script = f"""const D = {data};
const V = D.violations, R = D.rules, state = {{}};
{names}
const document = {{getElementById: () => null}};
const clear = () => ({{append() {{}}}});
const fmt = String;
let options;
function h(tag, attrs, ...kids) {{
  if (tag === "select") options = kids.flat();
  return {{attrs, addEventListener() {{}}}};
}}
{filters}
renderFilters();
process.stdout.write(JSON.stringify(options.map((option) => option.attrs.value)));
"""
        return json.loads(subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True).stdout)

    assert options() == ["", "python", "other"]
    doc.write_text("[target](target.md)\n", encoding="utf-8")
    assert options() == ["", "python"]
