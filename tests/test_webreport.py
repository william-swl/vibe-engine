from __future__ import annotations

import json
import re

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import webreport
from vibe_engine.cli import main
from vibe_engine.config import BASELINE_NAME, load_config

OFF = NO_RUFF + "[shellcheck]\nenabled = false\n"
HOSTILE = '</script><script>window.__pwned = 1</script><img src=x onerror="window.__pwned = 2"> & <!-- x -->'


def data_of(html: str) -> tuple[str, dict]:
    raw = re.search(r'<script type="application/json" id="data">(.*?)</script>', html, re.DOTALL).group(1)
    return raw, json.loads(raw)


def test_page_is_one_self_contained_file_without_external_resources() -> None:
    page = webreport.TEMPLATE.read_text(encoding="utf-8")
    assert page.count("__DATA__") == 1
    assert not re.search(r"<script[^>]+src=|<link\b|@import|url\(\s*['\"]?https?:|<img\b", page)
    assert "innerHTML" not in page and "insertAdjacentHTML" not in page and "document.write" not in page


def test_report_is_written_under_engine_and_kept_out_of_git(repo: Repo) -> None:
    repo.configure(OFF)
    repo.write("a.py", "x = 1  # stray\n")
    target, data = webreport.write(load_config(repo.root))
    assert target == repo.root / ".engine" / "report.html" and target.is_file()
    ignored = (repo.root / ".engine" / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert set(ignored) == {"report.html", "events.jsonl", "events.jsonl.lock", "evidence/"}
    assert data["summary"]["total"] == 1 and data["repo"]["root"] == str(repo.root)
    elsewhere, _ = webreport.write(load_config(repo.root), str(repo.root / "out" / "page.html"))
    assert elsewhere.is_file() and not (repo.root / "out" / ".gitignore").exists()


def test_hostile_text_cannot_leave_the_data_block(repo: Repo) -> None:
    repo.configure(
        OFF + f'[[banned]]\napi = "time.sleep"\nwhy = {json.dumps(HOSTILE)}\ninstead = {json.dumps("<b>use wait_until</b>")}\n'
    )
    repo.write("a.py", f"import time\ntime.sleep(1)  # {HOSTILE}\n")
    repo.write("dir<b>x</b>/b.py", f"y = 1  # {HOSTILE}\n")
    html, _ = webreport.build(load_config(repo.root))
    raw, data = data_of(html)
    assert "<" not in raw and ">" not in raw and "&" not in raw
    assert html.count("<script") == 2 and html.count("</script>") == 2
    assert any(HOSTILE in violation["text"] for violation in data["violations"])
    assert data["rules"]["banned:time.sleep"]["why"] == HOSTILE
    assert "dir<b>x</b>/b.py" in {violation["path"] for violation in data["violations"]}


def test_messages_are_stored_once_and_fixes_are_compact(repo: Repo) -> None:
    repo.configure(OFF)
    repo.write("a.py", "".join(f"x{n} = 1  # c\n" for n in range(30)))
    _, data = webreport.build(load_config(repo.root))
    assert len(data["violations"]) == 30 and len(data["messages"]) == 1
    assert all("message" not in violation and violation["m"] == 0 for violation in data["violations"])
    repo.configure("[shellcheck]\nenabled = false\n")
    repo.write("b.py", "import os\n")
    _, data = webreport.build(load_config(repo.root))
    assert {violation["fix"] for violation in data["violations"] if violation["rule"] == "ruff:F401"} == {"safe"}


def test_the_page_shrinks_its_code_context_to_fit_the_budget(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.configure(OFF)
    repo.write("a.py", "".join(f"x{n} = 1  # c\n" for n in range(40)))
    config = load_config(repo.root)
    result = webreport.runner.run_check(config, "ci", with_commands=False, check_rules=False, with_mypy=True)
    monkeypatch.setattr(webreport.runner, "run_check", lambda *args, **kwargs: result)
    full, data = webreport.build(config)
    assert data["report"]["context"] == 3
    monkeypatch.setattr(webreport, "BUDGET", len(full.encode("utf-8")) - 1)
    shrunk = webreport.build(config)[1]
    assert shrunk["report"]["context"] == 1
    monkeypatch.setattr(webreport, "BUDGET", 1)
    assert webreport.build(config)[1]["report"]["context"] == 0


def test_generating_a_report_neither_rewrites_the_baseline_nor_runs_commands(repo: Repo) -> None:
    repo.configure(OFF + '[[command]]\nname = "touch"\nrun = "touch ran.txt"\n')
    repo.write("a.py", "x = 1  # one\ny = 2  # two\n")
    main(["baseline", "--root", str(repo.root)])
    repo.write("a.py", "x = 1  # one\n")
    before = (repo.root / BASELINE_NAME).read_text(encoding="utf-8")
    _, data = webreport.write(load_config(repo.root))
    assert (repo.root / BASELINE_NAME).read_text(encoding="utf-8") == before
    assert not (repo.root / "ran.txt").exists()
    assert data["report"]["commands_skipped"] is True and data["summary"]["loose"] == 1


def test_report_command_prints_where_the_page_is(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(OFF)
    repo.write("a.py", "x = 1  # stray\n")
    assert main(["report", "--root", str(repo.root)]) == 0
    out = capsys.readouterr().out
    assert "已生成" in out and "file://" in out and (repo.root / ".engine" / "report.html").is_file()


def test_report_includes_hook_statistics_when_the_hook_has_run(repo: Repo) -> None:
    from vibe_engine import events

    repo.configure(OFF)
    repo.write("a.py", "x = 1\n")
    _, empty = webreport.build(load_config(repo.root))
    assert empty["schema"] == 3 and empty["stats"]["runs"] == 0
    assert empty["stats"]["daily"] == empty["stats"]["attention"] == empty["activity"]["groups"] == []
    assert empty["activity"]["friction"]["measured_runs"] == 0
    assert [row["status"] for row in empty["stats"]["trial"]] == ["no-data", "good", "no-data", "none"]
    events.record(repo.root, {"agent": "claude", "session": "s1", "outcome": "block-1", "rules": {"engine:comment-ban": 2}, "fixed": {}})
    events.record(repo.root, {"agent": "claude", "session": "s1", "outcome": "pass", "rules": {}, "fixed": {"engine:comment-ban": 2}})
    events.record(repo.root, {"agent": "claude", "session": "s1", "gate": "edit", "outcome": "edit-block", "rules": {"banned:time.sleep": 2}})
    events.record(repo.root, {"agent": "claude", "session": "s1", "gate": "edit", "outcome": "edit-dedup", "output_chars": 0})
    events.record(repo.root, {"agent": "claude", "session": "s2", "gate": "edit", "outcome": "edit-block", "rules": {"banned:time.sleep": 1}, "output_chars": 100})
    html, data = webreport.build(load_config(repo.root))
    assert data["stats"]["runs"] == 2 and data["stats"]["blocks"] == 1
    assert data["stats"]["rules"]["engine:comment-ban"]["fixed"] == 2
    embedded = data_of(html)[1]
    assert embedded["stats"] == data["stats"]
    friction = embedded["activity"]["friction"]
    assert friction == data["activity"]["friction"]
    assert (friction["edit_runs"], friction["edit_blocks"], friction["edit_dedups"]) == (3, 2, 1)
    assert (friction["measured_runs"], friction["output_chars"], friction["estimated_tokens"]) == (2, 100, 40)
    assert friction["top_edit_rules"] == {"banned:time.sleep": 2}
    assert "events.jsonl" in (repo.root / ".engine" / ".gitignore").read_text(encoding="utf-8")


def test_report_gitignore_keeps_both_local_files_out_of_git(repo: Repo) -> None:
    repo.configure(OFF)
    repo.write("a.py", "x = 1\n")
    webreport.write(load_config(repo.root))
    lines = (repo.root / ".engine" / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "report.html" in lines and "events.jsonl" in lines


def test_report_data_carries_verification_and_loosening_records(repo: Repo) -> None:
    from vibe_engine import export
    from vibe_engine.runner import run_check

    repo.configure(
        OFF
        + '[[command]]\nname = "flow"\nfeature = "the flow"\nrun = "true"\nfiles = ["a.py"]\nverify = true\n'
        + '[[loosened]]\nwhat = "rules.comment_ban off"\nwhy = "docs"\ndate = "2026-12-01"\n'
    )
    repo.write("a.py", "x = 1\n")
    config = load_config(repo.root)
    data = export.build(config, run_check(config, "ci"))
    assert data["verification"][0]["name"] == "flow" and data["verification"][0]["files"] == 1
    assert data["loosened"][0]["what"] == "rules.comment_ban off"
    html, _ = webreport.build(config)
    assert "the flow" in html and "rules.comment_ban off" in html



def test_hook_matrix_distinguishes_unknown_status_from_missing_configuration() -> None:
    html = webreport.TEMPLATE.read_text(encoding="utf-8")
    hook_matrix = html.split("function hookMatrix(H)", 1)[1].split("function viewDoctor()", 1)[0]
    assert 'row.present === null ? badge(t("Unknown"), "warning")' in hook_matrix
    assert 'row.present ? badge(t("✓ Configured"), "good") : t("Not configured")' in hook_matrix


@pytest.mark.parametrize(("language", "title", "lang"), [("en", "vibe-engine · Repository report", "en"), ("zh", "vibe-engine · 仓库报告", "zh-CN")])
def test_report_page_follows_the_interface_language(
    repo: Repo, capsys: pytest.CaptureFixture[str], language: str, title: str, lang: str,
) -> None:
    repo.configure(OFF)
    repo.write("a.py", "x = 1  # stray\n")
    assert main(["report", "--ui-lang", language, "--root", str(repo.root)]) == 0
    page = (repo.root / ".engine" / "report.html").read_text(encoding="utf-8")
    assert f"<title>{title}</title>" in page and f'<html lang="{lang}">' in page
    assert "{{" not in page.partition('<script type="application/json"')[0]
    _, data = data_of(page)
    assert data["locale"] == lang and bool(data["i18n"]) == (language == "zh")
    if language == "en":
        outside_data = page.replace(page.partition('id="data">')[2].partition("</script>")[0], "")
        assert not re.search(r"[一-鿿]", outside_data)


def test_report_text_keys_match_the_chinese_catalog() -> None:
    from string import Formatter

    from vibe_engine import report_messages

    page = webreport.TEMPLATE.read_text(encoding="utf-8")
    used = set(re.findall(r'\bt\("((?:[^"\\]|\\.)*)"', page)) | set(webreport.STATIC_TEXT.findall(page))
    assert used == set(report_messages.CHINESE)
    assert not re.search(r"\bt\((?!\")", page.partition("function t(")[2].partition("\n")[2])
    for english, chinese in report_messages.CHINESE.items():
        assert chinese.strip()
        assert sorted(part[1] for part in Formatter().parse(english) if part[1] is not None) == sorted(
            part[1] for part in Formatter().parse(chinese) if part[1] is not None
        )
