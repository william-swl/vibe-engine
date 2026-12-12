from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import TypedDict

from .messages import tr
from .config import Config

DAILY_OUTCOMES = ("pass", "block", "released", "advisory", "idle")


def _local_day(at: str) -> str:
    try:
        stamp = datetime.fromisoformat(at)
        return (stamp.astimezone() if stamp.tzinfo is not None else stamp).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return ""


def summarize(events: list[dict], *, include_empty: bool = False) -> dict | None:
    runs = [event for event in events if event.get("outcome") and event.get("gate", "hook") == "hook"]
    if not runs and not include_empty:
        return None
    sessions: dict[tuple[str, str], list[str]] = defaultdict(list)
    rules: dict[str, dict[str, int]] = defaultdict(lambda: {"blocked": 0, "violations": 0, "fixed": 0})
    counts: Counter[str] = Counter()
    daily: dict[str, Counter[str]] = defaultdict(Counter)
    for event in runs:
        outcome = event["outcome"]
        blocked = outcome.startswith("block")
        category = "block" if blocked else outcome
        counts[category] += 1
        if category in DAILY_OUTCOMES and (day := _local_day(event.get("at", ""))):
            daily[day][category] += 1
        sessions[(str(event.get("agent", "")), str(event.get("session", "")))].append(outcome)
        if blocked:
            for rule, count in (event.get("rules") or {}).items():
                rules[rule]["blocked"] += 1
                rules[rule]["violations"] += int(count)
        for rule, count in (event.get("fixed") or {}).items():
            rules[rule]["fixed"] += int(count)
    blocked = [steps for steps in sessions.values() if any(step.startswith("block") for step in steps)]

    def recovered(steps: list[str]) -> bool:
        first = next(index for index, step in enumerate(steps) if step.startswith("block"))
        return "pass" in steps[first:]

    return {
        "runs": len(runs),
        "sessions": len(sessions),
        "blocks": counts["block"],
        "passes": counts["pass"] + counts["idle"],
        "released": counts["released"],
        "advisory": counts["advisory"],
        "blocked_sessions": len(blocked),
        "recovered_sessions": sum(1 for steps in blocked if recovered(steps)),
        "rules": dict(sorted(rules.items(), key=lambda item: -item[1]["blocked"])),
        "first": runs[0].get("at", "") if runs else "",
        "last": runs[-1].get("at", "") if runs else "",
        "daily": [[day, *(day_counts[name] for name in DAILY_OUTCOMES)] for day, day_counts in sorted(daily.items())],
    }


def render(summary: dict | None) -> str:
    if summary is None:
        return tr("No stop hook history yet. Configure hooks to track findings and fixes.")
    lines = [
        tr("Stop hooks ({0} to {1}, {2} runs across {3} sessions)").format(summary['first'][:10], summary['last'][:10], summary['runs'], summary['sessions']),
        tr("  Blocked {0}, passed {1}, released after three blocks {2}, advisory {3}").format(summary['blocks'], summary['passes'], summary['released'], summary['advisory']),
    ]
    if summary["blocked_sessions"]:
        share = summary["recovered_sessions"] * 100 // summary["blocked_sessions"]
        lines.append(tr("  Fixed within session: {1}/{0} ({2}%)").format(summary['blocked_sessions'], summary['recovered_sessions'], share))
    if summary["rules"]:
        lines.append(tr("  Most frequent blocks:"))
        for rule, entry in list(summary["rules"].items())[:12]:
            lines.append(tr("    {0}: {1} blocks, {2} findings, {3} later fixed").format(rule, entry['blocked'], entry['violations'], entry['fixed']))
    return "\n".join(lines)


FEEDBACK = "feedback"
STALE_DAYS = 60
SESSION_SPREAD = 3


def _days_between(first: str, last: str) -> float:
    try:
        start = datetime.fromisoformat(first)
        end = datetime.fromisoformat(last)
    except ValueError:
        return 0.0
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return (end - start).total_seconds() / 86400


def feedback(events: list[dict]) -> list[dict]:
    return [event for event in events if event.get("kind") == FEEDBACK]


def _attention_metrics(runs: list[dict]) -> dict:
    released: Counter[str] = Counter()
    sessions: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for event in runs:
        for rule, count in (event.get("rules") or {}).items():
            if event["outcome"] == "released":
                released[rule] += int(count)
            if str(event["outcome"]).startswith("block"):
                sessions[rule].add((str(event.get("agent") or "unknown"), str(event.get("session", ""))))
    return {
        "released": dict(released),
        "repeated": {rule: len(found) for rule, found in sessions.items() if len(found) >= SESSION_SPREAD},
        "longest": consecutive(runs),
    }


