from __future__ import annotations

import json
import re
from pathlib import Path

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from .messages import tr
from . import migration_docker, migration_npm
from .config import ConfigError, tomllib
from .migration_io import sources

OLD = re.compile(r'\b(?:npm|npx)\b|package-lock\.json|npm-shrinkwrap\.json')
COMMAND = re.compile(r'(?P<lead>\s*(?:(?:-\s*)?run:\s*|RUN\s+)?)npm\s+(?P<cmd>ci|install|test|run\s+[\w:.-]+)\s*')
CACHE = re.compile(r'''(\s*cache:\s*)(['"]?)npm\2(\s*)''')
HASH_ARG = r"""(?:'[^']*'|"[^"]*")"""
HASH_FILES = rf'\bhashFiles\(\s*{HASH_ARG}(?:\s*,\s*{HASH_ARG})*\s*\)'
LOCK_NAME = re.compile(r'(?<![\w.-])package-lock\.json(?![\w./-])')
CACHE_KEY_PART = re.compile(HASH_FILES + r'|\bnpm-')
CACHE_FIELD = re.compile(r'^\s*(cache-dependency-path|key|restore-keys)\s*:')
PNPM_RUN = re.compile(r'^\s*pnpm\s', re.MULTILINE)


def _mapping(node: Node | None) -> dict[str, Node]:
    if not isinstance(node, MappingNode):
        return {}
    return {key.value: value for key, value in node.value if isinstance(key, ScalarNode)}


def _scalar(node: Node | None) -> str:
    return node.value if isinstance(node, ScalarNode) else ''


def _workflow(text: str, name: str) -> dict[str, Node]:
    try:
        return _mapping(yaml.compose(text, Loader=yaml.SafeLoader))
    except yaml.YAMLError as error:
        raise ConfigError(tr("Cannot read workflow {0}.").format(name)) from error


def _steps(job: dict[str, Node]) -> list[Node]:
    steps = job.get('steps')
    return steps.value if isinstance(steps, SequenceNode) else []


def _uses(step: dict[str, Node], action: str) -> bool:
    return _scalar(step.get('uses')).lower().startswith(action.lower() + '@')


def _requires_pnpm(step: dict[str, Node]) -> bool:
    return bool(PNPM_RUN.search(_scalar(step.get('run')))) or (
        _uses(step, 'actions/setup-node') and _scalar(_mapping(step.get('with')).get('cache')) == 'pnpm'
    )


def _needs_setup(before: list[Node], after: list[Node]) -> bool:
    return any(_requires_pnpm(_mapping(new)) and not _requires_pnpm(_mapping(old)) for old, new in zip(before, after))


def _setup_line(name: str, nodes: list[Node], lines: list[str]) -> tuple[int, str] | None:
    steps = [_mapping(node) for node in nodes]
    first = next(i for i, step in enumerate(steps) if _requires_pnpm(step))
    setups = [i for i, step in enumerate(steps) if _uses(step, 'pnpm/action-setup')]
    if setups:
        if any(i < first and 'if' not in steps[i] for i in setups):
            return None
        raise ConfigError(tr("{0} move pnpm/action-setup before the first pnpm use.").format(name))
    for i, step in enumerate(steps[:first + 1]):
        if _uses(step, 'actions/setup-node'):
            mark = nodes[i].start_mark
            if mark is not None and (prefix := re.fullmatch(r'( *)- +', lines[mark.line][:mark.column])):
                return mark.line, prefix[1] + '- uses: pnpm/action-setup@v4'
    raise ConfigError(tr("{0} add pnpm/action-setup and verify install order.").format(name))


def _setup_jobs(text: str, changed: str, name: str) -> str:
    before = _mapping(_workflow(text, name).get('jobs'))
    after = _mapping(_workflow(changed, name).get('jobs'))
    lines = changed.splitlines()
    additions = []
    for job, node in after.items():
        steps = _steps(_mapping(node))
        if _needs_setup(_steps(_mapping(before.get(job))), steps):
            insertion = _setup_line(f'{name} jobs.{job}', steps, lines)
            if insertion is not None:
                additions.append(insertion)
    for index, line in sorted(set(additions), reverse=True):
        lines.insert(index, line)
    return '\n'.join(lines) + ('\n' if changed.endswith('\n') else '')


def _candidate(path: Path) -> bool:
    return (path.suffix in {'.yaml', '.yml', '.sh', '.bash', '.zsh'}
            or path.name in {'package.json', 'Makefile', 'Jenkinsfile', 'engine.toml'}
            or migration_docker.is_dockerfile(path))


def _line(line: str, where: str, cache_field: str = '') -> str:
    replacement = LOCK_NAME.sub('pnpm-lock.yaml', line)
    if not cache_field and (field := CACHE_FIELD.match(line)) and (field[1] != 'key' or 'hashFiles(' in line):
        cache_field = field[1]
    if cache_field == 'cache-dependency-path' and 'npm-shrinkwrap.json' not in replacement:
        return replacement
    if cache_field in ('key', 'restore-keys'):
        replacement = CACHE_KEY_PART.sub(lambda part: 'pnpm-' if part[0] == 'npm-' else part[0], replacement)
    cache = CACHE.fullmatch(replacement)
    if cache:
        return cache[1] + cache[2] + 'pnpm' + cache[2] + cache[3]
    match = COMMAND.fullmatch(replacement)
    if match:
        cmd = match['cmd']
        return match['lead'] + ('pnpm install --frozen-lockfile' if cmd in {'ci', 'install'} else 'pnpm ' + cmd)
    unhandled = replacement
    if cache_field or '${{' in line:
        unhandled = re.sub(HASH_FILES, lambda part: 'npm-shrinkwrap.json' if 'npm-shrinkwrap.json' in part[0] else '', replacement)
    if OLD.search(unhandled) and not line.lstrip().startswith('#'):
        raise ConfigError(tr("{0} update ambiguous npm commands or cache references first.").format(where))
    return replacement


