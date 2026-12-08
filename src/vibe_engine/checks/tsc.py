from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import LANGUAGE_EXTENSIONS, Config
from ..jsresolve import loads_jsonc
from ..model import Violation

PREFIX = "tsc:"
DIAGNOSTIC = re.compile(r"(?:(.+?)(?:\((\d+)(?:,\d+)?\))?: )?error (TS\d+): (.*)")
INPUTS = (*LANGUAGE_EXTENSIONS["js"], ".json")


def executable(root: Path) -> str | None:
    return shutil.which(str(root / "node_modules/.bin/tsc")) or shutil.which("tsc")


def command(config: Config) -> tuple[str, ...]:
    return config.tsc.command or (executable(config.root) or "tsc",)


def version(config: Config) -> str | None:
    try:
        result = subprocess.run(
            [*command(config), "--version"], cwd=config.root, capture_output=True,
            encoding="utf-8", errors="replace", timeout=10, check=False,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"(?m)^Version (\S+)$", result.stdout)
    return match[1] if result.returncode == 0 and match else None


def affected(config: Config, paths: set[str] | None) -> bool:
    return paths is None or any(path.endswith(INPUTS) or path == config.tsc.project for path in paths)


def solution_only(project: Path) -> bool:
    if project.is_dir():
        project /= "tsconfig.json"
    try:
        data = loads_jsonc(project.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return bool(data.get("references")) and data.get("files") == [] and not data.get("include")


def _location(root: Path, file: str, files: set[str]) -> str | None:
    path = root / file
    resolved = path.resolve()
    if "node_modules" in path.parts or not resolved.is_relative_to(root):
        return None
    relative = path.relative_to(root).as_posix() if path.is_relative_to(root) else ""
    if relative not in files:
        relative = resolved.relative_to(root).as_posix()
    return relative if relative in files else None


def _violations(config: Config, files: set[str], output: str) -> tuple[list[Violation], str | None]:
    diagnostics = [match for line in output.splitlines() if (match := DIAGNOSTIC.fullmatch(line))]
    if not diagnostics:
        return [], f"TypeScript 输出无法解析：{output.strip()[-1200:] or '没有诊断输出'}"
    root = config.root.resolve()
    found = []
    lines: dict[str, list[str]] = {}
    for match in diagnostics:
        file, row, code, message = match.groups()
        if not file or file.endswith(".json"):
            return [], f"TypeScript 项目或编译器错误：{match[0]}"
        relative = _location(root, file, files)
        if relative is None:
            continue
        position = int(row) if row else 1
        if relative not in lines:
            lines[relative] = (root / relative).read_text(encoding="utf-8", errors="replace").splitlines()
        source = lines[relative]
        if not 1 <= position <= len(source):
            return [], f"TypeScript 诊断的行号超出文件范围：{relative}:{position}"
        found.append(Violation(PREFIX + code, relative, position, message, source[position - 1].strip()))
    return found, None


def check(config: Config, files: set[str], env: dict[str, str]) -> tuple[list[Violation], str | None]:
    if solution_only(config.root / config.tsc.project):
        return [], "TypeScript 项目只列出了引用。请将 [tsc].project 指向含源码的 tsconfig，或注册项目原有的构建检查。"
    argv = [*command(config), "--noEmit", "--pretty", "false", "-p", config.tsc.project]
    try:
        with TemporaryDirectory(prefix="vibe-engine-tsc-") as scratch:
            result = subprocess.run(
                [*argv, "--incremental", "true", "--tsBuildInfoFile", str(Path(scratch) / "check.tsbuildinfo")],
                cwd=config.root, env=env, capture_output=True, encoding="utf-8", errors="replace",
                timeout=config.tsc.timeout, check=False,
            )
        if result.returncode == 0:
            return [], None
        return _violations(config, files, "\n".join(part for part in (result.stdout, result.stderr) if part))
    except subprocess.TimeoutExpired:
        return [], f"TypeScript 超过 {config.tsc.timeout} 秒没有结束"
    except (OSError, ValueError) as error:
        return [], f"TypeScript 无法运行：{error}。请在项目环境安装 TypeScript，或设置 [tsc].command。"
