from __future__ import annotations

import json
import posixpath
import re
from fnmatch import fnmatchcase
from pathlib import Path

from .messages import tr
from .config import ConfigError

NODE_IMAGE = re.compile(
    r'\s*FROM\s+(?:docker\.io/)?(?:library/)?node:(\d+)(?:\.(\d+)(?:\.\d+)?)?'
    r'(?:-[\w.-]+)?(?:\s+AS\s+[\w.-]+)?\s*', re.IGNORECASE,
)
MINIMUM_NODE = {8: (16, 14), 9: (18, 12), 10: (18, 12), 11: (22, 13)}
MANIFESTS = {'package.json', 'pnpm-lock.yaml'}


def is_dockerfile(path: Path) -> bool:
    return path.name in {'Dockerfile', 'Containerfile'} or path.name.startswith(('Dockerfile.', 'Containerfile.')) \
        or path.suffix in {'.Dockerfile', '.Containerfile'}


def _base(lines: list[str], name: str, version: str, workspace: bool) -> int:
    stages = [i for i, line in enumerate(lines) if re.match(r'\s*FROM(?:\s|$)', line, re.IGNORECASE)]
    if len(stages) != 1:
        line = stages[1] + 1 if len(stages) > 1 else 1
        raise ConfigError(tr("{0}:{1} configure pnpm manually for multi-stage Dockerfiles or missing FROM.").format(name, line))
    index = stages[0]
    image = NODE_IMAGE.fullmatch(lines[index])
    minimum = MINIMUM_NODE.get(int(version.split('.')[0]))
    if image is None or minimum is None:
        raise ConfigError(tr("{0}:{1} verify the image supports pnpm@{2}.").format(name, index + 1, version))
    major, minor = int(image[1]), int(image[2]) if image[2] else minimum[1]
    if (major, minor) < minimum:
        raise ConfigError(tr("{0}:{1} pnpm@{2} requires Node {3}.{4} or newer. Update the base image.").format(name, index + 1, version, minimum[0], minimum[1]))
    if workspace:
        raise ConfigError(tr("{0}:{1} copy the workspace configuration and member manifests before installation.").format(name, index + 1))
    return index


def _copy(args: str, workdir: str) -> tuple[str | None, set[str]]:
    parts = json.loads(args) if args.startswith('[') else args.split()
    if (not isinstance(parts, list) or len(parts) < 2
            or any(not isinstance(p, str) or not re.fullmatch(r'[\w./*?-]+', p) or p.startswith('--') for p in parts)):
        return None, set()
    sources, destination = parts[:-1], parts[-1]
    if posixpath.normpath(posixpath.join(workdir, destination)) != workdir:
        return None, set()
    local = {posixpath.normpath(source.lstrip('/')) for source in sources}
    if '.' in local:
        return None, MANIFESTS
    copied = MANIFESTS & local
    if 'package*.json' in local:
        copied.add('package.json')
        if 'pnpm-lock.yaml' not in copied:
            parts.insert(-1, 'pnpm-lock.yaml')
            return (json.dumps(parts) if args.startswith('[') else ' '.join(parts)), MANIFESTS
    return None, copied


def _ignored(path: Path, required: str) -> int:
    if not path.is_file():
        return 0
    excluded = 0
    for number, line in enumerate(path.read_text().splitlines(), 1):
        rule = line.strip()
        if not rule or rule.startswith('#'):
            continue
        pattern = posixpath.normpath(rule.removeprefix('!').strip().lstrip('/')).removeprefix('**/')
        if fnmatchcase(required, pattern):
            excluded = 0 if rule.startswith('!') else number
    return excluded


def _check_context(root: Path, path: Path) -> None:
    ignore = path.with_name(path.name + '.dockerignore')
    if not ignore.is_file():
        ignore = root / '.dockerignore'
    for required in sorted(MANIFESTS):
        number = _ignored(ignore, required)
        if number:
            raise ConfigError(tr("{0}:{1} excludes {2} from the build context. Update ignore rules.").format(ignore.relative_to(root), number, required))


def _dependencies(lines: list[str], name: str) -> None:
    workdir = '/'
    copied: dict[str, set[str]] = {}
    for i, line in enumerate(lines):
        where = f'{name}:{i + 1}'
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        op, *args = line.strip().split(maxsplit=1)
        if line.rstrip().endswith(('\\', '`')) or '<<' in line:
            raise ConfigError(tr("{0} uses Dockerfile continuations or heredocs. Configure pnpm manually.").format(where))
        value = args[0] if args else ''
        if op.upper() == 'WORKDIR':
            if not re.fullmatch(r'[\w./-]+', value):
                raise ConfigError(tr("{0} has an ambiguous WORKDIR. Configure pnpm manually.").format(where))
            workdir = posixpath.normpath(posixpath.join(workdir, value))
        elif op.upper() == 'COPY':
            replacement, found = _copy(value, workdir)
            copied.setdefault(workdir, set()).update(found)
            if replacement:
                lines[i] = line[:len(line) - len(line.lstrip())] + 'COPY ' + replacement
        elif value == 'pnpm install --frozen-lockfile' and copied.get(workdir) != MANIFESTS:
            raise ConfigError(tr("{0} copy package.json and pnpm-lock.yaml into the install WORKDIR first.").format(where))


def convert(root: Path, path: Path, lines: list[str], version: str, *, workspace: bool) -> None:
    name = path.relative_to(root).as_posix()
    index = _base(lines, name, version, workspace)
    _check_context(root, path)
    _dependencies(lines, name)
    lines.insert(index + 1, f'RUN npm install --global --engine-strict pnpm@{version}')
