from __future__ import annotations

import json
import subprocess

from ..messages import tr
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
        return [], [astgrep.missing("shellcheck", "shellcheck-py", tr("shellcheck check"))]
    found: list[Violation] = []
    errors: list[str] = []
    for start in range(0, len(targets), CHUNK):
        paths = [f"./{name}" for name in targets[start : start + CHUNK]]
        command = [executable, "-f", "json1", "-S", config.shellcheck_severity, *optional_args(config), *paths]
        try:
            finished = subprocess.run(command, cwd=config.root, capture_output=True, encoding="utf-8", errors="replace", check=False)
        except OSError as error:
            errors.append(tr("Cannot start shellcheck: {0}").format(error))
            break
        if finished.returncode not in (0, 1):
            tail = (finished.stderr.strip() or finished.stdout.strip())[-STDERR_TAIL:]
            errors.append(tr("shellcheck failed (exit {0}): {1}").format(finished.returncode, tail))
            continue
        try:
            items = json.loads(finished.stdout)["comments"] if finished.stdout.strip() else []
        except (ValueError, KeyError, TypeError):
            errors.append(tr("Cannot parse shellcheck output: {0}").format(finished.stdout[:200]))
            continue
        for item in items:
            rel = astgrep.relative(item["file"])
            lines = sources.get(rel)
            if lines is None:
                continue
            row = item.get("line") or 1
            code = item["code"]
            text = lines[row - 1].strip() if 0 < row <= len(lines) else ""
            message = tr("{0} ({1})").format(item.get('message', ''), f'https://www.shellcheck.net/wiki/SC{code}')
            fixed = Fix("safe", tr("shellcheck supplied a patch")) if item.get("fix") else None
            found.append(Violation(f"shellcheck:SC{code}", rel, row, message, text, fixed))
    return found, errors
