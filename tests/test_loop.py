from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from conftest import NO_RUFF, Repo

from vibe_engine import events, stats
from vibe_engine.cli import main
from vibe_engine.config import load_config

RULES = (
    NO_RUFF
    + """
[[banned]]
api = "time.sleep"
why = "slow"
instead = "wait"
bad = "import time\\ntime.sleep(1)"

[[banned]]
api = "os.system"
why = "shell"
instead = "subprocess"
"""
)


def at(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")


def event(
    outcome: str,
    session: str,
    rules: dict[str, int] | None = None,
    days_ago: float = 0.0,
    **extra: str,
) -> dict[str, str | dict[str, int]]:
    return {"at": at(days_ago), "outcome": outcome, "session": session, "rules": rules or {}, "fixed": {}, **extra}


def cli(repo: Repo, *args: str) -> int:
    return main([*args, "--root", str(repo.root)])


def test_attention_lists_released_repeated_quiet_and_unproven_rules(repo: Repo) -> None:
    repo.configure(RULES + '[[banned]]\napi = "pickle"\nwhy = "unsafe"\ninstead = "json"\nbad = "import pickle"\n')
    history = [
        event("block-1", "a", {"banned:time.sleep": 1}, 70),
        event("released", "a", {"banned:time.sleep": 1}, 69),
        *[event("block-1", f"s{index}", {"banned:os.system": 1}, 5) for index in range(3)],
    ]
    found = stats.attention(load_config(repo.root), history)
    assert found["released"] == {"banned:time.sleep": 1}
    assert found["repeated"] == {"banned:os.system": 3}
    assert found["quiet"] == ["banned:pickle"]
    assert found["unproven"] == ["banned:os.system"]
    text = stats.render_attention(found)
    assert "banned:pickle" in text and "还没有 bad 示例" in text


def test_a_short_history_never_calls_a_rule_quiet(repo: Repo) -> None:
    repo.configure(RULES)
    found = stats.attention(load_config(repo.root), [event("pass", "a", days_ago=3)])
    assert found["quiet"] == []


def test_attention_says_so_when_there_is_nothing(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    assert "暂时没有" in stats.render_attention(stats.attention(load_config(repo.root), []))


def test_feedback_is_recorded_and_checked_against_known_rules(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(RULES)
    assert cli(repo, "feedback", "banned:time.sleep", "--false-positive", "--note", "inside a retry helper") == 0
    last = events.load(repo.root)[-1]
    assert last["kind"] == "feedback" and last["false_positive"] and last["note"] == "inside a retry helper"
    assert cli(repo, "feedback", "banned:nope.nope") == 2
    assert "不认识的规则" in capsys.readouterr().err


def test_feedback_events_do_not_count_as_hook_runs() -> None:
    only_feedback = [{"at": at(1), "kind": "feedback", "rule": "ruff:F401", "false_positive": True}]
    assert stats.summarize(only_feedback) is None


def test_daily_outcomes_use_local_dates_and_keep_idle_separate() -> None:
    local_pass = datetime(2026, 1, 2, 23, 30).astimezone()
    next_day_zone = timezone(local_pass.utcoffset() + timedelta(hours=1))
    history = [
        event("pass", "a", at=local_pass.astimezone(next_day_zone).isoformat()),
        event("block-2", "b", at="2026-01-01T12:00:00"),
        event("released", "b", at="2026-01-02T12:00:00"),
        event("advisory", "c", at="2026-01-01T12:00:00"),
        event("idle", "c", at="2026-01-02T12:00:00"),
        event("block", "d", gate="commit", at="2026-01-01T12:00:00"),
        event("block-1", "e", at="invalid"),
        event("pass", "f", at=""),
    ]
    found = stats.summarize(history)
    assert found["daily"] == [["2026-01-01", 0, 1, 0, 1, 0], ["2026-01-02", 1, 0, 1, 0, 1]]
    assert (found["runs"], found["passes"], found["advisory"], found["blocks"]) == (7, 3, 1, 2)
    assert (found["blocked_sessions"], found["recovered_sessions"]) == (2, 0)


def test_trial_item_statuses_apply_the_same_thresholds_as_the_cli() -> None:
    found = {"false_positive_share": 10, "worst_week_releases": 2, "recovered_share": 70}
    assert [item["status"] for item in stats.trial_items(found)] == ["critical", "good", "critical", "none"]


def test_trial_report_follows_the_trial_plan_criteria(repo: Repo) -> None:
    repo.configure(RULES)
    history = [
        *[event("block-1", f"s{i}", {"ruff:F401": 1}, 2) for i in range(10)],
        *[event("pass", f"s{i}", days_ago=1) for i in range(8)],
        *[{"at": at(1), "kind": "feedback", "rule": "ruff:F401", "false_positive": True} for _ in range(2)],
    ]
    found = stats.trial(load_config(repo.root), history)
    assert found["blocks"] == 10 and found["false_positive_share"] == 20
    assert found["recovered_share"] == 80
    text = stats.render_trial(found)
    assert "误拦比例低于 10%：20%，不达标" in text and "高于 70%：80%，达标" in text


def test_trial_report_without_data_does_not_invent_a_verdict(repo: Repo) -> None:
    repo.configure(NO_RUFF)
    text = stats.render_trial(stats.trial(load_config(repo.root), []))
    assert "无数据" in text and "达标" in text


def test_stats_flags_print_through_the_cli(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.configure(RULES)
    events.record(repo.root, {"outcome": "block-1", "session": "z", "rules": {"banned:os.system": 1}, "fixed": {}})
    assert cli(repo, "stats", "--attention") == 0
    assert "还没有 bad 示例" in capsys.readouterr().out
    assert cli(repo, "stats", "--trial", "--json") == 0
    assert json.loads(capsys.readouterr().out)["blocks"] == 1


def test_attention_can_split_repeated_violations_by_agent(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("init", "-q")
    repo.configure(RULES)
    rule = {"banned:time.sleep": 1}
    history = [
        *[event("block-1", session, rule, agent="claude") for session in ("shared", "second", "third")],
        event("block-2", "shared", rule, agent="claude"),
        event("released", "shared", rule, agent="claude"),
        event("block-1", "shared", rule, agent="codex"),
        event("block-2", "shared", rule, agent="codex"),
        event("block", "", rule, agent="codex", gate="commit"),
        event("released", "legacy", rule),
    ]
    for row in history:
        events.record(repo.root, row)

    assert cli(repo, "stats", "--attention", "--by-agent", "--json") == 0
    found = json.loads(capsys.readouterr().out)
    assert found["repeated"] == {"banned:time.sleep": 4}
    assert found["by_agent"] == {
        "claude": {"released": rule, "repeated": {"banned:time.sleep": 3}, "longest": {"banned:time.sleep": 3}},
        "codex": {"released": {}, "repeated": {}, "longest": {"banned:time.sleep": 2}},
        "unknown": {"released": rule, "repeated": {}, "longest": {}},
    }
    assert cli(repo, "stats", "--attention", "--by-agent") == 0
    output = capsys.readouterr().out
    assert all(f"  {agent}：" in output for agent in found["by_agent"])


@pytest.mark.parametrize("mode", ["summary", "--attention", "--trial", "--by-agent"])
def test_stats_reads_malformed_fields_alongside_legacy_hook_runs(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    repo.configure(RULES)
    rule = "banned:time.sleep"
    history = [
        {"at": "2026-01-01T00:00:00", "outcome": "block-1", "session": "legacy", "rules": {rule: 2}},
        {"at": "2026-01-02T00:00:00+00:00", "outcome": "pass", "session": "legacy"},
        {"at": 1700000000, "outcome": "block-1", "rules": [[], "wrong"], "fixed": "wrong"},
        {"at": {}, "outcome": "released", "rules": {rule: "3", "bad:list": [], "bad:overflow": float("inf")}},
        {"at": None, "outcome": ["block-1"], "kind": {}},
        {"kind": "skill", "agent": "other-agent", "source": "extension", "skill": "sample"},
    ]
    repo.write(events.EVENTS_NAME, "".join(json.dumps(row) + "\n" for row in history))

    args = [] if mode == "summary" else [mode]
    assert cli(repo, "stats", *args, "--json") == 0
    data = json.loads(capsys.readouterr().out)
    if mode == "summary":
        assert (data["runs"], data["blocks"], data["recovered_sessions"]) == (4, 2, 1)
        assert data["rules"] == {rule: {"blocked": 1, "violations": 2, "fixed": 0}}
    elif mode == "--attention":
        assert data["released"] == {rule: 3}
    elif mode == "--trial":
        assert data["blocks"] == 2 and data["worst_week_releases"] == 1
    else:
        assert data["groups"][0]["gate"] == "hook"
        assert data["usage"] == [{"agent": "other-agent", "source": "extension", "name": "sample", "count": 1}]
    assert cli(repo, "stats", *args) == 0
    text = capsys.readouterr().out
    if mode == "--by-agent":
        assert "other-agent / extension / sample" in text


def test_attention_accepts_naive_and_timezone_aware_history_dates(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.configure(RULES)
    history = [
        {"at": "2026-01-01T00:00:00", "outcome": "pass"},
        {"at": "2026-03-10T00:00:00+00:00", "outcome": "pass"},
    ]
    repo.write(events.EVENTS_NAME, "".join(json.dumps(row) + "\n" for row in history))
    assert cli(repo, "stats", "--attention", "--json") == 0
    assert json.loads(capsys.readouterr().out)["span_days"] == 68
