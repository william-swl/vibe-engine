from __future__ import annotations

import json
import os
import shlex
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import (
    agents,
    baseline,
    development_plans,
    doctor,
    events,
    evidence,
    fixing,
    freeze,
    git_workflow,
    loosening,
    rules_table,
    statefiles,
    touch,
)
from .config import BASELINE_NAME, CONFIG_NAME, Config, ConfigError, find_root, load_config
from .guard import _may_grow, _totals, tool_config
from .languages.python import SYNTAX_RULES
from .model import Violation
from .runner import Result, run_check, run_files

MAX_BLOCKS = 3
BLOCK = 2
BRIEF_MESSAGE = 220
BRIEF_BUDGET = 2200
EDIT_BRIEF_BUDGET = 600
EDIT_LOCATIONS = 3
LOCATIONS = 6
LOG_ENV = "VIBE_ENGINE_HOOK_LOG"
GUIDANCE = "只改上面列出的问题；不要用注释、noqa、@ts-ignore、eslint-disable 绕过，不要改 engine.toml 和 .engine/baseline.json。"


def detect_agent(payload: dict) -> str:
    if "turn_id" in payload:
        return "codex"
    if payload.get("hook_event_name") in {"Stop", "PostToolUse"} or "CLAUDE_PROJECT_DIR" in os.environ:
        return "claude"
    if "CODEX_HOME" in os.environ:
        return "codex"
    return "unknown"


def is_background(payload: dict, agent: str) -> bool:
    message = payload.get("last_assistant_message")
    return (
        agent == "codex"
        and not payload.get("transcript_path")
        and isinstance(message, str)
        and message.lstrip().startswith('{"suggestions"')
    )


def _state_path(root: Path, session: str) -> Path | None:
    return statefiles.path(root, session, "state")


def _load_state(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(path: Path | None, state: dict) -> None:
    statefiles.save(path, json.dumps(state))


def _log(raw: str, agent: str, outcome: str) -> None:
    target = os.environ.get(LOG_ENV)
    if not target:
        return
    record = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "agent": agent, "outcome": outcome, "payload": raw}
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        return


def _short(text: str, limit: int = BRIEF_MESSAGE) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _group(violations: list[Violation]) -> list[tuple[tuple[str, str], list[Violation]]]:
    groups: dict[tuple[str, str], list[Violation]] = {}
    for violation in violations:
        key = (violation.rule, violation.message if violation.rule.startswith(("engine:", "docs:")) else "")
        groups.setdefault(key, []).append(violation)
    return sorted(groups.items(), key=lambda item: -len(item[1]))


class Tamper:
    def __init__(self, unrecorded: list[str], recorded: list[str], grown: list[str]) -> None:
        self.unrecorded = unrecorded
        self.recorded = recorded
        self.grown = grown

    @property
    def blocking(self) -> bool:
        return bool(self.unrecorded or self.grown)

    @property
    def count(self) -> int:
        return len(self.unrecorded) + len(self.grown)

    def lines(self) -> list[str]:
        lines = []
        if self.unrecorded:
            lines.append(f"[engine:loosening] 本轮放宽了 {len(self.unrecorded)} 项检查，没有对应的 [[loosened]] 记录：")
            lines += [f"    {item}" for item in self.unrecorded[:LOCATIONS]]
            lines.append(
                "    用户没有明确要求放宽就恢复原样；确实要放宽，在 engine.toml 末尾加 [[loosened]]，"
                "what 写上面那一行原文，why 写理由，date 写今天的日期。"
            )
        if self.grown:
            lines.append("[engine:loosening] 基线增长了，基线只能收紧：修掉这些违规，不要记进基线。")
            lines += [f"    {item}" for item in self.grown[:LOCATIONS]]
        return lines

    def note(self) -> str | None:
        if not self.recorded:
            return None
        return "vibe-engine：本轮放宽了检查（已有 [[loosened]] 记录）：" + "；".join(self.recorded[:LOCATIONS]) + "。"


