from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import hook, loosening
from vibe_engine.cli import main
from vibe_engine.config import Config, ConfigError, parse_config
from vibe_engine.guard import run_guard

BASE = """
[rules]
comment_ban = true
docstrings = "public"

[ruff]
enabled = true
extend_select = ["SIM"]

[shellcheck]
severity = "info"

[[banned]]
api = "time.sleep"
why = "slow"
instead = "use wait"
paths = ["src"]

[[boundary]]
source = "app.ui"
forbidden = ["app.db", "app.net"]
why = "layering"
instead = "go through services"

[[command]]
name = "tests"
run = "true"
gates = ["hook", "commit", "ci"]
"""


def cfg(text: str) -> Config:
    return parse_config(text, Path("."))


def changed(old: str, new: str) -> list[str]:
    return loosening.diff(cfg(old), cfg(new))


def test_identical_and_reformatted_configs_are_not_loosening() -> None:
    assert changed(BASE, BASE) == []
    shuffled = BASE.replace('forbidden = ["app.db", "app.net"]', 'forbidden = ["app.net", "app.db"]')
    assert changed(BASE, shuffled) == []


@pytest.mark.parametrize(
    "old, new, expected",
    [
        ('run = "true"', 'run = "false"', "command:tests changed command"),
        ('run = "true"', 'run = "true"\ntimeout = 1', "command:tests reduced timeout"),
        ("comment_ban = true", "comment_ban = false", "rules.comment_ban off"),
        ('docstrings = "public"', 'docstrings = "allow"', "rules.docstrings relaxed to allow"),
        ('severity = "info"', 'severity = "error"', "shellcheck.severity raised to error"),
        ("enabled = true\nextend_select", "enabled = false\nextend_select", "ruff.enabled off"),
        ('extend_select = ["SIM"]', "extend_select = []", "ruff.extend_select dropped SIM"),
        ('paths = ["src"]', 'paths = ["src/app"]', "banned:time.sleep narrowed scope"),
        ('paths = ["src"]', 'paths = ["src"]\nexcept_paths = ["src/old"]', "banned:time.sleep narrowed scope"),
        ('forbidden = ["app.db", "app.net"]', 'forbidden = ["app.db"]', "boundary:app.ui dropped forbidden"),
        ('gates = ["hook", "commit", "ci"]', 'gates = ["ci"]', "command:tests reduced gates"),
        ('gates = ["hook", "commit", "ci"]', 'gates = ["hook", "commit", "ci"]\nfiles = ["a/*.py"]', "command:tests restricted files"),
    ],
)
def test_each_way_of_weakening_a_rule_is_reported(old: str, new: str, expected: str) -> None:
    assert expected in changed(BASE, BASE.replace(old, new, 1))


def test_removing_rules_is_reported() -> None:
    no_banned = BASE.split("[[banned]]")[0] + "[[command]]\nname = \"tests\"\nrun = \"pytest\"\ngates = [\"hook\", \"commit\", \"ci\"]\n"
    found = changed(BASE, no_banned)
    assert "banned:time.sleep removed" in found and "boundary:app.ui removed" in found


def test_scope_widening_is_reported() -> None:
    assert "exclude added build" in changed(BASE, 'exclude = ["build"]\n' + BASE)
    assert "paths no longer covers ." in changed(BASE, 'paths = ["src"]\n' + BASE)


def test_tightening_is_not_loosening() -> None:
    stricter = BASE.replace('docstrings = "public"', 'docstrings = "ban"').replace('severity = "info"', 'severity = "style"')
    assert changed(BASE, stricter) == []


@pytest.mark.parametrize("old,new,label", [
    ('[git_workflow]\nmode="pr"', '', 'git_workflow off'),
    ('[git_workflow]\nmode="pr"', '[git_workflow]\nmode="local"', None),
    ('[development_plans]', '[development_plans]\nenabled=false', 'development_plans.enabled off'),
    ('[development_plans]', '', 'development_plans.enabled off'),
    ('[development_plans]', '[development_plans]\ngit_tracked=true', 'development_plans.git_tracked enabled'),
    ('[development_plans]', '[development_plans]\ndirectory="new"', None),
])
def test_workflow_transitions(old: str, new: str, label: str | None) -> None:
    assert changed(old, new) == ([label] if label else [])


