from __future__ import annotations

import json

from vibe_engine import trend
from vibe_engine.cli import main
from vibe_engine.config import load_config
from vibe_engine.export import build
from vibe_engine.runner import run_check

BAN = (
    '[[banned]]\napi = "time.sleep"\nwhy = "sleep hides races"\ninstead = "use wait_until"\n'
    '[[guidance]]\nrule = "ruff:F401"\ninstead = "delete the import"\n'
)
OFF = "[shellcheck]\nenabled = false\n"


def data_for(repo, **options):
    config = load_config(repo.root)
    return build(config, run_check(config), **options)


def test_every_violation_carries_status_language_and_context(repo):
    repo.configure(OFF + BAN)
    repo.write("a.py", "import os\n\n\ndef f():\n    pass\n")
    main(["baseline", "--root", str(repo.root)])
    repo.write("a.py", "import os\n\n\ndef f():\n    pass\n\n\nimport time\ntime.sleep(1)\n")
    data = data_for(repo)
    by_rule = {item["rule"]: item for item in data["violations"] if item["status"] == "new"}
    assert data["summary"]["total"] == len(data["violations"])
    assert data["summary"]["new"] + data["summary"]["baselined"] == data["summary"]["total"]
    item = by_rule["banned:time.sleep"]
    assert (item["path"], item["line"], item["language"]) == ("a.py", 9, "python")
    assert item["context"] == {"start": 6, "lines": ["", "", "import time", "time.sleep(1)", ""]}
    assert {v["status"] for v in data["violations"]} == {"new", "baseline"}


def test_rule_entries_explain_why_and_what_to_use(repo):
    repo.configure(OFF + BAN)
    repo.write("a.py", "import os\nimport time\n\ntime.sleep(1)\nx = 1  # stray\n")
    rules = data_for(repo)["rules"]
    assert rules["banned:time.sleep"]["why"] == "sleep hides races"
    assert rules["banned:time.sleep"]["instead"] == "use wait_until"
    assert rules["engine:comment-ban"]["why"] and rules["engine:comment-ban"]["instead"]
    ruff = rules["ruff:F401"]
    assert ruff["guidance"] == "delete the import"
    assert "unused" in ruff["why"].lower() and ruff["explanation"] and ruff["url"].startswith("https://docs.astral.sh/")
    assert ruff["fix"]["safe"] + ruff["fix"]["unsafe"] == ruff["count"] == 1
    assert ruff["languages"] == ["python"] and ruff["kind"] == "ruff"


def test_ruff_fix_applicability_is_kept_per_violation(repo):
    repo.configure("[ruff]\nextend_select = ['B']\n")
    repo.write("a.py", "import os\n\n\ndef f(x=[]):\n    return x\n")
    fixes = {v["rule"]: v["fix"]["applicability"] for v in data_for(repo)["violations"]}
    assert fixes == {"ruff:F401": "safe", "ruff:B006": "unsafe"}


def test_shellcheck_fix_and_url(repo):
    repo.configure('languages = ["shell"]\n')
    repo.write("run.sh", '#!/bin/bash\nz="a b"\necho $z\nls $(pwd)\n')
    data = data_for(repo)
    fixes = {v["rule"]: v["fix"] for v in data["violations"]}
    assert fixes["shellcheck:SC2086"]["applicability"] == "safe"
    assert fixes["shellcheck:SC2046"] is None
    assert data["rules"]["shellcheck:SC2086"]["url"] == "https://www.shellcheck.net/wiki/SC2086"


def test_boundary_and_named_import_rules_resolve_their_reasons(repo):
    repo.configure(
        'languages = ["js"]\n[[banned]]\nlang = "js"\nimport = "react"\nnames = ["useEffect"]\nwhy = "hides data flow"\ninstead = "derive state"\n'
        '[[boundary]]\nlang = "js"\nsource = "web"\nforbidden = ["api"]\nwhy = "layering"\ninstead = "use the client"\n'
    )
    repo.write("web/a.ts", 'import { useEffect } from "react";\nimport { s } from "../api/server";\n')
    rules = data_for(repo)["rules"]
    assert rules["banned:react.useEffect"]["why"] == "hides data flow"
    assert rules["boundary:web"]["instead"] == "use the client"


