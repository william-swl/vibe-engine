"""Snapshot a dependency root, run isolated tools, and publish verified files."""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from .config import ConfigError

SKIP = {'.git', '.venv', 'venv', 'node_modules', '__pycache__', '.pytest_cache', '.mypy_cache',
        '.ruff_cache', '.tox', '.nox', '.pnpm-store', '.engine', 'dist', 'build'}
SECRET = re.compile(r'(?:https?|git\+https?)://[^\s/]+@|[?&](?:token|access_token|signature|x-amz-signature)=', re.IGNORECASE)
Snapshot = dict[str, tuple[int, str]]


def sources(root: Path) -> list[Path]:
    git = subprocess.run(['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z', '--', '.'],
                         cwd=root, capture_output=True, check=False)
    if git.returncode == 0:
        paths = [Path(os.fsdecode(name)) for name in git.stdout.split(b'\0') if name]
        paths.extend(Path(name) for name in ('.npmrc', '.python-version', '.nvmrc', '.node-version')
                     if (root / name).exists())
    else:
        paths = []
        for directory, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in SKIP]
            base = Path(directory).relative_to(root)
            paths.extend(base / name for name in files)
            paths.extend(base / name for name in dirs if (Path(directory) / name).is_symlink())
    return sorted({path for path in paths if not SKIP.intersection(path.parts)
                   and path.name != '.DS_Store' and not path.name.startswith('.env')})


def snapshot(root: Path, dest: Path | None = None) -> Snapshot:
    files = {}
    for name in sources(root):
        path = root / name
        if path.resolve() != path or path.is_symlink():
            raise ConfigError(f'{name} 是符号链接，请先确认迁移边界。')
        if not path.exists():
            continue
        if not path.is_file():
            raise ConfigError(f'{name} 不是普通文件，请确认迁移边界。')
        data = path.read_bytes()
        mode = stat.S_IMODE(path.stat().st_mode)
        files[str(name)] = (mode, hashlib.sha256(data).hexdigest())
        if dest is not None:
            out = dest / name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
            out.chmod(mode)
    return files


def run(cwd: Path, args: list[str], label: str, *, report: bool = True) -> str:
    env = os.environ.copy()
    active = env.pop('VIRTUAL_ENV', '')
    if active:
        env['PATH'] = os.pathsep.join(p for p in env['PATH'].split(os.pathsep) if Path(p).parent != Path(active))
    env.pop('PYTHONPATH', None)
    env.pop('PYTHONHOME', None)
    env['UV_PROJECT_ENVIRONMENT'] = str(cwd / '.venv')
    env['PATH'] = str(cwd / '.venv/bin') + os.pathsep + env['PATH']
    env['CI'] = 'true'
    if report:
        print(f'验证阶段 {label}')
    try:
        result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, check=False)
    except FileNotFoundError as error:
        raise ConfigError(f'{label} 缺少可执行工具，请确认 PATH。') from error
    if result.returncode:
        raise ConfigError(f'{label} 失败（退出码 {result.returncode}）。请在隔离副本中检查该命令。')
    return result.stdout.decode(errors='replace').strip()


def _publish(root: Path, original: Snapshot, outputs: dict[str, bytes | None]) -> None:
    with tempfile.TemporaryDirectory(dir=root.parent) as directory:
        stage = Path(directory)
        for name, data in outputs.items():
            if data is not None:
                target = stage / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                target.chmod(original.get(name, (0o644, ''))[0])
            if name in original:
                backup = stage / (name + '.before')
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / name, backup)
        if snapshot(root) != original:
            raise ConfigError('验证期间源文件已变化，请重新预览。')
        changed = []
        try:
            for name, data in outputs.items():
                path = root / name
                _replace(path, stage / name, original, name, data)
                changed.append(name)
        except BaseException:
            for name in reversed(changed):
                path = root / name
                if path.is_symlink() or (path.read_bytes() if path.exists() else None) != outputs[name]:
                    continue
                if name in original:
                    os.replace(stage / (name + '.before'), path)
                else:
                    path.unlink()
            raise


def _replace(path: Path, staged: Path, original: Snapshot, name: str, data: bytes | None) -> None:
    if path.parent.resolve() != path.parent:
        raise ConfigError(f'{name} 的上级路径已变化。')
    if name in original:
        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != original[name][1]:
            raise ConfigError(f'{name} 已变化，请重新预览。')
        if data is None:
            path.unlink()
        else:
            os.replace(staged, path)
    elif data is not None:
        os.link(staged, path)


def publish(root: Path, original: Snapshot, outputs: dict[str, bytes | None]) -> None:
    fd = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _publish(root, original, outputs)
    finally:
        os.close(fd)