def _before_text(guarded: dict | None, root: Path, name: str) -> str | None:
    if guarded is not None and name in guarded:
        return guarded[name]
    return loosening.git_show(root, name)


def tampering(root: Path, guarded: dict | None, config: Config, before: Config | None) -> Tamper:
    items = loosening.diff(before, config) if before else []
    grown = []
    base_text = _before_text(guarded, root, BASELINE_NAME)
    now = baseline.load(root)
    if before and base_text is not None and now is not None:
        try:
            was = _totals(baseline.parse(base_text), None)
        except ConfigError:
            was = Counter()
        for (rule, fingerprint), amount in sorted(_totals(now, before, after=config).items()):
            previous = was.get((rule, fingerprint), 0)
            if amount > previous and not _may_grow(rule, before, config, set()):
                grown.append(f"[{rule}] {previous} → {amount} 处：{fingerprint}")
    return Tamper(loosening.unrecorded(items, before, config), loosening.recorded(items, before, config), grown)


def stale_lines(stale: list) -> list[str]:
    lines = []
    for command in stale:
        name = f"（{command.feature}）" if command.feature else ""
        lines.append(f"[engine:unverified] 改了 {command.name}{name} 相关的文件，还没有针对当前内容的验证记录：运行 `vibe-engine verify {command.name}`。")
    return lines


def edit_brief(violations: list[Violation]) -> tuple[str, set[str]]:
    if not violations:
        return "", set()
    groups: dict[str, list[Violation]] = {}
    for violation in violations:
        groups.setdefault(violation.rule, []).append(violation)
    lines = [f"vibe-engine 编辑拦截（{_short(violations[0].path, 120)}）："]
    remaining = EDIT_BRIEF_BUDGET - len(lines[0]) - 24
    shown = set()
    for rule, found in sorted(groups.items()):
        locations = ", ".join(f"L{line}" for line in sorted({item.line for item in found})[:EDIT_LOCATIONS])
        prefix = f"[{_short(rule, 120)}] {locations}："
        if len(prefix) + 16 > remaining:
            continue
        text = prefix + _short(found[0].message, min(140, remaining - len(prefix) - 1))
        lines.append(text)
        remaining -= len(text) + 1
        shown.add(rule)
    if len(shown) < len(groups):
        lines.append(f"… 另有 {len(groups) - len(shown)} 条规则")
    return "\n".join(lines), shown


def _fix_hint(violations: list[Violation]) -> str:
    fixable = fixing.safe_fixes(violations)
    if not fixable:
        return ""
    args = ["vibe-engine", "fix"]
    for rule in sorted({violation.rule for violation in fixable}):
        args.extend(("--rule", rule))
    paths = sorted({violation.path for violation in fixable})
    if len(paths) <= 4:
        for path in paths:
            args.extend(("--path", f"./{path}" if path.startswith("-") else path))
    return f"其中 {len(fixable)} 处可自动修复，一条命令全部修完：`{shlex.join(args)}`。"


def brief(result: Result, tamper: Tamper | None = None, extra_lines: list[str] | None = None) -> str:
    extra = [*(tamper.lines() if tamper else []), *(extra_lines or [])]
    head_line = (
        f"vibe-engine 检查未通过：本轮改动关联的检查有 {len(result.new)} 处新增违规。"
        if result.new
        else "vibe-engine 检查未通过。"
    )
    lines = [head_line, *extra]
    hint = _fix_hint(result.new)
    used = len(head_line) + len(GUIDANCE) + len(hint) + sum(len(line) for line in extra)
    left = 0
    listed = 0
    for (rule, _), found in _group(result.new):
        message = found[0].message
        locations = ", ".join(f"{violation.path}:{violation.line}" for violation in found[:LOCATIONS])
        more = f" 等共 {len(found)} 处" if len(found) > LOCATIONS else ""
        text = f"[{rule}] {len(found)} 处：{locations}{more}\n    {_short(message)}"
        if used + len(text) > BRIEF_BUDGET and listed:
            left += len(found)
            continue
        lines.append(text)
        listed += 1
        used += len(text)
    if left:
        lines.append(f"… 另有 {left} 处在其他规则里，运行 `vibe-engine check` 看全部。")
    for command in result.commands:
        if not command.ok and not command.timed_out:
            tail = " | ".join(_short(line, 160) for line in command.output.splitlines()[-8:] if line.strip())
            lines.append(f"命令 {command.name} 失败（{command.seconds:.2f} 秒；{_short(command.run, 100)}）：{tail}")
    lines += [f"检查器出错：{_short(error, 160)}" for error in result.errors]
    if hint:
        lines.append(hint)
    lines.append(GUIDANCE)
    return "\n".join(lines)


