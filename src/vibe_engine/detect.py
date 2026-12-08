from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import shutil
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .checks import tsc
from .config import (
    CONFIG_NAME,
    JS_BUILD_DIRS,
    SKIP_DIRS,
    Command,
    Config,
    ConfigError,
    DependencyRoot,
    parse_config,
    tomllib,
)
from .evidence import matches
from .files import all_files, write_atomic
from .runner import _run_shell

VALIDATE_TIMEOUT = 180
FAST_SECONDS = 5
PYTHON_FILES = ("**/*.py",)
JS_FILES = ("**/*.ts", "**/*.tsx", "**/*.js", "**/*.jsx", "**/*.mjs", "**/*.cjs")
TYPECHECK_SCRIPTS = ("typecheck", "type-check", "tsc")


@dataclass
class Candidate:
    name: str
    run: str
    files: tuple[str, ...]
    why: str


@dataclass
class Checked:
    candidate: Candidate
    ok: bool
    seconds: float
    note: str


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def toml(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except ValueError:
        return {}


def pyproject(root: Path) -> dict:
    return toml(_read(root / "pyproject.toml"))


def has_mypy_config(root: Path) -> bool:
    tool = pyproject(root).get("tool", {})
    return (
        any((root / name).is_file() for name in ("mypy.ini", ".mypy.ini"))
        or isinstance(tool, dict) and "mypy" in tool
        or re.search(r"^\s*\[mypy\]\s*$", _read(root / "setup.cfg"), re.MULTILINE) is not None
    )


def dependency_folders(root: Path) -> Iterator[tuple[Path, set[str]]]:
    skip = SKIP_DIRS | JS_BUILD_DIRS | {"example", "examples", "fixtures", "vendor", "site"}
    for folder, dirs, files in os.walk(root):
        base = Path(folder)
        dirs[:] = sorted(name for name in dirs if not name.startswith(".") and name not in skip
                         and not (base / name / ".git").exists())
        yield base, set(files)


def _workspace_glob(parts: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    if not pattern:
        return not parts
    if pattern[0] == "**":
        return any(_workspace_glob(parts[index:], pattern[1:]) for index in range(len(parts) + 1))
    return bool(parts) and fnmatch.fnmatchcase(parts[0], pattern[0]) and _workspace_glob(parts[1:], pattern[1:])


def _workspace_member(rel: Path, spec: dict) -> bool:
    return any(_workspace_glob(rel.parts, Path(pattern).parts) for pattern in spec.get("members", [])) and not any(
        _workspace_glob(rel.parts, Path(pattern).parts) for pattern in spec.get("exclude", []))


def _pip_args(base: Path, files: set[str]) -> tuple[str, ...]:
    args = [arg for name in ("requirements.txt", "requirements-dev.txt") if name in files for arg in ("-r", name)]
    project = pyproject(base) if "pyproject.toml" in files else {}
    if "setup.py" in files or "[metadata]" in _read(base / "setup.cfg") or {"project", "build-system"} & project.keys():
        extras = project.get("project", {}).get("optional-dependencies", {})
        args.append(".[dev]" if "dev" in extras else ".")
    return tuple(args)


def _js_roots(base: Path, path: str, files: set[str]) -> list[DependencyRoot]:
    locks = {"pnpm-lock.yaml": "pnpm", "package-lock.json": "npm", "npm-shrinkwrap.json": "npm",
             "yarn.lock": "yarn", "bun.lock": "bun", "bun.lockb": "bun"}
    managers = {manager for name, manager in locks.items() if name in files}
    if managers and "package.json" in files:
        try:
            declared = json.loads(_read(base / "package.json")).get("packageManager", "")
        except (AttributeError, ValueError) as error:
            raise ConfigError(f"无法读取 {path}/package.json：{error}") from error
        if isinstance(declared, str) and declared and declared.split("@", 1)[0] not in managers:
            raise ConfigError(f"{path} packageManager 与锁文件不一致；请确认 [[dependency_root]]。")
    if len(managers) > 1 or managers - {"pnpm", "npm"}:
        raise ConfigError(f"{path} 锁文件管理器：{', '.join(sorted(managers))}；请显式配置 [[dependency_root]]。")
    return [DependencyRoot(path, manager) for manager in managers]


def dependency_roots(config: Config) -> tuple[DependencyRoot, ...]:
    if config.dependency_roots is not None:
        return config.dependency_roots
    found = []
    workspaces: list[tuple[Path, dict]] = []
    for base, files in dependency_folders(config.root):
        path = base.relative_to(config.root).as_posix()
        if "uv.lock" in files:
            workspace = pyproject(base).get("tool", {}).get("uv", {}).get("workspace", {})
            found.append(DependencyRoot(path, "uv", ("--all-packages",) if workspace.get("members") else ()))
            if workspace:
                workspaces.append((base, workspace))
        elif not any(base.is_relative_to(parent) and _workspace_member(base.relative_to(parent), spec)
                     for parent, spec in workspaces) and (args := _pip_args(base, files)):
            found.append(DependencyRoot(path, "pip", args))
        found.extend(_js_roots(base, path, files))
    return tuple(found)


def _python(root: Path) -> str:
    for name in (".venv/bin/python", "venv/bin/python"):
        if (root / name).is_file():
            return name
    return "python3"


def _package_manager(root: Path) -> str | None:
    for lock, manager in (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lockb", "bun"), ("bun.lock", "bun"), ("package-lock.json", "npm")):
        if (root / lock).is_file():
            return manager if shutil.which(manager) else None
    return "npm" if shutil.which("npm") else None


def candidates(root: Path) -> list[Candidate]:
    found: list[Candidate] = []
    pyproject = _read(root / "pyproject.toml")
    has_tests = (
        (root / "pytest.ini").is_file()
        or "[tool.pytest" in pyproject
        or (root / "conftest.py").is_file()
        or any((root / "tests").glob("test_*.py"))
    )
    if has_tests:
        found.append(Candidate("pytest", "python3 -m pytest -x -q", PYTHON_FILES, "仓里有 pytest 测试"))
    if has_mypy_config(root):
        found.append(Candidate("mypy", f"{_python(root)} -m mypy .", PYTHON_FILES, "仓里有 mypy 配置"))
    try:
        scripts = json.loads(_read(root / "package.json")).get("scripts", {})
    except (ValueError, AttributeError):
        scripts = {}
    manager = _package_manager(root)
    if isinstance(scripts, dict) and manager:
        for script in TYPECHECK_SCRIPTS:
            if script in scripts:
                found.append(Candidate("typecheck", f"{manager} run {script}", JS_FILES, f"package.json 里有 {script} 脚本"))
                break
        lint = next((name for name in ("lint:check", "lint") if isinstance(scripts.get(name), str)
                     and re.search(r"\beslint\b", scripts[name]) and not re.search(r"(?:^|\s)--fix(?:\s|=|$)", scripts[name])), None)
        if lint:
            found.append(Candidate("eslint", f"{manager} run {lint}", JS_FILES, f"package.json 里有 {lint} 脚本"))
        test = scripts.get("test")
        if isinstance(test, str) and not re.search(r"no test specified", test):
            found.append(Candidate("test", f"{manager} test", JS_FILES, "package.json 里有 test 脚本"))
    eslint = root / "node_modules" / "eslint" / "bin" / "eslint.js"
    configs = (*root.glob("eslint.config.*"), *root.glob(".eslintrc*"))
    if not any(item.name == "eslint" for item in found) and configs and eslint.is_file() and shutil.which("node"):
        found.append(Candidate("eslint", "node node_modules/eslint/bin/eslint.js .", JS_FILES, "仓内已有 ESLint 配置和依赖"))
    return found


def _shell_words(text: str) -> list[str]:
    try:
        return shlex.split(text, comments=True)
    except ValueError:
        return []


def native_tsc_available(config: Config) -> bool:
    project = config.root / config.tsc.project
    return bool(
        "js" in config.languages and (project.is_file() or (project / "tsconfig.json").is_file())
        and not tsc.solution_only(project) and (config.tsc.command or tsc.executable(config.root))
    )


def has_custom_typecheck(config: Config, candidate: Candidate | None = None) -> bool:
    for command in config.commands:
        words = _shell_words(command.run)
        if command.name in TYPECHECK_SCRIPTS or (candidate and command.run == candidate.run):
            return True
        if words and Path(words[0]).name == "tsc":
            return True
        if len(words) >= 3 and words[0] in ("npm", "pnpm", "yarn", "bun") and words[1] == "run" and words[2] in TYPECHECK_SCRIPTS:
            return True
    return False


def suggested(config: Config, candidate: Candidate) -> bool:
    return candidate.name not in config.init_skip_commands and (candidate.name != "typecheck" or not config.tsc.enabled)


def _invokes_pytest(words: list[str]) -> bool:
    if words[:1] == ["exec"]:
        words = words[1:]
    if not words:
        return False
    executable = Path(words[0]).name
    return executable == "pytest" or (
        re.fullmatch(r"python(?:3(?:\.\d+)?)?", executable) is not None and words[1:3] == ["-m", "pytest"]
    )


def _runs_pytest(root: Path, run: str) -> bool:
    words = _shell_words(run)
    if _invokes_pytest(words):
        return True
    if words and Path(words[0]).name in {"sh", "bash"}:
        words = words[1:]
    elif not words or "/" not in words[0]:
        return False
    if not words or Path(words[0]).suffix != ".sh":
        return False
    try:
        script = (root / words[0]).resolve()
    except (OSError, RuntimeError):
        return False
    return script.is_relative_to(root.resolve()) and script.is_file() and any(
        _invokes_pytest(_shell_words(line)) for line in _read(script).splitlines()
    )


def configured_command(config: Config, candidate: Candidate) -> Command | None:
    for command in config.commands:
        if candidate.name == command.name or candidate.run == command.run:
            return command
    if candidate.name != "pytest":
        return None
    wrappers = [command for command in config.commands if _runs_pytest(config.root, command.run)]
    for command in wrappers:
        if not command.files:
            return command
    if not wrappers:
        return None
    tests = [path for path in all_files(config.root) if re.fullmatch(r"(?:test_.*|.*_test)\.py", Path(path).name)]
    if not tests:
        return None
    return next((command for command in wrappers if all(matches(command, test) for test in tests)), None)


def validate(root: Path, candidate: Candidate, timeout: int = VALIDATE_TIMEOUT) -> Checked:
    started = time.monotonic()
    code, output, timed_out = _run_shell(candidate.run, root, timeout)
    seconds = time.monotonic() - started
    if timed_out:
        return Checked(candidate, False, seconds, f"超过 {timeout} 秒没有结束。慢套件可在 commands 或 init 中用 --probe-timeout 指定更长的试跑时限")
    if code != 0:
        tail = " | ".join(line.strip() for line in output.strip().splitlines()[-3:])
        return Checked(candidate, False, seconds, f"现在就不通过（退出码 {code}）：{tail[:200]}")
    return Checked(candidate, True, seconds, "")


def render_block(checked: Checked) -> list[str]:
    seconds = checked.seconds
    gates = ["hook", "commit", "ci"] if seconds <= FAST_SECONDS else ["commit", "ci"]
    timeout = max(60, int(seconds * 3) + 30)
    quoted = ", ".join(json.dumps(item) for item in checked.candidate.files)
    return [
        "[[command]]",
        f"name = {json.dumps(checked.candidate.name)}",
        f"run = {json.dumps(checked.candidate.run)}",
        f"gates = [{', '.join(json.dumps(gate) for gate in gates)}]",
        f"timeout = {timeout}",
        f"files = [{quoted}]",
        *(["pytest_select = true"] if checked.candidate.name == "pytest" else []),
    ]


def _check_candidate(config: Config, candidate: Candidate, lines: list[str], timeout: int) -> Checked | None:
    if command := configured_command(config, candidate):
        lines.append(f"已配置：{command.name}（{command.run}）")
        return None
    if candidate.name == "mypy":
        if config.mypy.enabled:
            lines.append("已配置：原生 [mypy] 检查器。")
        else:
            lines.append("检测到 Mypy 配置。可在 engine.toml 启用 [mypy]，用 `vibe-engine baseline --rule mypy:` 记录存量。")
        return None
    if candidate.name == "pytest" and _python(config.root) != "python3":
        lines.append("pytest 使用 PATH 里的 python3。请在运行检测前和 CI 里先激活装有 pytest 的环境。")
    lines.append(f"检测到 {candidate.name}：{candidate.why}，运行 `{candidate.run}` 验证一次……")
    checked = validate(config.root, candidate, timeout)
    if not checked.ok:
        lines.append(f"    不加：{checked.note}")
        return None
    gates = "agent 收工、提交、CI" if checked.seconds <= FAST_SECONDS else "提交、CI（太慢，不放进 agent 收工）"
    lines.append(f"    可用：通过，用时 {checked.seconds:.1f} 秒，会用于 {gates}")
    if candidate.name == "pytest":
        lines.append("    pytest：本地按改动选测，无法确定范围时跑全量，CI 始终跑全量。")
    return checked


def run(config: Config, apply: bool = False, *, probe_timeout: int = VALIDATE_TIMEOUT) -> list[str]:
    root = config.root
    lines = []
    additions: list[Checked] = []
    found = [candidate for candidate in candidates(root) if suggested(config, candidate)]
    if config.tsc.enabled:
        lines.append("已配置：原生 [tsc] 检查器。")
    elif native_tsc_available(config) and not has_custom_typecheck(config, next((item for item in found if item.name == "typecheck"), None)):
        lines.append("检测到 TypeScript 编译器和项目配置。可用 `vibe-engine init --advanced` 接入 [tsc] 并记录存量。")
    if not found and not lines:
        lines.append("没有检测到测试或类型检查：没有 pytest、mypy 配置，也没有 package.json 里的 test、typecheck 脚本。")
    if not config.docs.enabled and any(path.lower().endswith(".md") for path in all_files(root)):
        lines.append("检测到 Markdown。可在 engine.toml 启用 [docs]，用 `vibe-engine baseline --rule docs:` 记录已有链接问题。")
    for candidate in found:
        checked = _check_candidate(config, candidate, lines, probe_timeout)
        if checked is not None:
            additions.append(checked)
    if not additions:
        return lines
    if not apply:
        lines.append("没有写入。加上 `--apply` 把可用的写进 engine.toml。")
        return lines
    target = root / CONFIG_NAME
    text = target.read_text(encoding="utf-8").rstrip("\n")
    for checked in additions:
        text += "\n\n" + "\n".join(render_block(checked))
    parse_config(text + "\n", root)
    write_atomic(target, text + "\n")
    lines.append(f"已把 {len(additions)} 条命令写进 {CONFIG_NAME}。")
    return lines
