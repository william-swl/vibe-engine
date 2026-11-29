from __future__ import annotations

import json
import subprocess

from .. import astgrep
from ..config import Config
from ..model import Fix, Violation

CHUNK = 200
STDERR_TAIL = 400
UNSUPPORTED = (".zsh",)


def optional_args(config: Config) -> list[str]:
    return ["--enable=" + ",".join(config.shellcheck_enable)] if config.shellcheck_enable else []


def check(config: Config, files: list[str], sources: dict[str, list[str]]) -> tuple[list[Violation], list[str]]:
    targets = [name for name in files if not name.endswith(UNSUPPORTED)]
    if not targets:
        return [], []
    executable = astgrep.find_tool("shellcheck")
    if executable is None:
        return [], [astgrep.missing("shellcheck", "shellcheck-py", "shellcheck 检查")]
    found: list[Violation] = []
    errors: list[str] = []
    for start in range(0, len(targets), CHUNK):
        paths = [f"./{name}" for name in targets[start : start + CHUNK]]
        command = [executable, "-f", "json1", "-S", config.shellcheck_severity, *optional_args(config), *paths]
        try:
            finished = subprocess.run(command, cwd=config.root, capture_output=True, encoding="utf-8", errors="replace", check=False)
        except OSError as error:
            errors.append(f"shellcheck 无法启动：{error}")
            break
        if finished.returncode not in (0, 1):
            tail = (finished.stderr.strip() or finished.stdout.strip())[-STDERR_TAIL:]
            errors.append(f"shellcheck 运行失败（退出码 {finished.returncode}）：{tail}")
            continue
        try:
            items = json.loads(finished.stdout)["comments"] if finished.stdout.strip() else []
        except (ValueError, KeyError, TypeError):
            errors.append(f"shellcheck 输出无法解析：{finished.stdout[:200]}")
            continue
        for item in items:
            rel = astgrep.relative(item["file"])
            lines = sources.get(rel)
            if lines is None:
                continue
            row = item.get("line") or 1
            code = item["code"]
            text = lines[row - 1].strip() if 0 < row <= len(lines) else ""
            message = f"{item.get('message', '')}（https://www.shellcheck.net/wiki/SC{code}）"
            fixed = Fix("safe", "shellcheck 给出了修复补丁") if item.get("fix") else None
            found.append(Violation(f"shellcheck:SC{code}", rel, row, message, text, fixed))
    return found, errors
