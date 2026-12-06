from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ConfigError, tomllib
from .init_toml import set_key
from .migration_io import SECRET, run


@dataclass
class Requirements:
    groups: dict[str, list[str]] = field(default_factory=dict)
    constraints: list[str] = field(default_factory=list)
    paths: list[tuple[str, str, bool]] = field(default_factory=list)


def metadata(root: Path) -> dict[str, Any]:
    path = root / 'pyproject.toml'
    return tomllib.loads(path.read_text()) if path.exists() else {}


def local(root: Path, path: Path, value: str, where: str) -> Path:
    target = (path.parent / value).resolve()
    if Path(value).is_absolute() or not target.is_relative_to(root) or not target.exists():
        raise ConfigError(f'{where} 路径不在所选根内或不存在。')
    return target


def req_name(value: str) -> str:
    name = re.match(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', value)
    return re.sub('[-_.]+', '-', name[0].lower()) if name else ''


def _is_local_path(root: Path, value: str) -> bool:
    if value.startswith(('-e ', './', '../', '/')):
        return True
    if not re.fullmatch(r'[\w./-]+', value):
        return False
    return '/' in value or any((root / value / name).is_file() for name in ('pyproject.toml', 'setup.py', 'setup.cfg'))


def _parse_line(root: Path, path: Path, line: str, where: str, group: str, result: Requirements, stack: tuple[Path, ...]) -> None:
    include = re.fullmatch(r'(-[rc])\s*(\S+)', line)
    if include:
        nested = local(root, path, include[2], where)
        _parse_file(root, nested, 'constraints' if include[1] == '-c' else group, result, stack)
    elif group != 'constraints' and _is_local_path(root, line):
        editable = line.startswith('-e ')
        value = line.removeprefix('-e ').strip()
        dep = local(root, root / 'requirements.txt', value, where)
        if dep != root:
            result.paths.append((group, './' + dep.relative_to(root).as_posix(), editable))
        elif 'build-system' not in metadata(root):
            raise ConfigError(f'{where} 本地项目缺少明确的构建声明。')
    elif not req_name(line) or any(token in line for token in (' @ ', '://', '/', '\\', '#', ' --')):
        raise ConfigError(f'{where} 含索引、路径、凭据或未支持的 pip 选项，请人工确认。')
    elif group == 'constraints':
        result.constraints.append(line)
    else:
        result.groups.setdefault(group, []).append(line)


def _parse_file(root: Path, path: Path, group: str, result: Requirements, stack: tuple[Path, ...]) -> None:
    if path in stack:
        raise ConfigError(f'{path.relative_to(root)} 存在循环引用。')
    rows = [(i, line.partition(' #')[0].strip()) for i, line in enumerate(path.read_text().splitlines(), 1)
            if line.strip() and not line.lstrip().startswith('#')]
    if path.suffix == '.txt' and rows and group != 'constraints' and all('==' in value for _, value in rows):
        raise ConfigError(f'{path.relative_to(root)}:{rows[0][0]} 全部版本固定，无法区分直接依赖与冻结清单。请确认直接依赖来源。')
    for number, line in rows:
        where = f'{path.relative_to(root)}:{number}'
        if SECRET.search(line):
            raise ConfigError(f'{where} 包含凭据，请改用外部认证。')
        _parse_line(root, path, line, where, group, result, (*stack, path))


def requirements(root: Path) -> Requirements:
    root = root.resolve()
    result = Requirements()
    for stem, group in [('requirements', 'project'), ('requirements-dev', 'dev'), ('requirements-test', 'test'), ('constraints', 'constraints')]:
        paths = [root / f'{stem}.{suffix}' for suffix in ('in', 'txt')]
        source = next((p for p in paths if p.is_file()), None)
        if source:
            _parse_file(root, source, group, result, ())
    return result


def _merged(existing: list[str], additions: list[str], group: str) -> list[str]:
    values = list(existing)
    for dep in additions:
        if dep in values:
            continue
        if any(req_name(item) == req_name(dep) for item in values if isinstance(item, str)):
            raise ConfigError(f'{group} 中 {req_name(dep)} 的声明不同，请先确认。')
        values.append(dep)
    return values


def _constraints(text: str, constraints: list[str]) -> str:
    if not constraints:
        return text
    existing = tomllib.loads(text).get('tool', {}).get('uv', {}).get('constraint-dependencies', [])
    values = _merged(existing, constraints, 'constraints')
    if values == existing:
        return text
    if existing or re.search(r'(?m)^\s*\[tool\.uv\]', text):
        raise ConfigError('pyproject.toml 已配置 tool.uv，请先确认合并约束。')
    changed = text.rstrip() + '\n\n[tool.uv]\nconstraint-dependencies = ' + json.dumps(values) + '\n'
    tomllib.loads(changed)
    return changed


def _python_floor(root: Path) -> str:
    path = root / '.python-version'
    if not path.is_file():
        raise ConfigError('请在 .python-version 中指定目标 Python 版本，或在 [project] 中声明 requires-python。')
    version = re.fullmatch(r'(?:cpython-)?(3\.\d+(?:\.\d+)?)', path.read_text().strip())
    if version is None:
        raise ConfigError('.python-version 无法确定 Python 版本下限，请在 [project] 中声明 requires-python。')
    return '>=' + version[1]


def project_text(root: Path, deps: Requirements) -> str:
    path = root / 'pyproject.toml'
    text = path.read_text() if path.exists() else ''
    data = metadata(root)
    project = data.get('project')
    if project is None:
        if (root / 'setup.py').exists() or (root / 'setup.cfg').exists() or 'build-system' in data:
            raise ConfigError('旧式项目元数据请先转换为 [project]。')
        name = re.sub('[^a-z0-9]+', '-', root.name.lower()).strip('-') or 'project'
        text = set_key(set_key(text, 'project', 'name', name), 'project', 'version', '0.1.0')
        text = set_key(text, 'project', 'requires-python', _python_floor(root))
    elif set(project.get('dynamic', [])) & {'dependencies', 'optional-dependencies'}:
        raise ConfigError('pyproject.toml 的动态依赖需先确认来源。')
    for group, values in deps.groups.items():
        section, key = ('project', 'dependencies') if group == 'project' else ('dependency-groups', group)
        existing = data.get(section, {}).get(key, [])
        text = set_key(text, section, key, _merged(existing, values, group))
    if 'test' in deps.groups or any(group == 'test' for group, _, _ in deps.paths):
        groups = tomllib.loads(text).get('dependency-groups', {})
        if 'test' not in groups:
            text = set_key(text, 'dependency-groups', 'test', [])
        include = {'include-group': 'test'}
        dev = groups.get('dev', [])
        if include not in dev:
            text = set_key(text, 'dependency-groups', 'dev', [*dev, include])
    return _constraints(text, deps.constraints)


def inspect(root: Path) -> list[str]:
    files = sorted(root.glob('requirements*.txt')) + sorted(root.glob('requirements*.in'))
    known = {'requirements', 'requirements-test', 'requirements-dev'}
    for path in files:
        if path.stem not in known:
            raise ConfigError(f'{path.name}:1 依赖组用途需要确认。')
        print(f'保留发布或下游清单 {path.name}')
    for name in ('poetry.lock', 'Pipfile', 'Pipfile.lock', 'pdm.lock', 'uv.toml'):
        if (root / name).exists():
            raise ConfigError(f'{name} 已指定其他依赖来源，请先确认。')
    data = metadata(root)
    if not files and 'project' not in data:
        raise ConfigError('未找到 PEP 621 或直接依赖声明。')
    uv = data.get('tool', {}).get('uv', {})
    if any(k in uv for k in ('index', 'index-url', 'extra-index-url', 'workspace', 'sources')):
        raise ConfigError('pyproject.toml 已配置索引、工作区或自定义来源，请先确认。')
    project_text(root, requirements(root))
    return ['pyproject.toml', 'uv.lock']


def generate(root: Path, version: str) -> None:
    deps = requirements(root)
    (root / 'pyproject.toml').write_text(project_text(root, deps))
    for group, path, editable in deps.paths:
        args = ['--group', group] if group != 'project' else []
        if editable:
            args.append('--editable')
        run(root, ['uv', 'add', '--frozen', *args, path], 'uv add 本地依赖')
    run(root, ['uv', 'lock'], 'uv lock')


def verify(root: Path) -> None:
    data = metadata(root)
    args = ['uv', 'sync', '--locked']
    extras = data.get('project', {}).get('optional-dependencies', {})
    if isinstance(extras, dict):
        for name in ('dev', 'test'):
            if name in extras:
                args += ['--extra', name]
    groups = data.get('dependency-groups', {})
    if isinstance(groups, dict) and 'test' in groups:
        args += ['--group', 'test']
    run(root, args, 'uv sync --locked')
    python = str(root / '.venv' / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python'))
    if (root / 'tests').is_dir() or list(root.glob('test_*.py')) or 'pytest' in data.get('tool', {}):
        has_pytest = run(root, [python, '-c', 'import importlib.util; print(importlib.util.find_spec("pytest") is not None)'], '检查 pytest')
        if has_pytest == 'True':
            run(root, [python, '-m', 'pytest'], 'python -m pytest')
        else:
            start = 'tests' if (root / 'tests').is_dir() else '.'
            script = ('import unittest,sys; s=unittest.defaultTestLoader.discover(sys.argv[1]); '
                      'sys.exit(not (s.countTestCases() and unittest.TextTestRunner().run(s).wasSuccessful()))')
            run(root, [python, '-c', script, start], 'python unittest discover')
    if 'build-system' in data:
        run(root, ['uv', 'build'], 'uv build')
    for name in data.get('project', {}).get('scripts', {}):
        if not re.fullmatch(r'[\w.-]+', name) or name in {'.', '..'}:
            raise ConfigError('pyproject.toml 含无效的可执行入口名称。')
        run(root, [str(Path(python).parent / name), '--help'], f'{name} --help')
