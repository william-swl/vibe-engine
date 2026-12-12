from __future__ import annotations

from collections import Counter

from . import term
from .messages import tr
from .config import BASELINE_NAME
from .model import Violation
from .runner import Result

LIMIT = 60
RULE_LIMIT = 12
NOTICE_LIMIT = 3
COMPACT_RULE_LOCATIONS = 6
COMPACT_COMMAND_TAIL = 20


def _compact_violations(violations: list[Violation]) -> list[str]:
    grouped: dict[str, list[Violation]] = {}
    for violation in violations:
        grouped.setdefault(violation.rule, []).append(violation)
    lines = []
    for rule, entries in grouped.items():
        locations = tr(", ").join(f"{violation.path}:{violation.line}" for violation in entries[:COMPACT_RULE_LOCATIONS])
        lines.append(tr("{0} [{1}] {2} findings: {3}").format(locations, rule, len(entries), entries[0].message))
    if lines:
        lines.append(tr("Run vibe-engine check --verbose for details."))
    return lines


def _violation_lines(result: Result, show_all: bool, no_limit: bool, *, color: bool) -> list[str]:
    lines = []
    shown = result.violations if show_all else result.new
    visible = shown if show_all or no_limit else shown[:LIMIT]
    previous_path = ""
    for violation in visible:
        if previous_path and violation.path != previous_path:
            lines.append("")
        previous_path = violation.path
        location = term.style(f"{violation.path}:{violation.line}", "bold", color=color)
        rule = term.style(f"[{violation.rule}]", "cyan", color=color)
        lines.append(f"{location} {rule} {violation.message}")
        if violation.fingerprint:
            lines.append(term.style(f"    {violation.fingerprint}", "dim", color=color))
        allowed = result.allowed.get(violation.key, 0)
        if allowed and not show_all:
            lines.append(tr("    (Baseline allows {0} identical lines. Limit exceeded.)").format(allowed))
    if not show_all and not no_limit and len(shown) > LIMIT:
        lines.append(
            tr("… {0} more findings not shown. Use --no-limit to list every new finding, --all to include baseline entries, "
               "--format json for tooling, or vibe-engine report for an HTML page.").format(len(shown) - LIMIT)
        )
    if shown:
        by_rule = Counter(violation.rule for violation in shown).most_common(RULE_LIMIT)
        lines.append(tr("By rule: ") + tr(", ").join(f"{rule} ×{amount}" for rule, amount in by_rule))
    return lines


def _command_lines(result: Result, *, compact: bool, color: bool) -> list[str]:
    lines = []
    if compact and result.commands:
        passed = sum(command.ok for command in result.commands)
        lines.append(tr("Commands: {0}/{1} passed (static {2:.2f}s, commands {3:.2f}s)").format(passed, len(result.commands), result.static_seconds, result.command_seconds))
    for command in result.commands:
        if command.selection:
            lines.append(command.selection)
        if command.reused_evidence:
            lines.append(tr("Command {0}: {1}").format(command.name, command.output))
            continue
        if compact and command.ok:
            continue
        status_text = tr("Passed") if command.ok else tr("Timed out") if command.timed_out else tr("Failed")
        status = term.style(status_text, "green" if command.ok else "red", color=color)
        source = tr(", sharing {0} (cumulative)").format(command.shared_from) if command.shared_from else ""
        lines.append(tr("Command {0} {1} ({2:.2f}s{3})").format(command.name, status, command.seconds, source))
        if not command.ok:
            lines.append(f"    {command.run}")
            output = command.output.splitlines()
            lines.extend(f"    {line}" for line in (output[-COMPACT_COMMAND_TAIL:] if compact else output))
        elif command.output:
            lines.append(f"    {command.output.splitlines()[-1]}")
    if result.commands and not compact:
        lines.append(tr("Static checks {0:.2f}s, commands {1:.2f}s.").format(result.static_seconds, result.command_seconds))
    return lines


def render(result: Result, show_all: bool = False, *, compact: bool = False, no_limit: bool = False) -> str:
    color = False if compact else term.use_color()
    lines = [term.style(tr("Warning: {0}").format(warning), "yellow", color=color) for warning in result.warnings]
    lines.extend(_compact_violations(result.new) if compact and not show_all else _violation_lines(result, show_all, no_limit, color=color))
    for error in result.errors:
        lines.append(term.style(tr("Checker error: {0}").format(error), "red", color=color))
    for notice in result.notices[:NOTICE_LIMIT]:
        lines.append(tr("Note: {0}").format(notice))
    if len(result.notices) > NOTICE_LIMIT:
        lines.append(tr("{0} further notices.").format(len(result.notices) - NOTICE_LIMIT))
    lines.extend(_command_lines(result, compact=compact, color=color))
    if result.rewrote:
        lines.append(tr("Removed {0} baseline entries. Commit {1} too.").format(result.loose, BASELINE_NAME))
    elif result.loose and result.gate in ("commit", "ci"):
        lines.append(tr("The baseline has {0} extra entries. Run vibe-engine check and stage {1}.").format(result.loose, BASELINE_NAME))
    if result.new and not result.has_baseline:
        lines.append(tr("No baseline yet. Run vibe-engine baseline to record existing findings."))
    status = term.style(tr("Passed") if result.ok else tr("Failed checks"), "green" if result.ok else "red", color=color)
    summary = tr("{0}: {1} new findings, {2} in baseline").format(status, len(result.new), sum(result.allowed.values()))
    if not compact or not result.commands:
        passed = sum(command.ok for command in result.commands)
        summary += tr(", {0}/{1} commands passed").format(passed, len(result.commands))
    lines.append(summary + tr("."))
    return "\n".join(lines)
