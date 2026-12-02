from __future__ import annotations

import json
import os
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
from .guard import LINTER_CONFIGS, _may_grow, _totals
from .model import Violation
from .runner import Result, run_check, run_files

MAX_BLOCKS = 3
BLOCK = 2
BRIEF_MESSAGE = 220
BRIEF_BUDGET = 2200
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


def brief(result: Result, tamper: Tamper | None = None, extra_lines: list[str] | None = None) -> str:
    extra = [*(tamper.lines() if tamper else []), *(extra_lines or [])]
    head_line = (
        f"vibe-engine 检查未通过：本轮改动关联的检查有 {len(result.new)} 处新增违规。"
        if result.new
        else "vibe-engine 检查未通过。"
    )
    lines = [head_line, *extra]
    used = len(head_line) + len(GUIDANCE) + sum(len(line) for line in extra)
    left = 0
    listed = 0
    for (rule, _), found in _group(result.new):
        message = found[0].message
        locations = ", ".join(f"{violation.path}:{violation.line}" for violation in found[:LOCATIONS])
        more = f" 等共 {len(found)} 处" if len(found) > LOCATIONS else ""
        block = [f"[{rule}] {len(found)} 处：{locations}{more}", f"    {_short(message)}"]
        fixable = [violation for violation in found if violation.fix and violation.fix.safe]
        if fixable:
            block.append(f"    其中 {len(fixable)} 处可以自动修复：运行 `vibe-engine fix --rule {rule}`")
        text = "\n".join(block)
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
) -> None:
    rules = dict(Counter(violation.rule for violation in result.new)) if result else {}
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
    return 0


SESSION_LIMIT = 2000
SESSION_RULES = 12


def session_summary(config: Config) -> str:
    rows = [row for row in rules_table.build(config) if row.rule.startswith(("banned:", "boundary:", "frozen:"))]
    lines = ["vibe-engine：本仓的检查规则（agent 收工时自动运行，不过会被拦）。"]
    used = len(lines[0])
    shown = 0
    for row in rows:
        text = f"- {row.rule}：{_short(row.why, 90)} 改用：{_short(row.instead, 110)}"
        if shown >= SESSION_RULES or used + len(text) > SESSION_LIMIT - 400:
            break
        lines.append(text)
        used += len(text)
        shown += 1
    if len(rows) > shown:
        lines.append(f"- 其余 {len(rows) - shown} 条规则：运行 `vibe-engine rules` 查看。")
    commands = [command for command in config.commands if "hook" in command.gates]
    if commands:
        lines.append("- 收工时还会运行：" + "、".join(command.name for command in commands) + "。")
    if config.comment_ban:
        lines.append("- 本仓禁止注释；不要用 noqa、@ts-ignore、eslint-disable 之类的屏蔽。")
    lines.append("- 不要为了过检查去改 engine.toml 或 .engine/baseline.json；确实要放宽先问用户。")
    if config.mypy.enabled:
        lines.append("本仓启用了 Mypy。使用可能为空的值前，先把它缩窄为非空类型。")
    if config.ruff_enabled and any(code.startswith("ANN") for code in (*(config.ruff_select or ()), *config.ruff_extend_select)):
        lines.append("为函数参数和公开函数返回值标注具体类型。")
    if config.development_plans is not None:
        lines.append(development_plans.instructions(config.development_plans))
    return "\n".join(lines)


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
    if resolved is not None and target_root is not None and git_workflow.can_resolve_conflict(target_root, resolved):
        return
    target_config = load_config(target_root) if target_root is not None else None
    if target_config is not None and target_config.git_workflow.mode != "off":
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
    target = fields.get("file_path") or fields.get("notebook_path")
    path = cwd / target if isinstance(target, str) and target else None
    session_id = payload.get("session_id")
    try:
        _prepare_write(cwd, path, fields, session_id if isinstance(session_id, str) else "")
    except (ConfigError, OSError) as error:
        print(f"vibe-engine 写入前检查：{error}", file=sys.stderr)
        return BLOCK
    return 0


