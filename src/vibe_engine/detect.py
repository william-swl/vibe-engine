from __future__ import annotations

import json
import re
import shlex
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .config import CONFIG_NAME, Command, Config, parse_config, tomllib
from .evidence import matches
from .files import all_files, write_atomic
from .runner import _run_shell

VALIDATE_TIMEOUT = 180
FAST_SECONDS = 30
PYTHON_FILES = ("**/*.py",)
JS_FILES = ("**/*.ts", "**/*.tsx", "**/*.js", "**/*.jsx", "**/*.mjs", "**/*.cjs")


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
        for script in ("typecheck", "type-check", "tsc"):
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
        return Checked(candidate, False, seconds, f"超过 {timeout} 秒没有结束")
    if code != 0:
        tail = " | ".join(line.strip() for line in output.strip().splitlines()[-3:])
        return Checked(candidate, False, seconds, f"现在就不通过（退出码 {code}）：{tail[:200]}")
    return Checked(candidate, True, seconds, "")


def render_block(checked: Checked) -> list[str]:
    seconds = checked.seconds
    gates = ["hook", "commit", "ci"] if seconds <= FAST_SECONDS else ["commit", "ci"]
    timeout = max(60, min(600, int(seconds * 3) + 30))
    quoted = ", ".join(json.dumps(item) for item in checked.candidate.files)
    return [
        "[[command]]",
        f"name = {json.dumps(checked.candidate.name)}",
        f"run = {json.dumps(checked.candidate.run)}",
        f"gates = [{', '.join(json.dumps(gate) for gate in gates)}]",
        f"timeout = {timeout}",
        f"files = [{quoted}]",
    ]


def _check_candidate(config: Config, candidate: Candidate, lines: list[str]) -> Checked | None:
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
    checked = validate(config.root, candidate)
    if not checked.ok:
        lines.append(f"    不加：{checked.note}")
        return None
    gates = "agent 收工、提交、CI" if checked.seconds <= FAST_SECONDS else "提交、CI（太慢，不放进 agent 收工）"
    lines.append(f"    可用：通过，用时 {checked.seconds:.1f} 秒，会用于 {gates}")
    return checked


def run(config: Config, apply: bool = False) -> list[str]:
    root = config.root
    lines = []
    additions: list[Checked] = []
    found = [candidate for candidate in candidates(root) if candidate.name not in config.init_skip_commands]
    if not config.docs.enabled and any(path.lower().endswith(".md") for path in all_files(root)):
        lines.append("检测到 Markdown。可在 engine.toml 启用 [docs]，用 `vibe-engine baseline --rule docs:` 记录已有链接问题。")
    if not found:
        return ["没有检测到测试或类型检查：没有 pytest、mypy 配置，也没有 package.json 里的 test、typecheck 脚本。", *lines]
    for candidate in found:
        checked = _check_candidate(config, candidate, lines)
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