def _advice(result: Result, has_baseline: bool, nothing_blocks: bool) -> str | None:
    notes = []
    if not has_baseline and result.new:
        notes.append(
            f"本仓还没有基线，收工检查只提示不拦截：本轮改动涉及 {len(result.new)} 处违规。"
            "运行 `vibe-engine baseline` 记录存量后，才会拦截新增违规。"
        )
    for error in result.errors:
        notes.append(f"检查器出错，本次没有检查：{_short(error, 160)}")
    for command in result.commands:
        if command.timed_out:
            notes.append(f"命令 {command.name} 超时，本次没有等它：{_short(command.run, 100)}")
    return " ".join(notes) if notes and nothing_blocks else None


def _receipt(config: Config, result: Result, changed: set[str] | None, seconds: float) -> str | None:
    if config.hook_receipt == "never":
        return None
    if config.hook_receipt == "changes" and not changed:
        return None
    files = "未知" if changed is None else str(len(changed))
    passed = sum(1 for command in result.commands if command.ok)
    parts = [f"vibe-engine：本轮改了 {files} 个文件，新增违规 {len(result.new)} 处"]
    if result.commands:
        parts.append(f"命令 {passed}/{len(result.commands)} 通过")
        parts.extend(command.selection for command in result.commands if command.selection)
    return "，".join(parts) + f"（{seconds:.1f} 秒）。"


def _released(result: Result, tamper: Tamper, unverified: int = 0) -> str:
    counts = Counter(violation.rule for violation in result.new)
    if unverified:
        counts["engine:unverified"] = unverified
    if tamper.blocking:
        counts["engine:loosening"] = tamper.count
    left = "；".join(f"{rule} {count} 处" for rule, count in counts.most_common(6))
    failed = "、".join(command.name for command in result.commands if not command.ok and not command.timed_out)
    detail = "，".join(part for part in (left and f"没解决的规则：{left}", failed and f"失败的命令：{failed}") if part)
    return f"vibe-engine：已连续拦截 {MAX_BLOCKS} 次仍未通过，本次放行。提交关卡和 CI 仍会拦住这些问题。{detail}"


def _record(
    root: Path,
    agent: str,
    session: str,
    outcome: str,
    result: Result | None,
    touched: set[str] | None,
    fixed: dict[str, int] | None = None,
    started: float | None = None,
    gate: str = "hook",
    output_chars: int = 0,
) -> None:
    rules = dict(Counter(
        "frozen:*" if gate == "edit" and violation.rule.startswith("frozen:") else violation.rule
        for violation in result.new
    )) if result else {}
    events.record(
        root,
        {
            "agent": agent,
            "session": session[:8],
            "outcome": outcome,
            "touched": None if touched is None else len(touched),
            "new": len(result.new) if result else 0,
            "rules": rules,
            "fixed": fixed or {},
            "gate": gate,
            "output_chars": output_chars,
            "ms": None if started is None else round((time.monotonic() - started) * 1000),
            "command_ms": {command.name: round(command.seconds * 1000) for command in result.commands} if result else {},
        },
    )


def _fixed_since(previous: dict, current: dict) -> dict:
    return {rule: count - current.get(rule, 0) for rule, count in previous.items() if count - current.get(rule, 0) > 0}


def prompt(raw: str) -> int:
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        return 0
    root = find_root(Path(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()))
    if root is None:
        return 0
    session = str(payload.get("session_id") or "")
    touch.save(root, session)
    statefiles.remove(_state_path(root, session))
    with statefiles.locked(statefiles.path(root, session, "edit-seen")) as seen:
        statefiles.remove(seen)
    return 0


