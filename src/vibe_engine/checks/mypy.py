from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from ..messages import tr
from .. import engine_dir
from ..config import Config, under
from ..files import python_inputs
from ..model import Violation

PREFIX = "mypy:"
LEGACY_LINE = re.compile(r"(.+?)(?::(-?\d+)(?::\d+(?::-?\d+:\d+)?)?)?: (error|note): (.*?)(?:\s+\[([\w-]+)\])?$")
CONFIG_NOTE = re.compile(r".+: note: unused section\(s\): .+")
RULE_CODE = re.compile(r"[a-z0-9-]+")


def command(config: Config) -> tuple[str, ...]:
    if config.mypy.command:
        return config.mypy.command
    for bin_dir in (".venv/bin", "venv/bin"):
        python = f"{bin_dir}/python"
        if (config.root / python).is_file() and (config.root / bin_dir / "mypy").is_file():
            return (python, "-m", "mypy")
    return (shutil.which("mypy") or "mypy",)


def version(config: Config) -> str | None:
    try:
        result = subprocess.run(
            [*command(config), "--version"], cwd=config.root, capture_output=True, encoding="utf-8", errors="replace", timeout=10, check=False,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"^mypy (\S+)", result.stdout)
    return match[1] if result.returncode == 0 and match else None


def _parse(output: str, legacy: bool) -> list[tuple[str, int, str, str]]:
    errors = []
    for line in output.splitlines():
        if not line.strip() or CONFIG_NOTE.fullmatch(line):
            continue
        row: object
        if legacy:
            match = LEGACY_LINE.fullmatch(line)
            if match is None:
                raise ValueError(line)
            file, row_text, severity, message, code = match.groups()
            row = int(row_text) if row_text is not None else 0
        else:
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError(line)
            file, row, severity, message, code = (item.get(key) for key in ("file", "line", "severity", "message", "code"))
        if severity == "note":
            continue
        if severity != "error" or not isinstance(file, str) or not file or type(row) is not int or row < -1:
            raise ValueError(line)
        if not isinstance(message, str) or (code is not None and (not isinstance(code, str) or (code and not RULE_CODE.fullmatch(code)))):
            raise ValueError(line)
        errors.append((file, row, message, code or "misc"))
    return errors


def _run(config: Config, env: dict[str, str], argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, cwd=config.root, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=config.mypy.timeout, check=False,
    )


def _violations(
    root: Path, files: set[str], errors: list[tuple[str, int, str, str]],
) -> tuple[list[Violation], str | None]:
    found = []
    lines: dict[str, list[str]] = {}
    root = root.resolve()
    for file, row, message, code in errors:
        rel = Path(os.path.relpath(os.path.abspath(root / file), root)).as_posix()
        if rel not in files:
            rel = Path(os.path.relpath((root / file).resolve(), root)).as_posix()
            if rel not in files:
                continue
        if row <= 0:
            found.append(Violation(f"{PREFIX}{code}", rel, 1, message, message))
            continue
        try:
            if rel not in lines:
                lines[rel] = (root / rel).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as error:
            return [], tr("Cannot read file for Mypy diagnostic: {0}").format(error)
        if row > len(lines[rel]):
            return [], tr("Mypy diagnostic beyond end of file: {0}:{1}").format(rel, row)
        found.append(Violation(f"{PREFIX}{code}", rel, row, message, lines[rel][row - 1].strip()))
    return found, None


def _cache_args(root: Path, snapshot: bool) -> list[str]:
    if snapshot:
        return ["--cache-dir", os.devnull]
    admin = engine_dir.managed_admin(root)
    return ["--cache-dir", str(admin / "vibe-engine-mypy-cache")] if admin is not None else []


def check(
    config: Config, files: set[str], env: dict[str, str], snapshot: bool,
) -> tuple[list[Violation], str | None, list[str]]:
    sources = files if config.mypy.targets_from_paths else python_inputs(config)
    targets = [name for name in config.mypy.targets if any(under(path, name) for path in sources)]
    if not targets:
        return [], None, []
    argv = [*command(config), *_cache_args(config.root, snapshot)]
    try:
        result = _run(config, env, [*argv, "--output", "json", "--", *targets])
        legacy = result.returncode == 2 and "unrecognized arguments: --output" in result.stderr
        if legacy:
            result = _run(config, env, [
                *argv, "--show-error-codes", "--no-error-summary", "--show-column-numbers", "--no-pretty",
                "--", *targets,
            ])
    except subprocess.TimeoutExpired:
        return [], tr("Mypy timed out after {0}s").format(config.mypy.timeout), []
    except (OSError, ValueError) as error:
        return [], tr("Cannot run Mypy: {0}. Install Mypy in the project environment or set [mypy].command.").format(error), []
    if result.returncode not in (0, 1):
        detail = (result.stderr.strip() or result.stdout.strip())[-2000:]
        return [], tr("Mypy failed (exit {0}): {1}").format(result.returncode, detail), []
    try:
        errors = _parse(result.stdout, legacy)
    except ValueError as error:
        return [], tr("Cannot parse Mypy output: {0}").format(str(error)[:300]), []
    if bool(errors) != (result.returncode == 1):
        return [], tr("Mypy diagnostics conflict with exit code {0}").format(result.returncode), []
    found, issue = _violations(config.root, files, errors)
    if issue is not None:
        return [], issue, []
    stderr = result.stderr.strip()
    notices = [tr("Mypy stderr: {0}").format(stderr[-2000:])] if stderr else []
    return found, None, notices
