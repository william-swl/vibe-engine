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

from .messages import tr
from . import migration_ci, migration_npm, migration_pip
from .config import ConfigError
from .migration_io import SECRET, publish, run, snapshot


def register(commands: argparse._SubParsersAction, shared: argparse.ArgumentParser) -> argparse._SubParsersAction:
    deps = commands.add_parser('deps', help=tr("Dependency management"))
    operations = deps.add_subparsers(dest='operation', required=True)
    parser = operations.add_parser('migrate', parents=[shared], help=tr("Preview or apply a dependency migration"))
    parser.add_argument('--to', choices=['pnpm', 'uv'], help=tr("Select the target for mixed dependency roots"))
    parser.add_argument('--apply', action='store_true', help=tr("Validate in isolation and apply passing changes"))
    parser.add_argument('--expect', help=tr("Require this preview fingerprint"))
    parser.add_argument('--verify', action='append', default=[], metavar='COMMAND', help=tr("Extra isolated verification command (repeatable)"))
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
        raise ConfigError(tr("Use --root for the dependency root and --to pnpm or --to uv for mixed projects."))
    return found[0]


def entrypoints(root: Path, files: list[str], tool: str) -> None:
    pattern = rb'\b(?:npm|npx|package-lock)\b' if tool == 'pnpm' else rb'\b(?:pip3?|requirements)\b'
    for name in files:
        path = root / name
        if not (path.suffix in {'.yml', '.yaml', '.sh', '.toml'} or path.name in {'Dockerfile', 'Makefile', 'package.json'}):
            continue
        for number, line in enumerate(path.read_bytes().splitlines(), 1):
            if re.search(pattern, line):
                print(tr("Review script, CI or cache entry {0}:{1}").format(name, number))


def _outputs(stage: Path, changes: list[str], *, verified: bool = False) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    for item in changes:
        if item.startswith('-'):
            path = stage / item[1:]
            if verified and (path.exists() or path.is_symlink()):
                raise ConfigError(tr("Validation recreated {0}. Review build scripts.").format(item[1:]))
            result[item[1:]] = None
            continue
        path = stage / item
        if path.is_symlink() or not path.is_file():
            raise ConfigError(tr("Generated file {0} missing or not a regular file.").format(item))
        data = path.read_bytes()
        if SECRET.search(data.decode()):
            raise ConfigError(tr("Credentials found in generated file {0}. Stopped.").format(item))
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
        print(tr("{0} already has {1}.").format(root, lock))
        return 0
    migration_ci.boundaries(root, tool)
    changes = module.inspect(base)
    version_text = run(tmp, [tool, '--version'], f'{tool} --version', report=False)
    version = version_text.removeprefix('uv ').split()[0]
    if not re.fullmatch(r'\d+\.\d+\.\d+[\w.+-]*', version):
        raise ConfigError(tr("Cannot determine {0} version.").format(tool))
    ci = migration_ci.edits(base, version, workspace='pnpm-workspace.yaml' in changes) if tool == 'pnpm' else {}
    scripts = migration_ci.original_ci_scripts(base) if tool == 'pnpm' else []
    changes = list(dict.fromkeys([*ci, *changes]))
    digest = hashlib.sha256(json.dumps([str(root), original, tool, version, args.verify]).encode()).hexdigest()
    print(tr("{0}  {1} → {2} {3}\nFile changes {4}\nPreview fingerprint --expect {5}").format(root, "npm" if tool == "pnpm" else "pip", tool, version, ", ".join(changes), digest))
    entrypoints(base, list(original), tool)
    if args.expect and args.expect != digest:
        raise ConfigError(tr("Inputs changed since preview. Preview again."))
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
                raise ConfigError(tr("Validation directory changed: {0}.").format(directory))
            run(cwd, ['pnpm', 'run', script], f'{directory}: pnpm run {script}')
        for command in args.verify:
            run(clean, shlex.split(command), tr("Custom validation"))
        if _outputs(clean, changes, verified=True) != outputs:
            raise ConfigError(tr("Validation modified pending files. Review build scripts."))
        migration_ci.boundaries(root, tool)
        publish(root, original, outputs)
        print(tr("Validated and applied to {0}").format(root))
    return 0


def migrate(args: argparse.Namespace) -> int:
    try:
        root = Path(args.root or '.').resolve(strict=True)
        with tempfile.TemporaryDirectory() as directory:
            return _migrate(args, root, Path(directory).resolve())
    except (ConfigError, OSError, ValueError, IndexError, TypeError, AttributeError, KeyError) as error:
        if isinstance(error, ConfigError):
            print(tr("Migration stopped: {0}").format(error), file=sys.stderr)
        else:
            print(tr("Migration stopped: {0}. Check formats, permissions and tool versions.").format(type(error).__name__), file=sys.stderr)
        return 2
