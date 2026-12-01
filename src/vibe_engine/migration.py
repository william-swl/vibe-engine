from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

from . import migration_ci, migration_npm, migration_pip
from .config import ConfigError
from .migration_io import SECRET, publish, run, snapshot


def register(commands: argparse._SubParsersAction, shared: argparse.ArgumentParser) -> argparse._SubParsersAction:
    deps = commands.add_parser('deps', help='依赖管理')
    operations = deps.add_subparsers(dest='operation', required=True)
    parser = operations.add_parser('migrate', parents=[shared], help='预览或应用依赖根迁移')
    parser.add_argument('--to', choices=['pnpm', 'uv'], help='同一根有两类依赖时选择目标')
    parser.add_argument('--apply', action='store_true', help='在隔离副本中验证，成功后更新文件')
    parser.add_argument('--expect', help='仅在源文件匹配预览指纹时应用')
    parser.add_argument('--verify', action='append', default=[], metavar='COMMAND', help='追加在隔离目录运行的验证命令，可重复')
    parser.set_defaults(handler=migrate)
    return operations


def target(root: Path, requested: str | None) -> str:
    found = []
    if any((root / name).exists() for name in ('package-lock.json', 'pnpm-lock.yaml')):
        found.append('pnpm')
    if (root / 'pyproject.toml').exists() or list(root.glob('requirements*.txt')) or (root / 'requirements.in').exists():
        found.append('uv')
    if requested in found:
        return str(requested)
    if requested or len(found) != 1:
        raise ConfigError('请用 --root 指定依赖根；混合根用 --to pnpm 或 --to uv 选择来源。')
    return found[0]


def entrypoints(root: Path, files: list[str], tool: str) -> None:
    pattern = rb'\b(?:npm|npx|package-lock)\b' if tool == 'pnpm' else rb'\b(?:pip3?|requirements)\b'
    for name in files:
        path = root / name
        if not (path.suffix in {'.yml', '.yaml', '.sh', '.toml'} or path.name in {'Dockerfile', 'Makefile', 'package.json'}):
            continue
        for number, line in enumerate(path.read_bytes().splitlines(), 1):
            if re.search(pattern, line):
                print(f'需审查的脚本、CI 或缓存入口 {name}:{number}')


def _outputs(stage: Path, changes: list[str], *, verified: bool = False) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    for item in changes:
        if item.startswith('-'):
            path = stage / item[1:]
            if verified and (path.exists() or path.is_symlink()):
                raise ConfigError(f'验证重新生成了待删除的 {item[1:]}，请检查构建脚本。')
            result[item[1:]] = None
            continue
        path = stage / item
        if path.is_symlink() or not path.is_file():
            raise ConfigError(f'生成文件 {item} 缺失或不是普通文件。')
        data = path.read_bytes()
        if SECRET.search(data.decode()):
            raise ConfigError(f'生成文件 {item} 含凭据，已停止应用。')
        result[item] = data
    return result


def _candidate(clean: Path, outputs: dict[str, bytes | None]) -> None:
    for name, data in outputs.items():
        path = clean / name
        if data is None:
            path.unlink()
        else:
            path.write_bytes(data)


def _migrate(args: argparse.Namespace, root: Path, tmp: Path) -> int:
    tool = target(root, args.to)
    module = migration_npm if tool == 'pnpm' else migration_pip
    base = tmp / 'source' / root.name
    base.mkdir(parents=True)
    original = snapshot(root, base)
    lock = 'pnpm-lock.yaml' if tool == 'pnpm' else 'uv.lock'
    if lock in original and (tool == 'uv' or 'package-lock.json' not in original):
        print(f'{root} 已有 {lock}。')
        return 0
    migration_ci.boundaries(root, tool)
    changes = module.inspect(base)
    version_text = run(tmp, [tool, '--version'], f'{tool} --version', report=False)
    version = version_text.removeprefix('uv ').split()[0]
    if not re.fullmatch(r'\d+\.\d+\.\d+[\w.+-]*', version):
        raise ConfigError(f'无法确定 {tool} 版本。')
    ci = migration_ci.edits(base, version, workspace='pnpm-workspace.yaml' in changes) if tool == 'pnpm' else {}
    scripts = migration_ci.original_ci_scripts(base) if tool == 'pnpm' else []
    changes = list(dict.fromkeys([*ci, *changes]))
    digest = hashlib.sha256(json.dumps([str(root), original, tool, version, args.verify]).encode()).hexdigest()
    print(f'{root}  {"npm" if tool == "pnpm" else "pip"} → {tool} {version}\n文件变更 {", ".join(changes)}\n预览指纹 --expect {digest}')
    entrypoints(base, list(original), tool)
    if args.expect and args.expect != digest:
        raise ConfigError('源文件或迁移参数与预览指纹不一致，请重新预览。')
    if args.apply:
        generated = tmp / 'generate' / root.name
        clean = tmp / 'verify' / root.name
        shutil.copytree(base, generated)
        for name, text in ci.items():
            (generated / name).write_text(text)
        module.generate(generated, version)
        outputs = _outputs(generated, changes)
        shutil.copytree(base, clean)
        _candidate(clean, outputs)
        module.verify(clean)
        for directory, script in scripts:
            cwd = clean / directory
            if cwd.resolve() != cwd or not cwd.is_dir():
                raise ConfigError(f'验证目录 {directory} 已变化。')
            run(cwd, ['pnpm', 'run', script], f'{directory}: pnpm run {script}')
        for command in args.verify:
            run(clean, shlex.split(command), '自定义验证')
        if _outputs(clean, changes, verified=True) != outputs:
            raise ConfigError('验证修改了待应用的文件，请检查构建脚本。')
        migration_ci.boundaries(root, tool)
        publish(root, original, outputs)
        print(f'已通过验证并应用到 {root}')
    return 0


def migrate(args: argparse.Namespace) -> int:
    try:
        root = Path(args.root or '.').resolve(strict=True)
        with tempfile.TemporaryDirectory() as directory:
            return _migrate(args, root, Path(directory).resolve())
    except (ConfigError, OSError, ValueError, IndexError, TypeError, AttributeError, KeyError) as error:
        if isinstance(error, ConfigError):
            print(f'迁移中止：{error}', file=sys.stderr)
        else:
            print(f'迁移中止：{type(error).__name__}，请核对文件格式、权限和工具版本。', file=sys.stderr)
        return 2