def _edited_path(payload: dict, root: Path) -> str | None:
    tool_input = payload.get("tool_input")
    target = tool_input.get("file_path") if isinstance(tool_input, dict) else None
    if not isinstance(target, str) or not target:
        return None
    resolved = Path(target) if Path(target).is_absolute() else Path(payload.get("cwd") or root) / target
    try:
        return resolved.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


def edit(raw: str) -> int:
    started = time.monotonic()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0
    root = find_root(Path(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()))
    if root is None:
        return 0
    try:
        config = load_config(root)
    except ConfigError:
        return 0
    rel = _edited_path(payload, root)
    if not config.hook_on_edit or rel is None or not config.in_scope(rel) or not (root / rel).is_file():
        return 0
    try:
        result = run_files(config, {rel})
    except ConfigError as error:
        print(f"vibe-engine：跳过本次编辑检查：{error}", file=sys.stderr)
        return 0
    session = str(payload.get("session_id") or "")
    if result.errors or not result.has_baseline or not result.new:
        _record(root, detect_agent({"hook_event_name": "PostToolUse", **payload}), session, "edit-pass", result, {rel}, started=started, gate="edit")
        return 0
    _record(root, detect_agent({"hook_event_name": "PostToolUse", **payload}), session, "edit-block", result, {rel}, started=started, gate="edit")
    print(brief(result), file=sys.stderr)
    return BLOCK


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

    def record(self, outcome: str, result: Result | None, changed: set[str] | None, fixed: dict[str, int] | None = None) -> None:
        _log(self.raw, self.agent, outcome)
        _record(self.root, self.agent, self.session, outcome, result, changed, fixed, self.started)


def _check_error(stop_session: _StopSession, error: ConfigError, source: str) -> int:
    blocks = int(stop_session.state.get("blocks", 0)) + 1
    if blocks > MAX_BLOCKS:
        _log(stop_session.raw, stop_session.agent, "config-released")
        statefiles.remove(stop_session.state_file)
        notice = f"vibe-engine：{source} 一直无法加载，已连续拦截 {MAX_BLOCKS} 次，本次放行：{_short(str(error), 160)}"
        print(notice, file=sys.stderr)
        print(json.dumps({"systemMessage": notice}, ensure_ascii=False))
        return 0
    _save_state(stop_session.state_file, {"blocks": blocks, "rules": {}})
    _log(stop_session.raw, stop_session.agent, f"config-error-{blocks}")
    print(f"vibe-engine：{error}", file=sys.stderr)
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
    linter_paths = sorted(path for path in frozen_paths if Path(path).name in LINTER_CONFIGS)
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
        fixes = run_check(config, "hook", with_commands=False, only=editable, with_mypy=False).new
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
        stop_session.record(outcome, result, changed, fixed)
        statefiles.remove(stop_session.state_file)
        notes = (advice, tamper.note(), linter_note, _receipt(config, result, changed, time.monotonic() - stop_session.started))
        note = " ".join(part for part in notes if part)
        print(json.dumps({"systemMessage": note}, ensure_ascii=False) if note else "{}")
        return 0
    blocks = int(stop_session.state.get("blocks", 0)) + 1
    if blocks > MAX_BLOCKS:
        stop_session.record("released", result, changed)
        statefiles.remove(stop_session.state_file)
        notice = " ".join(filter(None, (_released(result, tamper, len(unverified)), linter_note)))
        print(notice, file=sys.stderr)
        print(json.dumps({"systemMessage": notice}, ensure_ascii=False))
        return 0
    fixed = _fixed_since(stop_session.state.get("rules", {}), current)
    _save_state(stop_session.state_file, {"blocks": blocks, "rules": current})
    stop_session.record(f"block-{blocks}", result, changed, fixed)
    print(brief(result, tamper, stale_lines(unverified)), file=sys.stderr)
    if linter_note:
        print(linter_note, file=sys.stderr)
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