SESSION_LIMIT = 2000
SESSION_RULES = 12


def _session_workflow(config: Config) -> list[str]:
    lines = []
    workflow = config.git_workflow
    if workflow.mode != "off":
        base = _short(workflow.base, 80)
        remote = _short(workflow.remote, 80)
        lines.append(
            f"- 本仓启用了 Git 工作流（{workflow.mode} 模式，基准 {remote}/{base}）："
            f"修改代码前先在功能分支/工作树开发，若在 {base} 分支先运行 `vibe-engine git start <分支名>`。"
        )
    if config.init_commit_msg:
        lines.append("- 提交标题须符合格式：<type>[(scope)]: <摘要>（type 取 feat/fix/docs/refactor/test/chore/revert）。")
    automatic = sum("hook" in command.gates for command in config.commands)
    if automatic:
        lines.append(f"- 收工时会自动运行 {automatic} 项关联检查命令。")
    manual = [command.name for command in config.commands if command.verify and "hook" not in command.gates and not command.defers_hook_evidence]
    if manual:
        selection = "、".join(manual)
        names = selection if len(selection) <= 280 else "清单见 `vibe-engine verify --needed`"
        lines.append(f"- 相关文件有改动时需主动运行 `vibe-engine verify`：{names}。")
    return lines


def session_summary(config: Config) -> str:
    lines = ["vibe-engine：本仓的检查规则（agent 收工时自动运行，不过会被拦）。", *_session_workflow(config)]
    if config.comment_ban:
        lines.append("- 本仓禁止注释；不要用 noqa、@ts-ignore、eslint-disable 之类的屏蔽。")
    lines.append("- 不要为了过检查去改 engine.toml 或 .engine/baseline.json；确实要放宽先问用户。")
    if config.mypy.enabled:
        lines.append("本仓启用了 Mypy。使用可能为空的值前，先把它缩窄为非空类型。")
    if config.ruff_enabled and any(code.startswith("ANN") for code in (*(config.ruff_select or ()), *config.ruff_extend_select)):
        lines.append("为函数参数和公开函数返回值标注具体类型。")
    if config.development_plans is not None:
        lines.append(development_plans.instructions(config.development_plans))
    rows = [row for row in rules_table.build(config) if row.rule.startswith(("banned:", "boundary:", "frozen:"))]
    used = sum(len(line) + 1 for line in lines)
    shown = 0
    for row in rows[:SESSION_RULES]:
        text = f"- {row.rule}：{_short(row.why, 90)} 改用：{_short(row.instead, 110)}"
        if used + len(text) > SESSION_LIMIT - 70:
            break
        lines.append(text)
        used += len(text) + 1
        shown += 1
    if len(rows) > shown:
        lines.append(f"- 其余 {len(rows) - shown} 条规则：运行 `vibe-engine rules` 查看。")
    reminder = ""
    if (config.root / CONFIG_NAME).is_file() and doctor.commit_gate(config.root)["status"] == "inactive":
        reminder = "\n本地 Git 提交钩子尚未激活，请运行 vibe-engine init --yes 激活。"
    text = "\n".join(lines)
    budget = SESSION_LIMIT - len(reminder)
    return (text if len(text) <= budget else text[: budget - 1] + "…") + reminder


def session(raw: str) -> int:
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        return 0
    root = find_root(Path(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()))
    if root is None:
        return 0
    try:
        config = load_config(root)
    except ConfigError:
        return 0
    print(session_summary(config))
    return 0


def _prepare_write(cwd: Path, path: Path | None, fields: dict, session_id: str) -> None:
    resolved = path.resolve() if path is not None else None
    target_root = find_root(resolved.parent if resolved is not None else cwd)
    target_config = load_config(target_root) if target_root is not None else None
    if target_config is not None and target_config.git_workflow.mode != "off":
        if resolved is not None and git_workflow.can_resolve_conflict(target_config.root, resolved):
            return
        git_workflow.prepare(target_config, session_id)
    if path is not None:
        plan_root = find_root(path.parent) or target_root or find_root(cwd)
        if plan_root is not None:
            config = target_config if target_config is not None and plan_root == target_root else load_config(plan_root)
            development_plans.prepare(config, path, fields)


