from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone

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
        return "还没有收工钩子的运行记录。agent 收工时钩子运行后，这里会显示拦截了什么、修好了多少。"
    lines = [
        f"收工钩子统计（{summary['first'][:10]} 到 {summary['last'][:10]}，共 {summary['runs']} 次运行、{summary['sessions']} 个会话）",
        f"  拦截 {summary['blocks']} 次；通过 {summary['passes']} 次；连续拦 3 次后放行 {summary['released']} 次；只提示没拦 {summary['advisory']} 次",
    ]
    if summary["blocked_sessions"]:
        share = summary["recovered_sessions"] * 100 // summary["blocked_sessions"]
        lines.append(f"  被拦过的 {summary['blocked_sessions']} 个会话里，{summary['recovered_sessions']} 个在同一会话内改好了（{share}%）")
    if summary["rules"]:
        lines.append("  拦得最多的规则：")
        for rule, entry in list(summary["rules"].items())[:12]:
            lines.append(f"    {rule}：拦 {entry['blocked']} 次，共 {entry['violations']} 处，之后修好 {entry['fixed']} 处")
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


def _attention_metrics(runs: list[dict]) -> tuple[dict, set[str]]:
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
    }, set(sessions)


def attention(config, events: list[dict], *, by_agent: bool = False) -> dict:
    from . import baseline, rules_verify

    runs = [event for event in events if event.get("outcome") and event.get("gate", "hook") == "hook"]
    metrics, blocked = _attention_metrics(runs)
    declared = [f"banned:{item.api}" for item in config.banned] + [f"boundary:{item.source}" for item in config.boundaries]
    stored = baseline.load(config.root)
    carrying = {rule for (rule, _, _) in (stored or {})}
    span = _days_between(runs[0].get("at", ""), runs[-1].get("at", "")) if runs else 0.0
    quiet = [] if span < STALE_DAYS else [
        rule for rule in declared if rule not in blocked and not any(name == rule or name.startswith(rule + ".") for name in carrying)
    ]
    found = {**metrics, "quiet": quiet, "unproven": rules_verify.unproven(config), "span_days": round(span)}
    if by_agent:
        grouped: dict[str, list[dict]] = defaultdict(list)
        for event in runs:
            grouped[str(event.get("agent") or "unknown")].append(event)
        found["by_agent"] = {agent: _attention_metrics(group)[0] for agent, group in sorted(grouped.items())}
    return found


def _render_attention_metrics(found: dict) -> list[str]:
    lines = []
    if found["released"]:
        lines.append("  连拦 3 次仍被放行（规则的“改用”可能没讲清楚，或规则本身有问题）：")
        lines += [f"    {rule}（{count} 处）" for rule, count in found["released"].items()]
    if found["repeated"]:
        lines.append(f"  在 {SESSION_SPREAD} 个以上会话里反复被拦（这是 agent 反复犯的错，考虑从设计上消除，或把“改用”写得更具体）：")
        lines += [f"    {rule}（{count} 个会话）" for rule, count in found["repeated"].items()]
    if found["longest"]:
        lines.append("  同一会话连续出现：")
        lines += [f"    {rule}（{count} 次检查）" for rule, count in found["longest"].items()]
    return lines


def render_attention(found: dict) -> str:
    lines = ["值得看一眼的规则：", *_render_attention_metrics(found)]
    for agent, metrics in found.get("by_agent", {}).items():
        lines.append(f"  {agent}：")
        lines.extend(f"  {line}" for line in (_render_attention_metrics(metrics) or ["  暂时没有。"]))
    if found["quiet"]:
        lines.append(f"  记录跨度 {found['span_days']} 天，一次没拦过、也没有存量（可以考虑删掉）：")
        lines += [f"    {rule}" for rule in found["quiet"]]
    if found["unproven"]:
        lines.append("  还没有 bad 示例，没人证明它能命中：")
        lines += [f"    {rule}" for rule in found["unproven"]]
    if len(lines) == 1:
        lines.append("  暂时没有。")
    return "\n".join(lines)


def trial(config, events: list[dict]) -> dict:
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
        {"name": "误拦比例", "target": "低于 10%", "value": share, "unit": "%", "status": status(None if share is None else share < 10)},
        {"name": "连拦 3 次后放行", "target": "每周不超过 2 次", "value": releases, "unit": "次", "status": status(releases <= 2)},
        {"name": "同一会话内改好", "target": "高于 70%", "value": recovered, "unit": "%", "status": status(None if recovered is None else recovered > 70)},
        {
            "name": "新规则的拦截趋势与来源",
            "target": "第二周拦截少于第一周，至少 3 条规则来自真实纠正且至少 2 条之后被拦过",
            "value": None, "unit": "", "status": "none",
            "note": "需要人工判断，参考 vibe-engine stats --attention 和 vibe-engine rules。",
        },
    ]


def render_trial(found: dict) -> str:
    verdict = {"no-data": "无数据", "good": "达标", "critical": "不达标"}
    share, releases, recovered, _ = trial_items(found)

    def percent(item: dict) -> str:
        return "-" if item["value"] is None else f"{item['value']}%"

    lines = [
        "两周试用对照：",
        f"  误拦比例低于 10%：{percent(share)}，{verdict[share['status']]}",
        f"  连拦 3 次放行每周不超过 2 次：最多的一周 {releases['value']} 次，{verdict[releases['status']]}",
        f"  被拦的会话在同一会话内改好的比例高于 70%：{percent(recovered)}，{verdict[recovered['status']]}",
        "  新规则第二周拦截次数低于第一周、至少 3 条来自真实纠正的规则且至少 2 条之后被拦过：这两条需要人判断，看 `vibe-engine stats --attention` 和 `vibe-engine rules`。",
    ]
    if found["blocks"] and found["false_positive_share"] is None:
        lines.append("  提示：没有任何反馈记录，所以无法判断误拦比例。发现误拦时运行 `vibe-engine feedback <规则> --false-positive --note '…'`；确认没有误拦也可以运行 `vibe-engine feedback <规则> --note 'ok'` 留一条。")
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
        "first": events[0].get("at", "") if events else "",
        "last": events[-1].get("at", "") if events else "",
    }


def render_activity(found: dict) -> str:
    lines = ["本机检出记录（不含 CI）"]
    if found["first"] and found["last"]:
        lines.append(f"  保留记录：{found['first'][:10]} 至 {found['last'][:10]}")
    for group in found["groups"]:
        lines.append(f"  {group['gate']} / {group['agent']}：{group['runs']} 次运行")
        for name, rule in sorted(group["rules"].items()):
            lines.append(f"    {name}：触犯 {rule['hits']} 次，共 {rule['violations']} 处，拦截 {rule['blocks']} 次")
    if found["usage"]:
        lines.append("  Skill 触发与相关命令调用：")
        sources = {"agent": "工具调用尝试", "user": "斜杠命令展开", "command": "成功执行的命令"}
        for item in found["usage"]:
            lines.append(f"    {item['agent']} / {sources.get(item['source'], item['source'])} / {item['name']}：{item['count']} 次")
    return "\n".join(lines)