def attention(config: Config, events: list[dict], *, by_agent: bool = False) -> dict:
    from . import baseline, rules_verify

    runs = [event for event in events if event.get("outcome") and event.get("gate", "hook") == "hook"]
    stored = baseline.load(config.root)
    active = {rule for (rule, _, _) in (stored or {})}
    for event in events:
        outcome = str(event.get("outcome", ""))
        if event.get("gate", "hook") in ("hook", "edit", "commit") and (outcome.startswith("block") or outcome in ("edit-block", "edit-dedup")):
            active.update(event.get("rules") or {})
    span = _days_between(runs[0].get("at", ""), runs[-1].get("at", "")) if runs else 0.0
    quiet = [] if span < STALE_DAYS else [
        name for name, ids in rules_verify.diagnostic_ids(config).items() if ids.isdisjoint(active)
    ]
    found = {**_attention_metrics(runs), "quiet": quiet, "unproven": rules_verify.unproven(config), "span_days": round(span)}
    if by_agent:
        grouped: dict[str, list[dict]] = defaultdict(list)
        for event in runs:
            grouped[str(event.get("agent") or "unknown")].append(event)
        found["by_agent"] = {agent: _attention_metrics(group) for agent, group in sorted(grouped.items())}
    return found


def _render_attention_metrics(found: dict) -> list[str]:
    lines = []
    if found["released"]:
        lines.append(tr("  Released after three blocks. Review guidance or rule accuracy:"))
        lines += [tr("    {0} ({1} findings)").format(rule, count) for rule, count in found["released"].items()]
    if found["repeated"]:
        lines.append(tr("  Repeated in at least {0} sessions. Consider design or guidance changes:").format(SESSION_SPREAD))
        lines += [tr("    {0} ({1} sessions)").format(rule, count) for rule, count in found["repeated"].items()]
    if found["longest"]:
        lines.append(tr("  Repeated in a session:"))
        lines += [tr("    {0} ({1} checks)").format(rule, count) for rule, count in found["longest"].items()]
    return lines


def render_attention(found: dict) -> str:
    lines = [tr("Rules to review:"), *_render_attention_metrics(found)]
    for agent, metrics in found.get("by_agent", {}).items():
        lines.append(tr("{0}: {1}").format(f"  {agent}", "").rstrip())
        lines.extend(f"  {line}" for line in (_render_attention_metrics(metrics) or [tr("  None yet.")]))
    if found["quiet"]:
        lines.append(tr("  No blocks or baseline entries over {0} days:").format(found['span_days']))
        lines += [f"    {rule}" for rule in found["quiet"]]
    if found["unproven"]:
        lines.append(tr("  Missing bad examples:"))
        lines += [f"    {rule}" for rule in found["unproven"]]
    if len(lines) == 1:
        lines.append(tr("  None yet."))
    return "\n".join(lines)