def test_context_size_and_clipping(repo):
    repo.configure(OFF)
    repo.write("a.py", "x = 1  # stray\ny = 2\n")
    assert data_for(repo, context=0)["violations"][0]["context"] is None
    assert data_for(repo, context=1)["violations"][0]["context"] == {"start": 1, "lines": ["x = 1  # stray", "y = 2"]}


def test_summary_reports_files_commands_and_errors(repo):
    repo.configure(OFF + '[[command]]\nname = "fails"\nrun = "echo boom; exit 3"\n')
    repo.write("a.py", "x = 1\n")
    repo.write("run.sh", "echo a\n")
    summary = data_for(repo)["summary"]
    assert summary["files"] == {"python": 1, "shell": 1, "js": 0}
    assert summary["ok"] is False
    assert summary["commands"][0]["name"] == "fails" and "boom" in summary["commands"][0]["output"]


def test_trend_samples_the_baseline_history_and_adds_the_working_copy(repo):
    repo.configure(OFF)
    for count in (3, 2, 1):
        repo.write("a.py", "".join(f"x{n} = 1  # c\n" for n in range(count)))
        main(["baseline", "--reset", "--root", str(repo.root)])
        repo.commit_all(f"count {count}")
    repo.write("a.py", "x = 1\n")
    main(["check", "--root", str(repo.root)])
    found = trend.history(repo.root, "2026-01-01T00:00:00+00:00")
    assert found["available"]
    assert [point["total"] for point in found["points"]] == [3, 2, 1, 0]
    assert found["points"][-1]["commit"] is None and found["points"][0]["by_kind"] == {"engine": 3}


def test_trend_one_point_keeps_the_latest_historical_baseline(repo):
    repo.configure(OFF)
    for count in (2, 1):
        repo.write("a.py", "x = 1  # c\n" * count)
        assert main(["baseline", "--reset", "--root", str(repo.root)]) == 0
        repo.commit_all(f"count {count}")
    found = trend.history(repo.root, "now", points=1)
    assert [(point["commit"], point["total"]) for point in found["points"]] == [
        (repo.git("rev-parse", "HEAD").strip()[:10], 1), (None, 1)
    ]


def test_check_trend_skips_a_historical_baseline_with_an_overflowing_count(repo, capsys):
    repo.configure(OFF)
    repo.write(".engine/baseline.json", '{"entries":{"engine:comment-ban":{"a.py":{"c":1e999}}}}\n')
    repo.commit_all("damaged baseline")
    repo.write("a.py", "x = 1  # c\n")
    assert main(["baseline", "--reset", "--root", str(repo.root)]) == 0
    repo.commit_all("valid baseline")
    capsys.readouterr()
    assert main(["check", "--format", "json", "--trend", "--root", str(repo.root)]) == 0
    points = json.loads(capsys.readouterr().out)["trend"]["points"]
    assert [(point["commit"], point["total"]) for point in points] == [
        (repo.git("rev-parse", "HEAD").strip()[:10], 1), (None, 1)
    ]


def test_trend_is_sampled_down_and_unavailable_outside_git(repo):
    assert len(trend._sample(list(range(500)), 60)) == 60
    assert trend._sample(list(range(500)), 60)[0] == 0 and trend._sample(list(range(500)), 60)[-1] == 499
    repo.configure(OFF)
    repo.write("a.py", "x = 1  # c\n")
    main(["baseline", "--root", str(repo.root)])
    assert trend.history(repo.root, "now")["available"] is False


def test_check_format_json_prints_only_json_and_keeps_the_exit_code(repo, capsys):
    repo.configure(OFF)
    repo.write("a.py", "x = 1  # stray\n")
    code = main(["check", "--format", "json", "--root", str(repo.root)])
    data = json.loads(capsys.readouterr().out)
    assert code == 1 and data["schema"] == 1 and data["summary"]["ok"] is False
    assert data["trend"] is None
    main(["check", "--format", "json", "--trend", "--context", "0", "--root", str(repo.root)])
    again = json.loads(capsys.readouterr().out)
    assert again["trend"]["available"] is False and again["violations"][0]["context"] is None


def test_default_text_output_is_unchanged(repo, capsys):
    repo.configure(OFF)
    repo.write("a.py", "x = 1  # stray\n")
    main(["check", "--root", str(repo.root)])
    out = capsys.readouterr().out
    assert out.startswith("a.py:1 [engine:comment-ban]") and "未通过：新增违规 1 处" in out