def _json_scripts(text: str, name: str) -> str:
    data = json.loads(text)
    scripts = migration_npm.scripts(data, name)
    changed = False
    for script, command in scripts.items():
        if OLD.search(command):
            scripts[script] = _line(command, f'{name} scripts.{script}')
            changed = True
    return json.dumps(data, indent=2, ensure_ascii=False) + '\n' if changed else text


def _field_lines(field: str, node: Node | None, lines: list[str]) -> range:
    if not isinstance(node, ScalarNode) or node.start_mark is None or node.end_mark is None:
        return range(0)
    start, end = node.start_mark, node.end_mark
    if not re.fullmatch(rf'''\s*(?:-\s+)?(?:{field}|'{field}'|"{field}")\s*:\s*''', lines[start.line][:start.column]):
        return range(0)
    if lines[start.line][start.column:].startswith(('&', '!')):
        return range(0)
    if end.column and not re.fullmatch(r'\s*(?:#.*)?', lines[end.line][end.column:]):
        return range(0)
    return range(start.line, end.line + bool(end.column))


def _workflow_lines(text: str, name: str, lines: list[str]) -> tuple[set[int], list[tuple[range, str]]]:
    workflow = _workflow(text, name)
    scopes = [workflow]
    caches = []
    for item in _mapping(workflow.get('jobs')).values():
        job = _mapping(item)
        steps = [_mapping(step) for step in _steps(job)]
        scopes.extend([job, *steps])
        for step in steps:
            action = _scalar(step.get('uses')).lower().partition('@')[0]
            fields = ('cache-dependency-path',) if action == 'actions/setup-node' else (
                ('key', 'restore-keys') if action in ('actions/cache', 'actions/cache/save', 'actions/cache/restore') else ()
            )
            settings = _mapping(step.get('with'))
            for field in fields:
                if span := _field_lines(field, settings.get(field), lines):
                    caches.append((span, field))
    display = {line for scope in scopes for line in _field_lines('name', scope.get('name'), lines)}
    return display, caches


def _convert(root: Path, path: Path, version: str, *, workspace: bool) -> str:
    text = path.read_text()
    name = path.relative_to(root).as_posix()
    if path.name == 'package.json':
        return _json_scripts(text, name)
    original = text.splitlines()
    workflow = name.startswith('.github/workflows/') and path.suffix in {'.yml', '.yaml'}
    display, caches = _workflow_lines(text, name, original) if workflow else (set(), [])
    handled = display | {i for span, _ in caches for i in span}
    lines = [line if i in handled else _line(line, f'{name}:{i + 1}') for i, line in enumerate(original)]
    for span, field in caches:
        block = '\n'.join(original[span.start:span.stop])
        lines[span.start:span.stop] = _line(block, f'{name}:{span.start + 1}', field).split('\n')
    if lines != original and migration_docker.is_dockerfile(path):
        migration_docker.convert(root, path, lines, version, workspace=workspace)
    changed = '\n'.join(lines) + ('\n' if text.endswith('\n') else '')
    if changed != text and workflow:
        changed = _setup_jobs(text, changed, name)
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
            raise ConfigError(tr("{0} [[dependency_root]] {1} points outside the selected root.").format(path, manager))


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
                raise ConfigError(tr("{0}:{1} references npm outside the root. Review commands and caches.").format(parent / name, number))


def _default_directory(scope: dict[str, Node]) -> Node | None:
    defaults = _mapping(scope.get('defaults'))
    return _mapping(defaults.get('run')).get('working-directory')


def _script_directory(root: Path, directory: Node | None, where: str) -> Path:
    if directory is None:
        return Path('.')
    value = _scalar(directory)
    path = Path(value)
    if not value or '${{' in value or path.is_absolute() or '..' in path.parts or not (root / path).is_dir():
        raise ConfigError(tr("Cannot resolve working-directory in the migration copy at {0}: {1}.").format(where, value))
    return path


def original_ci_scripts(root: Path) -> list[tuple[Path, str]]:
    scripts = set()
    for name in sources(root):
        if name.parts[:2] != ('.github', 'workflows') or name.suffix not in {'.yml', '.yaml'}:
            continue
        workflow = _workflow((root / name).read_text(), name.as_posix())
        for job_name, node in _mapping(workflow.get('jobs')).items():
            job = _mapping(node)
            default = _default_directory(job) or _default_directory(workflow)
            for item in _steps(job):
                step = _mapping(item)
                for line in _scalar(step.get('run')).splitlines():
                    match = COMMAND.fullmatch(line)
                    if match and match['cmd'].startswith('run '):
                        script = match['cmd'].split()[1]
                        if script not in {'test', 'build'}:
                            directory = _script_directory(root, step.get('working-directory', default), f'{name} jobs.{job_name}')
                            scripts.add((directory, script))
    return sorted(scripts)
