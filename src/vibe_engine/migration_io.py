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

from .messages import tr
from .config import ConfigError
from .runner import project_env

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
            raise ConfigError(tr("Review migration scope. {0} is a symlink.").format(name))
        if not path.exists():
            continue
        if not path.is_file():
            raise ConfigError(tr("Review migration scope. {0} is not a regular file.").format(name))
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
    env = project_env(cwd, python=False)
    env['UV_PROJECT_ENVIRONMENT'] = str(cwd / '.venv')
    env['PATH'] = str(cwd / '.venv/bin') + os.pathsep + env['PATH']
    env['CI'] = 'true'
    if report:
        print(tr("Validation step {0}").format(label))
    try:
        result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, check=False)
    except FileNotFoundError as error:
        raise ConfigError(tr("Missing executable for {0}. Check PATH.").format(label)) from error
    if result.returncode:
        raise ConfigError(tr("{0} failed (exit {1}). Check the command in isolation.").format(label, result.returncode))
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
            raise ConfigError(tr("Sources changed during validation. Preview again."))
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
        raise ConfigError(tr("Parent of {0} changed.").format(name))
    if name in original:
        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != original[name][1]:
            raise ConfigError(tr("{0} changed. Preview again.").format(name))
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
