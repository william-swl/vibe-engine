from __future__ import annotations

import json
import os
import shlex
import time
from pathlib import Path

from . import evidence, touch
from .config import CONFIG_NAME, Command, Config, ConfigError, load_config, parse_config
from .detect import FAST_SECONDS, VALIDATE_TIMEOUT
from .files import write_atomic
from .runner import OUTPUT_TAIL, _run_shell

COMPACT_TAIL = 20
COMPACT_SUMMARY_LIMIT = 160


def _tail(output: str, *, compact: bool = False) -> str:
    limit = COMPACT_TAIL if compact else OUTPUT_TAIL
    return "\n".join(output.strip().splitlines()[-limit:])


def run(config: Config, name: str, *, compact: bool = False) -> tuple[bool, list[str]]:
    command = next((item for item in config.commands if item.name == name), None)
    if command is None:
        known = "、".join(item.name for item in config.commands) or "（还没有任何命令）"
        raise ConfigError(f"engine.toml 里没有名为 {name} 的 [[command]]。现有：{known}")
    before = evidence.digest(config, command) if command.verify else ""
    started = time.monotonic()
    code, output, timed_out = _run_shell(command.run, config.root, command.timeout)
    seconds = time.monotonic() - started
    passed = code == 0 and not timed_out
    problem = evidence.settle(config, command, before, passed, timed_out, output, seconds) if command.verify else None
    lines = [f"运行 {command.name}：{command.run}", _tail(output, compact=compact)]
    if timed_out:
        return False, [*lines, f"超过 {command.timeout} 秒没有结束，已终止。"]
    if code != 0:
        return False, [*lines, f"失败（退出码 {code}），没有写验证记录；针对同一内容的旧记录已作废。"]
    if problem:
        return False, [*lines, problem]
    status = f"通过（{seconds:.1f} 秒）"
    if command.verify:
        status += f"，已写验证记录：针对 {len(evidence.covered_files(config, command))} 个文件的当前内容。"
    else:
        status += "。这条命令没有 verify = true，所以不写验证记录。"
    if compact:
        summary = "".join(output.rstrip().splitlines()[-1:]).strip()[:COMPACT_SUMMARY_LIMIT]
        return True, [f"{command.name} {status}", summary]
    return True, [*lines, status]


def add(root: Path, name: str, run_text: str, files: list[str], feature: str, *, compact: bool = False) -> list[str]:
    config = load_config(root)
    if any(item.name == name for item in config.commands):
        raise ConfigError(f"已经有名为 {name} 的 [[command]]")
    if not files:
        raise ConfigError("--files 至少写一个：说明改了哪些文件要重新验证")
    draft = Command(name=name, run=run_text, files=tuple(files), verify=True)
    before = evidence.digest(config, draft)
    if not before:
        return [f"没有加入：{evidence.no_coverage(draft)}"]
    started = time.monotonic()
    code, output, timed_out = _run_shell(run_text, root, VALIDATE_TIMEOUT)
    seconds = time.monotonic() - started
    if timed_out or code != 0:
        why = f"超过 {VALIDATE_TIMEOUT} 秒没有结束" if timed_out else f"现在就不通过（退出码 {code}）"
        return [f"没有加入：{why}。", _tail(output, compact=compact)]
    if evidence.digest(config, draft) != before:
        return [f"没有加入：{evidence.CHANGED_DURING_RUN}", _tail(output, compact=compact)]
    gates = ["hook", "commit", "ci"] if seconds <= FAST_SECONDS else ["commit", "ci"]
    block = [
        "[[command]]",
        f"name = {json.dumps(name, ensure_ascii=False)}",
        *([f"feature = {json.dumps(feature, ensure_ascii=False)}"] if feature else []),
        f"run = {json.dumps(run_text, ensure_ascii=False)}",
        f"gates = [{', '.join(json.dumps(gate) for gate in gates)}]",
        f"timeout = {max(60, min(600, int(seconds * 3) + 30))}",
        f"files = [{', '.join(json.dumps(item) for item in files)}]",
        "verify = true",
    ]
    target = root / CONFIG_NAME
    original = target.read_text(encoding="utf-8")
    updated = original.rstrip("\n") + "\n\n" + "\n".join(block) + "\n"
    parse_config(updated, root)
    write_atomic(target, updated)
    fresh = load_config(root)
    command = next(item for item in fresh.commands if item.name == name)
    if evidence.matches(command, CONFIG_NAME):
        ok, lines = run(fresh, name, compact=compact)
        if not ok:
            if target.read_text(encoding="utf-8") == updated:
                write_atomic(target, original)
            return ["没有加入：验证命令在更新后的配置上未通过。", *lines]
    else:
        evidence.write(fresh, command, output, seconds, before)
    where = "agent 收工、提交、CI" if "hook" in gates else "提交、CI（太慢，不放进 agent 收工；收工时只核对验证记录）"
    return [f"已加入 {name}：用时 {seconds:.1f} 秒，会用于 {where}，并写了第一份验证记录。"]


def _query_paths(root: Path, paths: list[str] | None) -> set[str] | None:
    if paths is None:
        dirty = touch.dirty(root)
        return None if dirty is None else set(dirty)
    base = Path(os.path.abspath(root))
    found: set[str] = set()
    for path in paths:
        target = base / path
        try:
            relative = Path(os.path.abspath(target)).relative_to(base)
        except ValueError:
            try:
                relative = target.resolve().relative_to(base.resolve())
            except (OSError, RuntimeError, ValueError) as error:
                raise ConfigError(f"--path 必须指向仓库内的文件：{path}") from error
        found.add(relative.as_posix())
    return found


def needed(config: Config, paths: list[str] | None = None, *, verbose: bool = False) -> list[str]:
    touched = _query_paths(config.root, paths)
    lines: list[str] = []
    pending = False
    for command in config.commands:
        if not command.verify or (touched is not None and not any(evidence.matches(command, rel) for rel in touched)):
            continue
        label = f"{command.name}（{command.feature}）" if command.feature else command.name
        if evidence.is_fresh(config, command):
            if verbose:
                lines.append(f"{label}：已覆盖且有效")
            continue
        if command.defer_to_commit:
            lines.append(f"{label}：提交时自动验证")
        else:
            lines.append(f"{label}：待验证 → vibe-engine verify {shlex.quote(command.name)}")
        pending = True
    if not pending:
        lines.append("当前改动没有待验证的功能命令。")
    return lines
