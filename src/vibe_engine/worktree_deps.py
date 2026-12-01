from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path

from . import detect
from .config import ConfigError, DependencyRoot, load_config
from .files import write_atomic
from .git_workflow_git import worktree_lock
from .runner import command_env, project_env


def _pnpm(base: Path) -> list[str]:
    manifest = base / "package.json"
    if manifest.is_file():
        try:
            pinned = json.loads(manifest.read_text(encoding="utf-8")).get("packageManager", "")
        except (ValueError, AttributeError) as error:
            raise ConfigError(f"无法读取 {manifest}：{error}") from error
        if isinstance(pinned, str) and pinned.startswith("pnpm@") and shutil.which("corepack"):
            return ["corepack", "pnpm"]
    return ["pnpm"]


def commands(item: DependencyRoot, base: Path) -> list[list[str]]:
    args = list(item.args)
    if item.manager == "pip":
        python = ".venv/bin/python"
        create = [] if (base / python).is_file() else [[sys.executable, "-I", "-m", "venv", ".venv"]]
        return create + [[python, "-m", "pip", "install", *(args or ["-r", "requirements.txt"])]]
    if item.manager == "script":
        return [args]
    if item.manager == "pnpm":
        return [[*_pnpm(base), "install", "--frozen-lockfile", *args]]
    cmd = {"uv": ["uv", "sync", "--locked"], "npm": ["npm", "ci"]}[item.manager]
    return [[*cmd, *args]]


def _state_path(root: Path) -> Path | None:
    result = subprocess.run(["git", "rev-parse", "--show-toplevel", "--absolute-git-dir"], cwd=root,
                            env=command_env(), capture_output=True, text=True, check=False)
    lines = result.stdout.splitlines()
    if result.returncode or len(lines) != 2 or Path(lines[0]).resolve() != root:
        return None
    return Path(lines[1]) / "vibe-engine-deps.json"


def _file_digest(path: Path) -> bytes:
    content = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            content.update(chunk)
    return content.digest()


def _entry(folder: Path, path: Path) -> tuple[bytes, bool, bool]:
    info = path.lstat()
    record = os.fsencode(path.relative_to(folder)) + b"\0" + str(info.st_mode).encode() + b"\0"
    cache = stat.S_ISDIR(info.st_mode) and path.name == "__pycache__"
    if stat.S_ISLNK(info.st_mode):
        record += os.fsencode(os.readlink(path)) + b"\0"
    elif stat.S_ISREG(info.st_mode):
        cache = path.parent.name == "__pycache__" and path.suffix == ".pyc"
        record += _file_digest(path)
    elif not stat.S_ISDIR(info.st_mode):
        raise OSError(f"不是常规文件：{path}")
    return record, cache, stat.S_ISDIR(info.st_mode)


def _snapshot(folder: Path) -> str | None:
    if folder.is_symlink() or not folder.is_dir():
        return None
    exact, stable = hashlib.sha256(), hashlib.sha256()

    def visit(path: Path) -> None:
        record, cache, directory = _entry(folder, path)
        exact.update(record)
        if not cache:
            stable.update(record)
        if directory:
            for child in sorted(path.iterdir()):
                visit(child)
    try:
        identity = folder.lstat()
        for digest in (exact, stable):
            digest.update(f"{identity.st_dev}:{identity.st_ino}\0".encode())
        visit(folder)
    except OSError:
        return None
    return f"{exact.hexdigest()}:{stable.hexdigest()}"


def _owned(root: Path, receipt: Path | None) -> dict[str, str]:
    if receipt is None or not receipt.is_file():
        return {}
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
        if data["root"] != str(root) or data["inode"] != root.stat().st_ino:
            return {}
        return {key: value for key, value in data["dirs"].items() if isinstance(value, str)
                and Path(key).name in {".venv", "node_modules"} and not Path(key).is_absolute()
                and ".." not in Path(key).parts and (root / key).resolve() == root / key}
    except (ValueError, TypeError, AttributeError, KeyError, OSError):
        return {}


