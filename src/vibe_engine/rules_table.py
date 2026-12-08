from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache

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
    origin: str = "本仓"
    gates: tuple[str, ...] = GATES


def _builtin(config: Config) -> list[Row]:
    rows = []
    if config.comment_ban:
        rows.append(Row(COMMENT_BAN, "引擎", "注释不可执行、容易过时。", "先把注释辩解的做法改对，约束写成测试或规则。"))
    if config.docstrings != "allow":
        rows.append(Row(DOCSTRING_BAN, "引擎", f"docstring 受限（{config.docstrings}）。", "接口用法用命名和类型表达。"))
    if config.no_suppression:
        rows.append(Row(NO_SUPPRESSION, "引擎", "就地屏蔽让问题不再被任何检查看见。", "修复根因。"))
    if config.import_cycles:
        rows.append(Row(IMPORT_CYCLE, "引擎（导入图）", "模块之间存在循环依赖。", "把共享契约移到双方都能依赖的模块。", gates=("commit", "ci")))
    if config.ruff_enabled and "python" in config.languages:
        chosen = "仓内配置" if config.ruff_select is None else ",".join((*config.ruff_select, *config.ruff_extend_select))
        rows.append(Row("ruff:*", "ruff", f"启用的类别：{chosen}", "见 ruff 对应规则的文档。"))
    if config.shellcheck_enabled and "shell" in config.languages:
        rows.append(Row("shellcheck:*", "shellcheck", f"最低严重度：{config.shellcheck_severity}", "见 shellcheck wiki。"))
    if config.mypy.enabled:
        rows.append(Row("mypy:*", "Mypy", f"检查 Python 类型契约（{'、'.join(config.mypy.gates)}）。", "见 Mypy 错误代码文档。", gates=config.mypy.gates))
    if config.tsc.enabled:
        rows.append(Row("tsc:*", "TypeScript", f"检查 TypeScript 类型契约（{'、'.join(config.tsc.gates)}）。", "按编译器诊断修复类型错误。", gates=config.tsc.gates))
    if config.docs.enabled:
        rows.append(Row(doclinks.LINK, "引擎", "文档链接的目标必须存在。", "更新链接或恢复目标。", gates=doclinks.GATES))
        rows.append(Row(doclinks.ABSOLUTE, "引擎", "根路径链接的含义随渲染器而变。", "确认目标后使用相对路径。", gates=doclinks.GATES))
    return rows


def _declared(config: Config) -> list[Row]:
    rows = []
    for item in config.banned:
        name = f"banned:{item.api}"
        rows.append(
            Row(name, "引擎（ast-grep 或语法树）", item.why, item.instead, example="有" if item.bad else "没有", origin=item.origin and f"共享：{item.origin}" or "本仓")
        )
    for boundary in config.boundaries:
        name = f"boundary:{boundary.source}"
        rows.append(
            Row(name, "引擎（依赖方向）", boundary.why, boundary.instead, example="有" if boundary.bad else "没有", origin=f"共享：{boundary.origin}" if boundary.origin else "本仓")
        )
    for frozen in freeze.active(config):
        rows.extend(Row(f"frozen:{path}", "引擎（收工、guard）", frozen.why, frozen.instead, gates=("hook", "ci")) for path in frozen.paths)
    for command in config.commands:
        rows.append(Row(f"command:{command.name}", f"命令（{'、'.join(command.gates)}）", f"退出码非 0 即失败：{command.run}", "-", gates=command.gates))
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
        return "没有启用任何规则。"
    lines = []
    for row in rows:
        lines.append(f"{row.rule}  [{row.enforced_by}]  存量 {row.baselined}  被拦 {row.blocked}" + (f"（最近 {row.last_blocked}）" if row.last_blocked else "") + f"  示例 {row.example}  来源 {row.origin}")
        lines.append(f"    为什么：{row.why}")
        if row.instead != "-":
            lines.append(f"    改用：{row.instead}")
    return "\n".join(lines)


def render_md(rows: list[Row]) -> str:
    head = "| 规则 | 由谁强制 | 为什么 | 改用 | 存量 | 被拦 | 最近被拦 | 示例 | 来源 |\n| --- | --- | --- | --- | --- | --- | --- | --- | --- |"
    body = []
    for row in rows:
        cells = (f"`{row.rule}`", row.enforced_by, row.why, row.instead, row.baselined, row.blocked, row.last_blocked or "-", row.example, row.origin)
        escaped = [str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>") for value in cells]
        body.append("| " + " | ".join(escaped) + " |")
    return "\n".join([head, *body])


def render_json(rows: list[Row]) -> str:
    return json.dumps([row.__dict__ for row in rows], ensure_ascii=False, indent=2)