def trial(config: Config, events: list[dict]) -> dict:
    summary = summarize(events)
    flagged = feedback(events)
    false_positives = sum(1 for event in flagged if event.get("false_positive"))
    blocks = summary["blocks"] if summary else 0
    weekly: dict[str, int] = defaultdict(int)
    for event in events:
        if event.get("gate", "hook") == "hook" and event.get("outcome") == "released":
            weekly[_week(str(event.get("at", "")))] += 1
    recovered = (summary["recovered_sessions"] * 100 // summary["blocked_sessions"]) if summary and summary["blocked_sessions"] else None
    return {
        "blocks": blocks,
        "false_positive_share": round(false_positives * 100 / blocks) if blocks and flagged else None,
        "worst_week_releases": max(weekly.values(), default=0),
        "recovered_share": recovered,
    }


def _week(at: str) -> str:
    try:
        year, week, _ = datetime.fromisoformat(at).isocalendar()
    except ValueError:
        return at[:10]
    return f"{year}-W{week:02d}"


def trial_items(found: dict) -> list[dict]:
    def status(ok: bool | None) -> str:
        return "no-data" if ok is None else ("good" if ok else "critical")

    share = found["false_positive_share"]
    releases = found["worst_week_releases"]
    recovered = found["recovered_share"]
    return [
        {"name": tr("False positive rate"), "target": tr("Below 10%"), "value": share, "unit": "%", "status": status(None if share is None else share < 10)},
        {"name": tr("Releases after three blocks"), "target": tr("At most two per week"), "value": releases, "unit": tr(" times"), "status": status(releases <= 2)},
        {"name": tr("Fixed in session"), "target": tr("Above 70%"), "value": recovered, "unit": "%", "status": status(None if recovered is None else recovered > 70)},
        {
            "name": tr("New rule trends and sources"),
            "target": tr("Fewer blocks in week two, at least three rules from corrections and two subsequently triggered"),
            "value": None, "unit": "", "status": "none",
            "note": tr("Review with vibe-engine stats --attention and vibe-engine rules."),
        },
    ]


def render_trial(found: dict) -> str:
    verdict = {"no-data": tr("No data"), "good": tr("Target met"), "critical": tr("Target missed")}
    share, releases, recovered, _ = trial_items(found)

    def percent(item: dict) -> str:
        return "-" if item["value"] is None else f"{item['value']}%"

    lines = [
        tr("Two-week trial:"),
        tr("  False positive rate below 10%: {0}, {1}").format(percent(share), verdict[share['status']]),
        tr("  At most two releases per week: peak {0}, {1}").format(releases['value'], verdict[releases['status']]),
        tr("  Fixed in session above 70%: {0}, {1}").format(percent(recovered), verdict[recovered['status']]),
        tr("  Review week-two trends and whether three corrections produced rules and two triggered. Use vibe-engine stats --attention and vibe-engine rules."),
    ]
    if found["blocks"] and found["false_positive_share"] is None:
        lines.append(tr("  No feedback yet. Use vibe-engine feedback RULE --false-positive --note ... or record a confirmed success with --note ok."))
    return "\n".join(lines)


def consecutive(runs: list[dict]) -> dict[str, int]:
    previous: dict[tuple[str, str], dict[str, int]] = {}
    longest: Counter[str] = Counter()
    for event in runs:
        session = str(event.get("session") or "")
        if not session:
            continue
        key = (str(event.get("agent") or "unknown"), session)
        before = previous.get(key, {})
        outcome = str(event.get("outcome", ""))
        names = (event.get("rules") or {}) if outcome.startswith("block") or outcome == "released" else {}
        current = {rule: before.get(rule, 0) + 1 for rule in names}
        previous[key] = current if outcome != "released" else {}
        for rule, length in current.items():
            longest[rule] = max(longest[rule], length)
    return {rule: length for rule, length in longest.most_common() if length > 1}


class Friction(TypedDict):
    edit_runs: int
    edit_blocks: int
    edit_block_share: float
    edit_dedups: int
    stop_runs: int
    stop_blocks: int
    sessions: int
    edit_blocks_per_session: float
    stop_blocks_per_session: float
    measured_runs: int
    output_chars: int
    estimated_tokens: int
    top_edit_rules: dict[str, int]


def _friction_outcome(event: dict) -> str:
    outcome = event.get("outcome")
    gate = event.get("gate")
    if not isinstance(outcome, str) or not outcome:
        return ""
    if outcome in ("edit-pass", "edit-block", "edit-dedup") and gate in (None, "edit"):
        return outcome
    if gate not in (None, "hook", "stop"):
        return ""
    return "stop-block" if outcome.startswith(("block", "config-error-")) or outcome == "stop-block" else "stop-pass"


def friction(events: list[dict]) -> Friction:
    runs: Counter[str] = Counter()
    session_runs: Counter[str] = Counter()
    sessions: set[tuple[str, str]] = set()
    edit_rules: Counter[str] = Counter()
    output_chars = measured_runs = 0
    for event in events:
        if not (outcome := _friction_outcome(event)):
            continue
        runs[outcome] += 1
        if session := event.get("session"):
            sessions.add((str(event.get("agent") or "unknown"), str(session)))
            session_runs[outcome] += 1
        if outcome == "edit-block":
            edit_rules.update((event.get("rules") or {}).keys())
        chars = event.get("output_chars")
        if type(chars) is int and chars >= 0:
            measured_runs += 1
            output_chars += chars
    edit_runs = runs["edit-pass"] + runs["edit-block"] + runs["edit-dedup"]
    return {
        "edit_runs": edit_runs,
        "edit_blocks": runs["edit-block"],
        "edit_block_share": 100 * runs["edit-block"] / edit_runs if edit_runs else 0.0,
        "edit_dedups": runs["edit-dedup"],
        "stop_runs": runs["stop-pass"] + runs["stop-block"],
        "stop_blocks": runs["stop-block"],
        "sessions": len(sessions),
        "edit_blocks_per_session": session_runs["edit-block"] / len(sessions) if sessions else 0.0,
        "stop_blocks_per_session": session_runs["stop-block"] / len(sessions) if sessions else 0.0,
        "measured_runs": measured_runs,
        "output_chars": output_chars,
        "estimated_tokens": round(output_chars / 2.5),
        "top_edit_rules": dict(sorted(edit_rules.items(), key=lambda item: (-item[1], item[0]))[:5]),
    }


def render_friction(found: Friction, *, detailed: bool = True) -> str:
    output = (
        tr("Recorded hook output: {0} characters, about {1} tokens.").format(found['output_chars'], found['estimated_tokens'])
        if found["measured_runs"] else tr("No character counts available for token estimation.")
    )
    lines = [
        tr("  Edit hooks: {0} runs, {1} blocks ({2:.1f}%), {3} duplicates suppressed.").format(found['edit_runs'], found['edit_blocks'], found['edit_block_share'], found['edit_dedups']),
        tr("  Mean blocks per session: edits {0:.2f}, stop {1:.2f}.").format(found['edit_blocks_per_session'], found['stop_blocks_per_session']),
        f"  {output}",
    ]
    if detailed:
        total_runs = found["edit_runs"] + found["stop_runs"]
        lines.insert(0, tr("Hook interruptions and output"))
        lines.append(tr("  Counts cover {0}/{1} runs. Estimate uses 2.5 characters per token.").format(found['measured_runs'], total_runs))
        if found["top_edit_rules"]:
            lines.append(tr("  Top five rules blocking edits"))
            lines.extend(tr("    {0}: {1} blocks").format(rule, count) for rule, count in found["top_edit_rules"].items())
    return "\n".join(lines)


def activity(events: list[dict]) -> dict:
    groups: dict[tuple[str, str], dict] = {}
    runs = [event for event in events if event.get("outcome")]
    for event in runs:
        gate = str(event.get("gate", "hook"))
        agent = str(event.get("agent") or "unknown")
        entry = groups.setdefault((gate, agent), {"gate": gate, "agent": agent, "runs": 0, "blocks": 0, "rules": {}})
        entry["runs"] += 1
        outcome = str(event["outcome"])
        blocked = outcome.startswith("block") or outcome == "edit-block"
        entry["blocks"] += int(blocked)
        for rule, amount in (event.get("rules") or {}).items():
            row = entry["rules"].setdefault(rule, {"hits": 0, "violations": 0, "blocks": 0})
            row["hits"] += 1
            row["violations"] += int(amount)
            row["blocks"] += int(blocked)
    usage = Counter((str(event.get("agent", "unknown")), str(event.get("source", "command")), str(event.get("skill") or event.get("command"))) for event in events if event.get("kind") in {"skill", "command-use"})
    return {
        "usage": [{"agent": agent, "source": source, "name": name, "count": count} for (agent, source, name), count in sorted(usage.items())],
        "groups": sorted(groups.values(), key=lambda entry: (entry["gate"], entry["agent"])),
        "friction": friction(events),
        "first": events[0].get("at", "") if events else "",
        "last": events[-1].get("at", "") if events else "",
    }


def render_activity(found: dict) -> str:
    lines = [tr("Local history (CI excluded)")]
    if found["first"] and found["last"]:
        lines.append(tr("  Retained from {0} to {1}").format(found['first'][:10], found['last'][:10]))
    for group in found["groups"]:
        lines.append(tr("  {0} / {1}: {2} runs").format(group['gate'], group['agent'], group['runs']))
        for name, rule in sorted(group["rules"].items()):
            lines.append(tr("    {0}: {1} triggers, {2} findings, {3} blocks").format(name, rule['hits'], rule['violations'], rule['blocks']))
    if found["usage"]:
        lines.append(tr("  Skill events and related commands:"))
        sources = {"agent": tr("Tool attempts"), "user": tr("Slash commands expanded"), "command": tr("Successful commands")}
        for item in found["usage"]:
            lines.append(tr("    {0} / {1} / {2}: {3} events").format(item['agent'], sources.get(item['source'], item['source']), item['name'], item['count']))
    lines.append(render_friction(found["friction"]))
    return "\n".join(lines)