def prepare(raw: str) -> int:
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "PreToolUse":
        return 0
    cwd = Path(payload.get("cwd") or os.getcwd())
    tool_input = payload.get("tool_input")
    fields = tool_input if isinstance(tool_input, dict) else {}
    path = _tool_path(cwd, fields, notebook=True)
    session_id = payload.get("session_id")
    try:
        _prepare_write(cwd, path, fields, session_id if isinstance(session_id, str) else "")
    except (ConfigError, OSError) as error:
        print(f"vibe-engine 写入前检查：{error}", file=sys.stderr)
        return BLOCK
    return 0


def _tool_path(cwd: Path, fields: dict, *, notebook: bool = False) -> Path | None:
    target = fields.get("file_path") or (fields.get("notebook_path") if notebook else None)
    return cwd / target if isinstance(target, str) and target else None


def _hard_edit_rule(rule: str) -> bool:
    return (
        rule.startswith(("banned:", "boundary:", "frozen:", "ruff:E9"))
        or rule == "engine:no-suppression"
        or rule in SYNTAX_RULES
    )


def _edit_notice(root: Path, session: str, rel: str, violations: list[Violation]) -> tuple[str, list[Violation]]:
    with statefiles.locked(statefiles.path(root, session, "edit-seen")) as target:
        seen = _load_state(target)
        previous = seen.get(rel, [])
        known = {rule for rule in previous if isinstance(rule, str)} if isinstance(previous, list) else set()
        text, shown = edit_brief([item for item in violations if item.rule not in known])
        current = ({item.rule for item in violations} & known) | shown
        if current != known:
            if current:
                seen[rel] = sorted(current)
            else:
                seen.pop(rel, None)
            _save_state(target, seen)
    return text, [item for item in violations if item.rule in shown]


def _edit_findings(config: Config, rel: str) -> tuple[Result | None, list[Violation]]:
    frozen = freeze.violations({rel}, config)
    result = run_files(config, {rel}) if config.in_scope(rel) and (config.root / rel).is_file() else None
    if result is None:
        if not frozen:
            return None, []
        result = Result("edit", [], [], Counter(), 0, False, False, [], [])
    findings = result.new if result.has_baseline and not result.errors else []
    violations = [*findings, *frozen]
    if config.hook_on_edit == "hard":
        violations = [item for item in violations if _hard_edit_rule(item.rule)]
    result.new = violations
    return result, violations


