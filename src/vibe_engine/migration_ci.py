from __future__ import annotations

import json
import re
from pathlib import Path

from . import migration_docker
from .config import ConfigError, tomllib
from .migration_io import sources

OLD = re.compile(r'\b(?:npm|npx)\b|package-lock\.json|npm-shrinkwrap\.json')
COMMAND = re.compile(r'(?P<lead>\s*(?:(?:-\s*)?run:\s*|RUN\s+)?)npm\s+(?P<cmd>ci|install|test|run\s+[\w:.-]+)\s*')
CACHE = re.compile(r'''(\s*cache:\s*)(['"]?)npm\2(\s*)''')
SETUP = re.compile(r'^(?P<indent> *)- uses: actions/setup-node@[^\s]+\s*$', re.MULTILINE)


def _candidate(path: Path) -> bool:
    return (path.suffix in {'.yaml', '.yml', '.sh', '.bash', '.zsh'}
            or path.name in {'package.json', 'Makefile', 'Jenkinsfile', 'engine.toml'}
            or migration_docker.is_dockerfile(path))


def _line(line: str, where: str) -> str:
    replacement = line.replace('package-lock.json', 'pnpm-lock.yaml')
    if 'package-lock.json' in line and ('hashFiles(' in line or 'cache-dependency-path:' in line):
        replacement = re.sub(r'\bnpm-', 'pnpm-', replacement)
    cache = CACHE.fullmatch(replacement)
    if cache:
        return cache[1] + cache[2] + 'pnpm' + cache[2] + cache[3]
    match = COMMAND.fullmatch(replacement)
    if match:
        cmd = match['cmd']
        return match['lead'] + ('pnpm install --frozen-lockfile' if cmd in {'ci', 'install'} else 'pnpm ' + cmd)
    if OLD.search(replacement) and not line.lstrip().startswith('#'):
        raise ConfigError(f'{where} npm 命令、缓存或入口不能确定如何转换，请先更新（保留原锁）。')
    return replacement


def _json_scripts(text: str, name: str) -> str:
    data = json.loads(text)
    changed = False
    for script, command in data.get('scripts', {}).items():
        if OLD.search(command):
            data['scripts'][script] = _line(command, f'{name} scripts.{script}')
            changed = True
    return json.dumps(data, indent=2, ensure_ascii=False) + '\n' if changed else text


def _convert(root: Path, path: Path, version: str, *, workspace: bool) -> str:
    text = path.read_text()
    name = path.relative_to(root).as_posix()
    if path.name == 'package.json':
        return _json_scripts(text, name)
    original = text.splitlines()
    lines = [_line(line, f'{name}:{i}') for i, line in enumerate(original, 1)]
    if lines != original and migration_docker.is_dockerfile(path):
        migration_docker.convert(root, path, lines, version, workspace=workspace)
    changed = '\n'.join(lines) + ('\n' if text.endswith('\n') else '')
    if changed != text and name.startswith('.github/workflows/') and 'pnpm/action-setup@' not in text:
        if not SETUP.search(changed):
            raise ConfigError(f'{name} 请显式加入 pnpm/action-setup 并核对安装顺序。')
        changed = SETUP.sub(lambda m: m['indent'] + '- uses: pnpm/action-setup@v4\n' + m[0], changed)
    return changed


def edits(root: Path, version: str, *, workspace: bool) -> dict[str, str]:
    changes = {}
    for name in sources(root):
        path = root / name
        if _candidate(name) and path.is_file():
            text = _convert(root, path, version, workspace=workspace)
            if text != path.read_text():
                changes[name.as_posix()] = text
    return changes


def _policy(path: Path, root: Path, old: str) -> None:
    if not path.is_file():
        return
    data = tomllib.loads(path.read_text())
    for entry in data.get('dependency_root', []):
        base = (path.parent / entry.get('path', '.')).resolve()
        manager = entry.get('manager')
        if (base == root and manager == old) or (root.is_relative_to(base) and manager == 'script'):
            raise ConfigError(f'{path} [[dependency_root]] {manager} 指向所选根，请先协调迁移准备配置。')


def boundaries(root: Path, tool: str) -> None:
    _policy(root / 'engine.toml', root, 'npm' if tool == 'pnpm' else 'pip')
    if (root / '.git').exists():
        return
    for parent in root.parents:
        if not any((parent / n).exists() for n in ('.git', 'engine.toml', '.github', 'package.json')):
            continue
        _policy(parent / 'engine.toml', root, 'npm' if tool == 'pnpm' else 'pip')
        if tool == 'pnpm':
            _outer_npm(parent, root)
        if (parent / '.git').exists():
            break


def _outer_npm(parent: Path, root: Path) -> None:
    for name in sources(parent):
        if not _candidate(name) or (parent / name).is_relative_to(root) or not (parent / name).is_file():
            continue
        if any((parent / part / 'package.json').is_file() for part in name.parents if part != Path('.')):
            continue
        for number, line in enumerate((parent / name).read_text().splitlines(), 1):
            if OLD.search(line):
                raise ConfigError(f'{parent / name}:{number} 在所选根之外引用 npm；请确认并先更新其命令和缓存。')


def original_ci_scripts(root: Path) -> list[str]:
    names = set()
    for name in sources(root):
        if name.parts[:2] != ('.github', 'workflows'):
            continue
        for line in (root / name).read_text().splitlines():
            match = COMMAND.fullmatch(line)
            if match and match['cmd'].startswith('run '):
                names.add(match['cmd'].split()[1])
    return sorted(names - {'test', 'build'})
