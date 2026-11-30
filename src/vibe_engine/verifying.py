from __future__ import annotations

import json
import time
from pathlib import Path

from . import evidence
from .config import CONFIG_NAME, Command, Config, ConfigError, load_config, parse_config
from .files import write_atomic
from .detect import FAST_SECONDS, VALIDATE_TIMEOUT
from .runner import OUTPUT_TAIL, _run_shell


def _tail(output: str) -> str:
    return "\n".join(output.strip().splitlines()[-OUTPUT_TAIL:])


def run(config: Config, name: str) -> tuple[bool, list[str]]:
    command = next((item for item in config.commands if item.name == name), None)
    if command is None:
        known = "、".join(item.name for item in config.commands) or "（还没有任何命令）"
        raise ConfigError(f"engine.toml 里没有名为 {name} 的 [[command]]。现有：{known}")
    before = evidence.digest(config, command) if command.verify else ""
    started = time.monotonic()
    code, output, timed_out = _run_shell(command.run, config.root, command.timeout)
    seconds = time.monotonic() - started
    passed = code == 0 and not timed_out
    lines = [f"运行 {command.name}：{command.run}", _tail(output)]
    problem = evidence.settle(config, command, before, passed, timed_out, output, seconds) if command.verify else None
    if timed_out:
        return False, [*lines, f"超过 {command.timeout} 秒没有结束，已终止。"]
    if code != 0:
        return False, [*lines, f"失败（退出码 {code}），没有写验证记录；针对同一内容的旧记录已作废。"]
    if problem:
        return False, [*lines, problem]
    if command.verify:
        return True, [*lines, f"通过（{seconds:.1f} 秒），已写验证记录：针对 {len(evidence.covered_files(config, command))} 个文件的当前内容。"]
    return True, [*lines, f"通过（{seconds:.1f} 秒）。这条命令没有 verify = true，所以不写验证记录。"]


def add(root: Path, name: str, run_text: str, files: list[str], feature: str) -> list[str]:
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
        return [f"没有加入：{why}。", _tail(output)]
    if evidence.digest(config, draft) != before:
        return [f"没有加入：{evidence.CHANGED_DURING_RUN}", _tail(output)]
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
        ok, lines = run(fresh, name)
        if not ok:
            if target.read_text(encoding="utf-8") == updated:
                write_atomic(target, original)
            return ["没有加入：验证命令在更新后的配置上未通过。", *lines]
    else:
        evidence.write(fresh, command, output, seconds, before)
    where = "agent 收工、提交、CI" if "hook" in gates else "提交、CI（太慢，不放进 agent 收工；收工时只核对验证记录）"
    return [f"已加入 {name}：用时 {seconds:.1f} 秒，会用于 {where}，并写了第一份验证记录。"]
