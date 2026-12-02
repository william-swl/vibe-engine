from __future__ import annotations

import json
import os
import subprocess
import sys

from .. import engine_dir
from ..config import Config
from ..model import Fix, Violation

CHUNK = 400


def check(config: Config, sources: dict[str, list[str]]) -> tuple[list[Violation], str | None]:
    if not sources:
        return [], None
    names = sorted(sources)
    found: list[Violation] = []
    for start in range(0, len(names), CHUNK):
        part, error = _check(config, sources, names[start : start + CHUNK])
        if error:
            return [], error
        found += part
    return found, None


def _check(config: Config, sources: dict[str, list[str]], paths: list[str]) -> tuple[list[Violation], str | None]:
    command = [sys.executable, "-m", "ruff", "check", "--output-format", "json", "--exit-zero", "--force-exclude", "--no-fix"]
    if (admin := engine_dir.managed_admin(config.root)) is not None:
        command += ["--cache-dir", str(admin / "vibe-engine-ruff-cache")]
    if config.ruff_select == ():
        command += ["--config", "lint.select=[]"]
    elif config.ruff_select is not None:
        command += ["--select", ",".join(config.ruff_select)]
    if config.ruff_extend_select:
        command += ["--extend-select", ",".join(config.ruff_extend_select)]
    try:
        finished = subprocess.run([*command, "--", *paths], cwd=config.root, capture_output=True, encoding="utf-8", errors="replace", check=False)
    except OSError as error:
        return [], f"ruff 无法启动：{error}"
    try:
        items = json.loads(finished.stdout) if finished.stdout.strip() else []
    except json.JSONDecodeError:
        items = None
    if finished.returncode != 0 or items is None:
        detail = (finished.stderr.strip() or finished.stdout.strip())[-2000:]
        return [], f"ruff 运行失败：{detail}"
    root = os.path.realpath(config.root)
    found = []
    for item in items:
        rel = os.path.relpath(os.path.realpath(item["filename"]), root).replace(os.sep, "/")
        lines = sources.get(rel)
        if lines is None:
            continue
        row = (item.get("location") or {}).get("row") or 1
        text = lines[row - 1].strip() if 0 < row <= len(lines) else ""
        code = item.get("code") or "syntax-error"
        fix = item.get("fix")
        applicability = fix.get("applicability") if isinstance(fix, dict) else None
        fixed = Fix("safe" if applicability == "safe" else "unsafe", fix.get("message") or "") if applicability else None
        found.append(Violation(f"ruff:{code}", rel, row, item.get("message", ""), text, fixed))
    return found, None