def regenerable_dirs(root: Path) -> tuple[Path, ...]:
    root = root.resolve()
    known = _owned(root, _state_path(root))
    return tuple(root / key for key, value in known.items() if _snapshot(root / key) == value)


def _targets(base: Path, item: DependencyRoot) -> list[Path]:
    if item.manager in {"pip", "uv"}:
        return [base / ".venv"]
    if item.manager in {"npm", "pnpm"}:
        return [base / "node_modules", *(folder / "node_modules" for folder, files in detect.dependency_folders(base)
                                         if folder != base and "package.json" in files)]
    return []


def _run(base: Path, cmd: list[str], env: dict[str, str]) -> None:
    try:
        code = subprocess.run(cmd, cwd=base, env=env, check=False).returncode
    except OSError as error:
        raise ConfigError(f"依赖准备 {base}：{shlex.join(cmd)}；退出码 127：{error}。检查命令是否已安装。") from error
    if code:
        raise ConfigError(f"依赖准备 {base}：{shlex.join(cmd)}；退出码 {code}。检查锁文件、工具版本和包缓存后重试。")


def _claims(root: Path, base: Path, item: DependencyRoot, known: dict[str, str]) -> list[tuple[Path, str]] | None:
    targets = _targets(base, item)
    claim = []
    for target in targets:
        if target.resolve() != target or target.exists() and not target.is_dir():
            raise ConfigError(f"依赖环境不是工作树中的独立目录：{target}")
        key = target.relative_to(root).as_posix()
        current = _snapshot(target) if key in known else None
        if not target.exists() or current is not None and current == known[key]:
            claim.append((target, key))
        elif (item.manager in {"uv", "pip"} and current is not None and current.split(":")[1:] == known[key].split(":")[1:]):
            return None
        else:
            raise ConfigError(f"依赖目录已存在且无匹配快照：{target}。请移开并重试，以免安装器覆盖用户文件。")
    return claim


def _check_python(base: Path, item: DependencyRoot, env: dict[str, str]) -> None:
    cmd = commands(item, base)[-1]
    if item.manager == "uv":
        _run(base, [*cmd, "--check"], env)
        return
    with tempfile.TemporaryDirectory() as temp:
        report = Path(temp) / "plan.json"
        _run(base, [*cmd[:4], "--dry-run", "--report", str(report), *cmd[4:]], env)
        if json.loads(report.read_bytes())["install"]:
            raise ConfigError(f"{base} 需要更新依赖；虚拟环境含后续生成的字节码，请移开 .venv 并重试。")


def prepare(root: Path) -> None:
    root = root.resolve()
    receipt = _state_path(root)
    with worktree_lock(receipt.parent) if receipt is not None else nullcontext():
        _prepare(root, receipt)


def _prepare(root: Path, receipt: Path | None) -> None:
    items = detect.dependency_roots(load_config(root))
    if not items:
        return
    known = _owned(root, receipt)
    for item in items:
        base = root / item.path
        if base.resolve() != base or not base.is_dir():
            raise ConfigError(f"依赖准备目录不存在或为符号链接：{base}")
        claim = _claims(root, base, item, known)
        env = project_env(base, python=item.manager in {"pip", "uv"})
        if claim is None:
            _check_python(base, item, env)
            continue
        if item.manager == "pnpm":
            env.update(npm_config_modules_dir="node_modules", npm_config_virtual_store_dir=str(base / "node_modules/.pnpm"))
        try:
            for cmd in commands(item, base):
                _run(base, cmd, env)
        finally:
            for target, key in claim:
                snapshot = _snapshot(target)
                if snapshot is not None:
                    known[key] = snapshot
            if receipt is not None:
                write_atomic(receipt, json.dumps({"root": str(root), "inode": root.stat().st_ino, "dirs": known}))