@pytest.mark.parametrize(("setting", "mode"), [
    ("", "hard"), ("true", "hard"), ("false", "off"),
    ('"off"', "off"), ('"hard"', "hard"), ('"all"', "all"),
])
def test_on_edit_normalizes_legacy_values(setting: str, mode: str) -> None:
    text = f"[hook]\non_edit = {setting}" if setting else ""
    assert cfg(text).hook_on_edit == mode


@pytest.mark.parametrize("setting", ['"true"', '"Hard"', '"sometimes"', "1", ' ["hard"]', '{}'])
def test_on_edit_rejects_invalid_values(setting: str) -> None:
    with pytest.raises(ConfigError, match=r"\[hook\].*on_edit.*off, hard, all"):
        cfg(f"[hook]\non_edit = {setting}")


@pytest.mark.parametrize(("old", "new", "expected"), [
    ('"all"', '"hard"', ["hook.on_edit relaxed to hard"]),
    ('"hard"', '"off"', ["hook.on_edit off"]),
    ('"all"', '"off"', ["hook.on_edit off"]),
    ("true", "false", ["hook.on_edit off"]),
    ("true", '"hard"', []),
    ("false", '"off"', []),
    ('"off"', '"hard"', []),
    ('"hard"', '"all"', []),
    ('"off"', '"all"', []),
])
def test_on_edit_loosening_respects_mode_order(old: str, new: str, expected: list[str]) -> None:
    assert changed(f"[hook]\non_edit = {old}", f"[hook]\non_edit = {new}") == expected


def test_a_new_loosened_record_covers_the_item() -> None:
    before = cfg(BASE)
    after = cfg(BASE.replace("comment_ban = true", "comment_ban = false") + '\n[[loosened]]\nwhat = "rules.comment_ban off"\nwhy = "tests"\ndate = "2026-12-01"\n')
    items = loosening.diff(before, after)
    assert loosening.unrecorded(items, before, after) == []
    assert loosening.recorded(items, before, after) == ["rules.comment_ban off"]


def test_an_old_loosened_record_does_not_cover_a_new_loosening() -> None:
    old = BASE + '\n[[loosened]]\nwhat = "rules.comment_ban off"\nwhy = "x"\ndate = "2026-01-01"\n'
    before = cfg(old)
    after = cfg(old.replace("comment_ban = true", "comment_ban = false"))
    assert loosening.unrecorded(loosening.diff(before, after), before, after) == ["rules.comment_ban off"]


def payload(repo: Repo, session: str, event: str) -> str:
    return json.dumps({"cwd": str(repo.root), "session_id": session, "hook_event_name": event})


QUIET = BASE.replace('[ruff]\nenabled = true\nextend_select = ["SIM"]', NO_RUFF.strip())


def start(repo: Repo, text: str = QUIET) -> str:
    repo.configure(text)
    repo.write("a.py", "x = 1\n")
    main(["baseline", "--root", str(repo.root)])
    repo.commit_all()
    return text