def edit(raw: str) -> int:
    started = time.monotonic()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0
    cwd = Path(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    tool_input = payload.get("tool_input")
    path = _tool_path(cwd, tool_input if isinstance(tool_input, dict) else {})
    if path is None:
        return 0
    try:
        resolved = path.resolve()
        root = find_root(resolved.parent)
        if root is None:
            return 0
        config = load_config(root)
    except (ConfigError, OSError):
        return 0
    if config.hook_on_edit == "off":
        return 0
    rel = resolved.relative_to(root).as_posix()
    session = str(payload.get("session_id") or "")
    agent = detect_agent({"hook_event_name": "PostToolUse", **payload})
    try:
        result, violations = _edit_findings(config, rel)
    except ConfigError as error:
        notice = f"vibe-engine：跳过本次编辑检查：{error}"
        print(notice, file=sys.stderr)
        _record(root, agent, session, "edit-pass", None, {rel}, started=started, gate="edit", output_chars=len(notice) + 1)
        return 0
    text, shown = _edit_notice(root, session, rel, violations)
    if result is None:
        return 0
    outcome = "edit-block" if text else "edit-dedup" if violations else "edit-pass"
    if text:
        print(text, file=sys.stderr)
        result.new = shown
    _record(root, agent, session, outcome, result, {rel}, started=started, gate="edit", output_chars=len(text) + bool(text))
    return BLOCK if text else 0


def skill(raw: str) -> int:
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    event = payload.get("hook_event_name")
    if event == "PreToolUse" and payload.get("tool_name") == "Skill":
        fields = payload.get("tool_input")
        name = fields.get("skill") if isinstance(fields, dict) else None
        source = "agent"
    elif event == "UserPromptExpansion" and payload.get("expansion_type") == "slash_command":
        name = payload.get("command_name")
        source = "user"
    else:
        return 0
    if name not in agents.SKILL_NAMES:
        return 0
    cwd = payload.get("cwd")
    root = find_root(Path(cwd) if isinstance(cwd, str) else Path.cwd())
    if root is not None and (root / agents.skill_path(agents.CLAUDE, name)).is_file():
        events.record(root, {"kind": "skill", "agent": "claude", "source": source, "skill": name})
    return 0


@dataclass
class _StopSession:
    raw: str
    agent: str
    root: Path
    session: str
    state_file: Path | None
    state: dict
    started: float

    def record(
        self,
        outcome: str,
        result: Result | None,
        changed: set[str] | None,
        fixed: dict[str, int] | None = None,
        *,
        output_chars: int = 0,
    ) -> None:
        _log(self.raw, self.agent, outcome)
        _record(self.root, self.agent, self.session, outcome, result, changed, fixed, self.started, output_chars=output_chars)


def _system_message(note: str) -> int:
    text = json.dumps({"systemMessage": note}, ensure_ascii=False) if note else "{}"
    print(text)
    return len(text) + 1 if note else 0


def _check_error(stop_session: _StopSession, error: ConfigError, source: str) -> int:
    blocks = int(stop_session.state.get("blocks", 0)) + 1
    if blocks > MAX_BLOCKS:
        statefiles.remove(stop_session.state_file)
        notice = f"vibe-engine：{source} 一直无法加载，已连续拦截 {MAX_BLOCKS} 次，本次放行：{_short(str(error), 160)}"
        print(notice, file=sys.stderr)
        stop_session.record("config-released", None, None, output_chars=len(notice) + 1 + _system_message(notice))
        return 0
    _save_state(stop_session.state_file, {"blocks": blocks, "rules": {}})
    notice = f"vibe-engine：{error}"
    print(notice, file=sys.stderr)
    stop_session.record(f"config-error-{blocks}", None, None, output_chars=len(notice) + 1)
    return BLOCK


def _stop_root(start: Path, session: str) -> Path | None:
    start = start.resolve()
    for candidate in (start, *start.parents):
        if (candidate / CONFIG_NAME).is_file():
            return candidate
        if _before_text(touch.guarded_before(candidate, session), candidate, CONFIG_NAME) is not None:
            return candidate
    return None


def _stop_payload(raw: str) -> dict:
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _stop_policy(
    root: Path, config: Config, before: Config | None, changed: set[str] | None
) -> tuple[list[Violation], set[str], str]:
    frozen_paths = changed if changed is not None else set(touch.dirty(root) or {})
    linter_paths = sorted(path for path in frozen_paths if tool_config(path, before, config))
    linter_note = (
        f"本轮改了工具配置 {'、'.join(linter_paths)}，请评审其对检查范围和严格度的影响。"
        if linter_paths else ""
    )
    frozen = freeze.violations(frozen_paths, *((before, config) if before is not None else (config,)))
    misplaced_plans = development_plans.violations(loosening.plan_config(before, config), frozen_paths)
    editable = (changed or set()) - {item.path for item in frozen}
    return frozen + misplaced_plans, editable, linter_note


def _run_stop_checks(config: Config, changed: set[str] | None, editable: set[str]) -> Result:
    if config.hook_autofix and editable:
        fixes = run_check(config, "hook", with_commands=False, only=editable, with_mypy=False, with_tsc=False).new
        fixing.apply(config, fixes, paths=sorted(editable))
    return run_check(config, "hook", only=changed)


def _finish_stop(
    stop_session: _StopSession,
    config: Config,
    result: Result,
    tamper: Tamper,
    changed: set[str] | None,
    policy_violations: bool,
    linter_note: str,
) -> int:
    unverified = evidence.stale(config, changed, {command.name for command in result.commands if command.ok})
    current = dict(Counter(violation.rule for violation in result.new))
    if tamper.blocking:
        current["engine:loosening"] = tamper.count
    if unverified:
        current["engine:unverified"] = len(unverified)
    failed = [command for command in result.commands if not command.ok and not command.timed_out]
    has_baseline = result.has_baseline
    blocking = bool((result.new and has_baseline) or policy_violations or failed or tamper.blocking or unverified)
    if not blocking:
        fixed = _fixed_since(stop_session.state.get("rules", {}), current)
        advice = _advice(result, has_baseline, nothing_blocks=True)
        outcome = "advisory" if advice else "pass"
        statefiles.remove(stop_session.state_file)
        notes = (advice, tamper.note(), linter_note, _receipt(config, result, changed, time.monotonic() - stop_session.started))
        note = " ".join(part for part in notes if part)
        stop_session.record(outcome, result, changed, fixed, output_chars=_system_message(note))
        return 0
    blocks = int(stop_session.state.get("blocks", 0)) + 1
    if blocks > MAX_BLOCKS:
        statefiles.remove(stop_session.state_file)
        notice = " ".join(filter(None, (_released(result, tamper, len(unverified)), linter_note)))
        print(notice, file=sys.stderr)
        stop_session.record("released", result, changed, output_chars=len(notice) + 1 + _system_message(notice))
        return 0
    fixed = _fixed_since(stop_session.state.get("rules", {}), current)
    _save_state(stop_session.state_file, {"blocks": blocks, "rules": current})
    text = brief(result, tamper, stale_lines(unverified))
    if linter_note:
        text += f"\n{linter_note}"
    print(text, file=sys.stderr)
    stop_session.record(f"block-{blocks}", result, changed, fixed, output_chars=len(text) + 1)
    return BLOCK


def stop(raw: str) -> int:
    started = time.monotonic()
    payload = _stop_payload(raw)
    agent = detect_agent(payload)
    if is_background(payload, agent):
        _log(raw, agent, "background")
        print("{}")
        return 0
    start = payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    session = str(payload.get("session_id") or "")
    root = _stop_root(Path(start), session)
    if root is None:
        _log(raw, agent, "no-engine")
        print("{}")
        return 0
    state_file = _state_path(root, session)
    state = _load_state(state_file)
    if not state and payload.get("stop_hook_active") is True:
        state = {"blocks": MAX_BLOCKS}
    stop_session = _StopSession(raw, agent, root, session, state_file, state, started)
    try:
        if not (root / CONFIG_NAME).is_file():
            raise ConfigError(f"{CONFIG_NAME} 已丢失，请恢复该文件。")
        config = load_config(root)
    except ConfigError as error:
        return _check_error(stop_session, error, CONFIG_NAME)
    changed = touch.touched(root, session)
    guarded = touch.guarded_before(root, session)
    before = loosening.config_from(_before_text(guarded, root, CONFIG_NAME), root, loosening.reader_at("HEAD", guarded))
    try:
        if _before_text(guarded, root, BASELINE_NAME) is not None and not (root / BASELINE_NAME).is_file():
            raise ConfigError(f"{BASELINE_NAME} 已丢失，请恢复该文件。")
        tamper = tampering(root, guarded, config, before)
    except ConfigError as error:
        return _check_error(stop_session, error, BASELINE_NAME)
    if changed is not None and not changed and not tamper.blocking and not evidence.stale(config, changed, set()):
        stop_session.record("idle", None, changed)
        statefiles.remove(state_file)
        print("{}")
        return 0
    policy_violations, editable, linter_note = _stop_policy(root, config, before, changed)
    try:
        result = _run_stop_checks(config, changed, editable)
    except ConfigError as error:
        return _check_error(stop_session, error, BASELINE_NAME)
    result.violations += policy_violations
    result.new += policy_violations
    return _finish_stop(stop_session, config, result, tamper, changed, bool(policy_violations), linter_note)
