from __future__ import annotations

import json
import posixpath
import re
from fnmatch import fnmatchcase
from pathlib import Path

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
        raise ConfigError(f'{name}:{line} 无法自动转换多阶段或无 FROM 的 Dockerfile，请先调整镜像内的 pnpm 安装。')
    index = stages[0]
    image = NODE_IMAGE.fullmatch(lines[index])
    minimum = MINIMUM_NODE.get(int(version.split('.')[0]))
    if image is None or minimum is None:
        raise ConfigError(f'{name}:{index + 1} 无法确认基础镜像能安装 pnpm@{version}，请先配置镜像内的工具链。')
    major, minor = int(image[1]), int(image[2]) if image[2] else minimum[1]
    if (major, minor) < minimum:
        raise ConfigError(f'{name}:{index + 1} pnpm@{version} 要求 Node {minimum[0]}.{minimum[1]} 或更新版本，请先更新基础镜像。')
    if workspace:
        raise ConfigError(f'{name}:{index + 1} 请先调整 Dockerfile，确保镜像复制 pnpm 工作区配置及成员清单后再安装。')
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
            raise ConfigError(f'{ignore.relative_to(root)}:{number} 将 {required} 排除在构建上下文之外，请先更新忽略规则。')


def _dependencies(lines: list[str], name: str) -> None:
    workdir = '/'
    copied: dict[str, set[str]] = {}
    for i, line in enumerate(lines):
        where = f'{name}:{i + 1}'
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        op, *args = line.strip().split(maxsplit=1)
        if line.rstrip().endswith(('\\', '`')) or '<<' in line:
            raise ConfigError(f'{where} Dockerfile 含续行或 heredoc，请先调整镜像内的 pnpm 安装。')
        value = args[0] if args else ''
        if op.upper() == 'WORKDIR':
            if not re.fullmatch(r'[\w./-]+', value):
                raise ConfigError(f'{where} 无法确认 WORKDIR，请先调整镜像内的 pnpm 安装。')
            workdir = posixpath.normpath(posixpath.join(workdir, value))
        elif op.upper() == 'COPY':
            replacement, found = _copy(value, workdir)
            copied.setdefault(workdir, set()).update(found)
            if replacement:
                lines[i] = line[:len(line) - len(line.lstrip())] + 'COPY ' + replacement
        elif value == 'pnpm install --frozen-lockfile' and copied.get(workdir) != MANIFESTS:
            raise ConfigError(f'{where} 请先把 package.json 和 pnpm-lock.yaml COPY 到安装命令的 WORKDIR。')


def convert(root: Path, path: Path, lines: list[str], version: str, *, workspace: bool) -> None:
    name = path.relative_to(root).as_posix()
    index = _base(lines, name, version, workspace)
    _check_context(root, path)
    _dependencies(lines, name)
    lines.insert(index + 1, f'RUN npm install --global --engine-strict pnpm@{version}')