def test_stop_hook_blocks_a_turn_that_loosens_the_config(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    text = start(repo)
    assert hook.prompt(payload(repo, "t1", "UserPromptSubmit")) == 0
    repo.configure(text.replace("comment_ban = true", "comment_ban = false"))
    capsys.readouterr()
    assert hook.stop(payload(repo, "t1", "Stop")) == hook.BLOCK
    err = capsys.readouterr().err
    assert "rules.comment_ban off" in err and "[[loosened]]" in err


def test_stop_hook_lets_a_recorded_loosening_through_and_tells_the_user(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    text = start(repo)
    hook.prompt(payload(repo, "t2", "UserPromptSubmit"))
    repo.configure(
        text.replace("comment_ban = true", "comment_ban = false")
        + '\n[[loosened]]\nwhat = "rules.comment_ban off"\nwhy = "docs"\ndate = "2026-12-01"\n'
    )
    capsys.readouterr()
    assert hook.stop(payload(repo, "t2", "Stop")) == 0
    assert "rules.comment_ban off" in json.loads(capsys.readouterr().out)["systemMessage"]


def test_stop_hook_blocks_a_turn_that_only_edits_the_baseline(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    start(repo)
    repo.write("a.py", "x = 1  # old\n")
    main(["baseline", "--root", str(repo.root), "--reset"])
    repo.commit_all("record debt")
    hook.prompt(payload(repo, "t3", "UserPromptSubmit"))
    repo.write("a.py", "x = 1  # old\ny = 2  # another\n")
    main(["baseline", "--root", str(repo.root), "--reset"])
    capsys.readouterr()
    assert hook.stop(payload(repo, "t3", "Stop")) == hook.BLOCK
    assert "基线只能收紧" in capsys.readouterr().err


def test_stop_hook_is_quiet_when_the_turn_changed_nothing_guarded(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    start(repo)
    hook.prompt(payload(repo, "t4", "UserPromptSubmit"))
    capsys.readouterr()
    assert hook.stop(payload(repo, "t4", "Stop")) == 0
    assert capsys.readouterr().out.strip() == "{}"


def test_guard_fails_on_an_unrecorded_loosening_and_passes_with_a_record(repo: Repo) -> None:
    text = start(repo)
    repo.git("checkout", "-q", "-b", "feature")
    repo.configure(text.replace("comment_ban = true", "comment_ban = false"))
    repo.commit_all("loosen")
    ok, lines = run_guard(repo.root, "main")
    assert not ok and any("rules.comment_ban off" in line for line in lines)
    repo.configure(
        text.replace("comment_ban = true", "comment_ban = false")
        + '\n[[loosened]]\nwhat = "rules.comment_ban off"\nwhy = "docs"\ndate = "2026-12-01"\n'
    )
    repo.commit_all("record")
    assert run_guard(repo.root, "main")[0]


@pytest.mark.parametrize("invalid", ["2026-2-01", "2026-02-30", "20260201", "tomorrow"])
def test_loosening_date_must_be_a_calendar_date(invalid: str) -> None:
    text = BASE + f'\n[[loosened]]\nwhat = "change"\nwhy = "approved"\ndate = "{invalid}"\n'
    with pytest.raises(ConfigError, match="date"):
        cfg(text)


@pytest.mark.parametrize("edit", ['paths = ["b", "./a/"]', 'paths = ["a", "b", "a"]', 'paths = ["a", "b"]\nexcept_paths = ["a/sub"]'])
def test_equivalent_or_narrowed_rule_scope_cannot_grow_the_baseline(edit: str) -> None:
    from collections import Counter

    from vibe_engine.guard import _totals

    rule = '\n[[banned]]\napi = "os.system"\nwhy = "shell"\ninstead = "subprocess"\n'
    before = cfg(BASE + rule + 'paths = ["a", "b"]\n')
    after = cfg(BASE + rule + edit + "\n")
    entries = Counter({("banned:os.system", "a/example.py", "os.system('x')"): 1})
    assert _totals(entries, before, after=after) == _totals(entries, before)
    outside = Counter({("banned:os.system", "c/example.py", "os.system('x')"): 1})
    assert not _totals(outside, before, after=cfg(BASE + rule))


def test_covered_ruff_selector_cannot_grow_the_baseline() -> None:
    from vibe_engine.guard import _may_grow

    before = cfg('[ruff]\nselect = ["F"]\n')
    after = cfg('[ruff]\nselect = ["F"]\nextend_select = ["F401", "B"]\n')
    assert not _may_grow("ruff:F401", before, after, set())
    assert _may_grow("ruff:B001", before, after, set())


def test_shorter_mypy_timeout_is_a_loosening() -> None:
    before = '[mypy]\nenabled = true\ntimeout = 300\n'
    assert changed(before, before.replace("300", "1")) == ["mypy.timeout reduced"]


@pytest.mark.parametrize("previous, current, loosens", [
    ("proto/**", "proto/**", False),
    ("proto/**", "proto/*", True),
    ("proto/**", "proto", True),
    ("proto/v1", "proto", False),
    ("proto/v1", "proto/**", True),
])
def test_frozen_scope_comparison(previous: str, current: str, loosens: bool) -> None:
    block = '\n[[frozen]]\npaths = ["{}"]\nwhy = "stable"\ninstead = "add a version"\n'
    assert bool(changed(BASE + block.format(previous), BASE + block.format(current))) == loosens
