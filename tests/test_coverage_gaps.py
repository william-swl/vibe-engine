from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import events, fixing, rules_table, staged, stats, webreport
from vibe_engine.cli import main
from vibe_engine.config import load_config


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def test_the_rules_table_default_text_lists_builtin_and_declared_rules(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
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


def test_the_event_log_is_trimmed_when_it_grows_and_skips_damaged_lines(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(events, "MAX_BYTES", 2000)
    monkeypatch.setattr(events, "KEEP_LINES", 5)
    for index in range(100):
        events.record(repo.root, {"outcome": "pass", "session": f"s{index}", "note": "x" * 40})
    target = repo.root / events.EVENTS_NAME
    assert len(target.read_text(encoding="utf-8").splitlines()) <= 100 and len(events.load(repo.root)) <= 100
    target.write_text('{"outcome": "pass"}\nnot json\n[1, 2]\n{"outcome": "block-1"}\n', encoding="utf-8")
    assert [event["outcome"] for event in events.load(repo.root)] == ["pass", "block-1"]


def test_a_directory_that_is_not_a_git_repository_never_needs_a_snapshot(tmp_path: Path) -> None:
    assert not staged.needs_snapshot(tmp_path)


def test_a_failed_export_stops_the_commit_check(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(NO_RUFF)
    repo.write("a.py", "x = 1\n")
    repo.commit_all()
    repo.write("a.py", "x = 2\n")
    real = staged.git

    def failing(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "checkout-index":
            return subprocess.CompletedProcess(args, 1, "", "boom")
        return real(root, *args)

    monkeypatch.setattr(staged, "git", failing)
    assert cli(repo, "check", "--gate", "commit") != 0
    assert "无法导出暂存区：boom" in capsys.readouterr().err


def test_the_snapshot_carries_a_baseline_that_is_not_staged_yet(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    repo.write("a.py", "x = 1\n")
    repo.commit_all()
    cli(repo, "baseline")
    repo.write("a.py", "x = 2\n")
    with staged.snapshot(repo.root, load_config(repo.root)) as exported:
        assert exported.config is not None
        assert (exported.config.root / ".engine/baseline.json").is_file()
    assert not exported.config.root.exists()


def test_the_trial_report_counts_released_runs_per_week(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    history = [
        {"at": f"2026-11-{day:02d}T10:00:00+00:00", "outcome": "released", "session": f"s{day}", "rules": {}, "fixed": {}}
        for day in (2, 3, 4, 20)
    ]
    found = stats.trial(load_config(repo.root), history)
    assert found["worst_week_releases"] == 3
    assert "不达标" in stats.render_trial(found).split("每周不超过 2 次")[1].splitlines()[0]
    assert stats._week("not a date") == "not a date"


def test_a_project_in_a_subdirectory_of_a_larger_repo_uses_the_staged_snapshot(repo: Repo) -> None:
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
def test_the_page_script_assembles_fix_commands_from_the_python_template(tmp_path: Path) -> None:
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
def test_the_report_builds_a_scoped_docs_fix_command(repo: Repo) -> None:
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
    expected = ["vibe-engine", "fix", "--rule", "docs:absolute-link", "--root", str(repo.root)]
    for name in names:
        expected.extend(["--path", str(repo.root / name)])
    assert shlex.split(command) == expected
    assert main(shlex.split(command)[1:]) == 1
    assert [(repo.root / name).read_text() for name in names] == ["[target](target.md)\n"] * len(names)
    assert (repo.root / "unselected.md").read_text() == target


@pytest.mark.skipif(NODE is None, reason="没有 node，跳过页面脚本的测试")
def test_the_report_filter_offers_other_only_when_observed(repo: Repo) -> None:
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
const t = (key) => key;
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


@pytest.mark.skipif(NODE is None, reason="没有 node，跳过页面脚本的测试")
@pytest.mark.parametrize(("recorded", "language"), [(False, "zh"), (True, "zh"), (True, "en")])
def test_report_routes_render_with_and_without_local_history(repo: Repo, tmp_path: Path, recorded: bool, language: str) -> None:
    from vibe_engine.messages import LANGUAGE

    LANGUAGE.set(language)
    repo.configure(
        NO_RUFF + '[[command]]\nname = "flow"\nrun = "true"\nfiles = ["a.py"]\nverify = true\n'
        '[[banned]]\napi = "time.sleep"\nwhy = "slow"\ninstead = "use wait_until"\n'
        '[[guidance]]\nrule = "banned:time.sleep"\ninstead = "use the shared clock fixture"\n'
    )
    repo.write("a.py", "x = 1  # comment\n")
    if recorded:
        events.record(repo.root, {"agent": "claude", "session": "s", "outcome": "block-1", "rules": {"engine:comment-ban": 1}})
        events.record(repo.root, {"agent": "claude", "session": "s", "outcome": "released", "rules": {"banned:time.sleep": 1}})
    page, _ = webreport.build(load_config(repo.root))
    data = page.partition('<script type="application/json" id="data">')[2].partition("</script>")[0]
    script = page.partition("<script>")[2].partition("</script>")[0]
    stub = """
    const nodes = new Map();
    class Element {
      constructor(tag) { this.tag = tag; this.children = []; this.style = {}; this.dataset = {}; this.attrs = {}; this.listeners = {}; this.nodeType = 1; }
      setAttribute(key, value) { this.attrs[key] = value; }
      addEventListener(name, fn) { this.listeners[name] = fn; }
      append(...kids) { this.children.push(...kids); }
      get firstChild() { return this.children[0]; }
      removeChild() { this.children.shift(); }
      focus() {}
      text() { return (this.textContent || "") + this.children.map((kid) => kid.text()).join(" "); }
    }
    const document = {
      documentElement: new Element("html"), addEventListener() {},
      createElement: (tag) => new Element(tag), createElementNS: (_, tag) => new Element(tag),
      createTextNode: (textContent) => Object.assign(new Element("text"), {textContent}),
      createDocumentFragment: () => new Element("fragment"),
      getElementById(id) { if (!nodes.has(id)) nodes.set(id, new Element(id)); return nodes.get(id); }
    };
    const window = { location: {hash: "#doctor"}, matchMedia: () => ({matches: false}), addEventListener() {} };
    """
    probe = """
    const view = document.getElementById("view");
    const filters = document.getElementById("filters");
    const results = [[view.text(), filters.hidden]];
    for (const id of ["#stats", "#verify", "#overview", "#issues"]) {
      window.location.hash = id;
      fromHash();
      results.push([view.text(), filters.hidden]);
    }
    select({view: "dirs"});
    select({view: "list", rule: "engine:comment-ban"});
    results.push([view.text(), document.getElementById("panel").text()]);
    process.stdout.write(JSON.stringify(results));
    """
    runner = tmp_path / "report-probe.js"
    runner.write_text(stub + f'document.getElementById("data").textContent = {json.dumps(data)};\n' + script + probe, encoding="utf-8")
    result = subprocess.run([NODE, str(runner)], capture_output=True, text=True, check=True)
    doctor_page, stats_page, verify_page, overview, issues, detail = json.loads(result.stdout)
    if language == "en":
        rendered = json.dumps([doctor_page, stats_page, verify_page, overview, issues, detail], ensure_ascii=False)
        assert not re.search(r"[\u4e00-\u9fff]", rendered)
        assert "Gates and baseline" in doctor_page[0] and "Instead: use wait_until" in stats_page[0]
        assert "not a staged commit check" in overview[0] and "Fix task for an AI" in detail[1]
        return
    assert doctor_page[1] and "三道关卡与基线" in doctor_page[0] and "不支持" in doctor_page[0]
    assert stats_page[1] and ("查看数据表" if recorded else "还没有收工钩子") in stats_page[0]
    assert stats_page[0].index("值得看一眼的规则") < stats_page[0].index("两周试用对照")
    assert "改用：use wait_until" in stats_page[0] and "本仓做法：use the shared clock fixture" in stats_page[0]
    assert verify_page[1] and "vibe-engine verify flow" in verify_page[0]
    assert overview[1] and "不是暂存区提交检查" in overview[0]
    assert not issues[1] and "engine:comment-ban" in issues[0]
    assert "a.py" in detail[0] and "修复" in detail[1]


@pytest.mark.parametrize("ledger", ["local", "staged", "missing"])
def test_snapshot_records_local_baseline_source(repo: Repo, ledger: str) -> None:
    repo.configure()
    repo.commit_all()
    if ledger != "missing":
        assert cli(repo, "baseline") == 0
    if ledger == "staged":
        repo.git("add", ".engine/baseline.json")
    repo.write("untracked.txt", "local")
    original = repo.git("write-tree")
    with staged.snapshot(repo.root, load_config(repo.root)) as exported:
        assert exported.config is not None
        assert exported.local_baseline == (ledger == "local")
    assert repo.git("write-tree") == original
