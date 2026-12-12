from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import cache

from .messages import tr
from . import baseline, events, freeze
from .checks import doclinks
from .checks.shared import COMMENT_BAN, DOCSTRING_BAN, NO_SUPPRESSION
from .config import GATES, IMPORT_CYCLE, Config


@dataclass
class Row:
    rule: str
    enforced_by: str
    why: str
    instead: str
    baselined: int = 0
    blocked: int = 0
    last_blocked: str = ""
    example: str = "-"
    origin: str = field(default_factory=lambda: tr("This project"))
    gates: tuple[str, ...] = GATES


def _builtin(config: Config) -> list[Row]:
    rows = []
    if config.comment_ban:
        rows.append(Row(COMMENT_BAN, tr("Engine"), tr("Comments can go stale."), tr("Fix the underlying issue and express constraints as tests or rules.")))
    if config.docstrings != "allow":
        rows.append(Row(DOCSTRING_BAN, tr("Engine"), tr("Docstring policy: {0}.").format(config.docstrings), tr("Express API usage through names and types.")))
    if config.no_suppression:
        rows.append(Row(NO_SUPPRESSION, tr("Engine"), tr("Inline suppressions hide findings."), tr("Fix the cause.")))
    if config.import_cycles:
        rows.append(Row(IMPORT_CYCLE, tr("Engine (import graph)"), tr("Cyclic module dependency."), tr("Move shared contracts into a common dependency."), gates=("commit", "ci")))
    if config.ruff_enabled and "python" in config.languages:
        chosen = tr("Project configuration") if config.ruff_select is None else ",".join((*config.ruff_select, *config.ruff_extend_select))
        rows.append(Row("ruff:*", "ruff", tr("Enabled categories: {0}").format(chosen), tr("See the Ruff rule documentation.")))
    if config.shellcheck_enabled and "shell" in config.languages:
        rows.append(Row("shellcheck:*", "shellcheck", tr("Minimum severity: {0}").format(config.shellcheck_severity), tr("See the ShellCheck wiki.")))
    if config.mypy.enabled:
        rows.append(Row("mypy:*", "Mypy", tr("Check Python type contracts ({0}).").format(tr(', ').join(config.mypy.gates)), tr("See Mypy error codes."), gates=config.mypy.gates))
    if config.tsc.enabled:
        rows.append(Row("tsc:*", "TypeScript", tr("Check TypeScript contracts ({0}).").format(tr(', ').join(config.tsc.gates)), tr("Follow the compiler diagnostic."), gates=config.tsc.gates))
    if config.docs.enabled:
        rows.append(Row(doclinks.LINK, tr("Engine"), tr("Link targets must exist."), tr("Update the link or restore its target."), gates=doclinks.GATES))
        rows.append(Row(doclinks.ABSOLUTE, tr("Engine"), tr("Root links vary by renderer."), tr("Use a relative path after verifying the target."), gates=doclinks.GATES))
    return rows


def _declared(config: Config) -> list[Row]:
    rows = []
    for item in config.banned:
        name = f"banned:{item.api}"
        rows.append(
            Row(name, tr("Engine (ast-grep or syntax tree)"), item.why, item.instead, example=tr("Yes") if item.bad else tr("No"), origin=item.origin and tr("Shared: {0}").format(item.origin) or tr("This project"))
        )
    for boundary in config.boundaries:
        name = f"boundary:{boundary.source}"
        rows.append(
            Row(name, tr("Engine (dependency direction)"), boundary.why, boundary.instead, example=tr("Yes") if boundary.bad else tr("No"), origin=tr("Shared: {0}").format(boundary.origin) if boundary.origin else tr("This project"))
        )
    for frozen in freeze.active(config):
        rows.extend(Row(f"frozen:{path}", tr("Engine (stop and guard)"), frozen.why, frozen.instead, gates=("hook", "ci")) for path in frozen.paths)
    for command in config.commands:
        rows.append(Row(f"command:{command.name}", tr("Command ({0})").format(tr(', ').join(command.gates)), tr("Nonzero exit means failure: {0}").format(command.run), "-", gates=command.gates))
    return rows


def effective(config: Config) -> list[Row]:
    return [*_builtin(config), *_declared(config)]


def _matches(declared: str, rule: str) -> bool:
    if declared.endswith("*"):
        return rule.startswith(declared[:-1])
    return rule == declared or (declared.startswith("banned:") and rule.startswith(declared + "."))


def build(config: Config) -> list[Row]:
    rows = effective(config)
    exact = {row.rule: row for row in rows}
    prefixes = sorted((row for row in rows if row.rule.startswith("banned:") or row.rule.endswith("*")),
                      key=lambda row: -len(row.rule))

    @cache
    def owner(rule: str) -> Row | None:
        return exact.get(rule) or next((row for row in prefixes if _matches(row.rule, rule)), None)

    for (rule, _, _), amount in (baseline.load(config.root) or {}).items():
        if (row := owner(rule)) is not None:
            row.baselined += amount
    for event in events.load(config.root):
        outcome = str(event.get("outcome", ""))
        if not (outcome.startswith("block") or outcome == "edit-block"):
            continue
        for rule in event.get("rules") or {}:
            if (row := owner(rule)) is not None:
                row.blocked += 1
                row.last_blocked = max(row.last_blocked, str(event.get("at", ""))[:10])
    return sorted(rows, key=lambda row: (-row.blocked, row.rule))


def render_text(rows: list[Row]) -> str:
    if not rows:
        return tr("No enabled rules.")
    lines = []
    for row in rows:
        lines.append(tr("{0}  [{1}]  baseline {2}  blocked {3}").format(row.rule, row.enforced_by, row.baselined, row.blocked) + (tr(" (latest {0})").format(row.last_blocked) if row.last_blocked else "") + tr("  example {0}  source {1}").format(row.example, row.origin))
        lines.append(tr("    Why: {0}").format(row.why))
        if row.instead != "-":
            lines.append(tr("    Instead: {0}").format(row.instead))
    return "\n".join(lines)


def render_md(rows: list[Row]) -> str:
    head = tr("| Rule | Enforced by | Reason | Alternative | Baseline | Blocks | Last block | Example | Source |\n| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    body = []
    for row in rows:
        cells = (f"`{row.rule}`", row.enforced_by, row.why, row.instead, row.baselined, row.blocked, row.last_blocked or "-", row.example, row.origin)
        escaped = [str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>") for value in cells]
        body.append("| " + " | ".join(escaped) + " |")
    return "\n".join([head, *body])


def render_json(rows: list[Row]) -> str:
    return json.dumps([row.__dict__ for row in rows], ensure_ascii=False, indent=2)
