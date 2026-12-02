from __future__ import annotations

from collections import Counter

from .config import BASELINE_NAME
from .runner import Result

LIMIT = 60
RULE_LIMIT = 12
NOTICE_LIMIT = 3


def _violation_lines(result: Result, show_all: bool) -> list[str]:
    lines = []
    shown = result.violations if show_all else result.new
    for violation in shown[:LIMIT]:
        lines.append(f"{violation.path}:{violation.line} [{violation.rule}] {violation.message}")
        if violation.fingerprint:
            lines.append(f"    {violation.fingerprint}")
        allowed = result.allowed.get(violation.key, 0)
        if allowed and not show_all:
            lines.append(f"    （同样的一行在基线内允许 {allowed} 处，现在超出）")
    if len(shown) > LIMIT:
        lines.append(f"… 其余 {len(shown) - LIMIT} 处未显示。")
    if shown:
        by_rule = Counter(violation.rule for violation in shown).most_common(RULE_LIMIT)
        lines.append("按规则：" + "，".join(f"{rule} ×{amount}" for rule, amount in by_rule))
    return lines


def _command_lines(result: Result) -> list[str]:
    lines = []
    for command in result.commands:
        status = "通过" if command.ok else "超时" if command.timed_out else "失败"
        source = f"，共享 {command.shared_from}（用例累计）" if command.shared_from else ""
        lines.append(f"命令 {command.name} {status}（{command.seconds:.2f} 秒{source}）")
        if not command.ok:
            lines.append(f"    {command.run}")
            lines.extend(f"    {line}" for line in command.output.splitlines())
        elif command.output:
            lines.append(f"    {command.output.splitlines()[-1]}")
    if result.commands:
        lines.append(f"耗时：静态检查 {result.static_seconds:.2f} 秒，命令阶段 {result.command_seconds:.2f} 秒。")
    return lines


def render(result: Result, show_all: bool = False) -> str:
    lines = [f"警告：{warning}" for warning in result.warnings]
    lines.extend(_violation_lines(result, show_all))
    for error in result.errors:
        lines.append(f"检查器出错：{error}")
    for notice in result.notices[:NOTICE_LIMIT]:
        lines.append(f"提示：{notice}")
    if len(result.notices) > NOTICE_LIMIT:
        lines.append(f"提示：另有 {len(result.notices) - NOTICE_LIMIT} 条同类提示。")
    lines.extend(_command_lines(result))
    if result.rewrote:
        lines.append(f"基线已更新（收紧 {result.loose} 处），请一并提交 {BASELINE_NAME}。")
    elif result.loose and result.gate in ("commit", "ci"):
        lines.append(f"基线比现状宽松 {result.loose} 处：在本地运行 `vibe-engine check` 收紧，再暂存 {BASELINE_NAME} 后提交。")
    if result.new and not result.has_baseline:
        lines.append("还没有基线。旧仓首次接入：运行 `vibe-engine baseline` 记录存量，之后只拦新增。")
    status = "通过" if result.ok else "未通过"
    passed = sum(1 for command in result.commands if command.ok)
    lines.append(
        f"{status}：新增违规 {len(result.new)} 处，基线内存量 {sum(result.allowed.values())} 处，"
        f"命令 {passed}/{len(result.commands)} 通过。"
    )
    return "\n".join(lines)
