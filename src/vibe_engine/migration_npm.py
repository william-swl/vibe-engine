from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .messages import tr
from .config import ConfigError
from .migration_io import SECRET, run, sources


def manifest(root: Path) -> dict[str, Any]:
    data = json.loads((root / 'package.json').read_bytes())
    if not isinstance(data, dict):
        raise ConfigError(tr("package.json must be an object."))
    return data


def scripts(data: object, name: str) -> dict[str, str]:
    if not isinstance(data, dict):
        raise ConfigError(tr("{0} must be an object.").format(name))
    commands = data.get('scripts')
    if commands is None:
        return {}
    if not isinstance(commands, dict) or any(not isinstance(command, str) for command in commands.values()):
        raise ConfigError(tr("{0} scripts must map names to command strings.").format(name))
    return commands


def workspaces(data: dict[str, Any]) -> list[str]:
    items = data.get('workspaces', [])
    if isinstance(items, dict) and set(items) == {'packages'}:
        items = items['packages']
    if not isinstance(items, list) or any(not isinstance(p, str) or p.startswith(('/', '!')) or '..' in Path(p).parts for p in items):
        raise ConfigError(tr("Review package.json workspace patterns manually."))
    return items


def inspect(root: Path) -> list[str]:
    data = manifest(root)
    for path in sources(root):
        if path.parent != Path('.') and path.name in {'package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'bun.lock', 'bun.lockb'}:
            raise ConfigError(tr("{0} is a nested lockfile. Confirm root and CI scope.").format(path))
    if not str(data.get('packageManager', 'npm')).split('@')[0] == 'npm':
        raise ConfigError(tr("packageManager conflicts with npm in package.json."))
    for name in ('pnpm-lock.yaml', 'pnpm-workspace.yaml', 'yarn.lock', 'npm-shrinkwrap.json', 'bun.lock', 'bun.lockb'):
        if (root / name).exists():
            raise ConfigError(tr("{0} conflicts with the npm migration target.").format(name))
    for name in ('.npmrc', 'package-lock.json', 'package.json'):
        path = root / name
        if path.exists():
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if SECRET.search(line) or re.search(r'(?i)(?:_auth(?:token)?|_password)\s*=\s*(?!\$\{)\S', line):
                    raise ConfigError(tr("Credentials at {0}:{1}. Use environment variables.").format(name, number))
    return ['package.json', 'pnpm-lock.yaml', *(['pnpm-workspace.yaml'] if workspaces(data) else []), '-package-lock.json']


def check_node(root: Path) -> None:
    actual = run(root, ['node', '--version'], 'node --version', report=False).lstrip('v')
    for name in ('.node-version', '.nvmrc'):
        path = root / name
        if path.exists():
            wanted = path.read_text().strip().lstrip('v')
            if not (actual == wanted or actual.startswith(wanted + '.')):
                raise ConfigError(tr("Node version in {0} does not match current version {1}.").format(name, actual))


def generate(root: Path, version: str) -> None:
    check_node(root)
    run(root, ['npm', 'ci', '--dry-run', '--ignore-scripts', '--no-audit', '--no-fund'], 'npm ci --dry-run')
    data = manifest(root)
    packages = workspaces(data)
    if packages:
        entries = '\n'.join(f'  - {json.dumps(p)}' for p in packages)
        (root / 'pnpm-workspace.yaml').write_text(f'packages:\n{entries}\nlinkWorkspacePackages: true\n')
    data['packageManager'] = 'pnpm@' + version
    (root / 'package.json').write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    run(root, ['pnpm', 'import'], 'pnpm import')


def verify(root: Path) -> None:
    run(root, ['pnpm', 'install', '--frozen-lockfile', '--config.strict-dep-builds=true', '--config.engine-strict=true'], 'pnpm install --frozen-lockfile')
    data = manifest(root)
    commands = scripts(data, 'package.json')
    for script in ('test', 'build'):
        if workspaces(data):
            run(root, ['pnpm', '-r', '--if-present', 'run', script], f'pnpm -r run {script}')
        if script in commands:
            run(root, ['pnpm', 'run', script], f'pnpm run {script}')
