from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from vibe_engine.cli import main


def invoke(root: Path, *flags: str) -> int:
    return main(['deps', 'migrate', '--root', str(root), *flags])


def test_workspace_verified_before_publication(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pkg = tmp_path / 'packages/lib'
    pkg.mkdir(parents=True)
    (pkg / 'package.json').write_text(json.dumps({'name': 'local-lib', 'version': '1.0.0', 'main': 'index.js',
                                                  'scripts': {'build': 'node -e "process.exit(17)"'}}))
    (pkg / 'index.js').write_text('module.exports = 42;')
    root = tmp_path / 'package.json'
    root.write_text(json.dumps({'name': 'root', 'version': '1.0.0', 'private': True, 'workspaces': ['packages/*'],
                                'dependencies': {'local-lib': '1.0.0'}, 'scripts': {
                                    'postinstall': '''node -e "require('fs').writeFileSync('installed','yes')"''',
                                    'integration': '''node -e "if(!require('fs').existsSync('installed'))process.exit(1)"''',
                                    'test': 'node -e "if(require(\'local-lib\')!==42)process.exit(1)"'}}))
    subprocess.run(['npm', 'install', '--package-lock-only', '--no-audit', '--ignore-scripts'], cwd=tmp_path, check=True)
    ci = tmp_path / '.github/workflows/ci.yml'
    ci.parent.mkdir(parents=True)
    ci.write_text('jobs:\n  test:\n    steps:\n      - uses: actions/setup-node@v4\n        with:\n          cache: npm\n          cache-dependency-path: package-lock.json\n      - run: npm ci\n      - run: npm test\n      - run: npm run integration\n')
    lock = tmp_path / 'package-lock.json'
    before = (root.read_bytes(), lock.read_bytes())
    assert invoke(tmp_path) == 0
    token = capsys.readouterr().out.split('--expect ')[1].split()[0]
    assert invoke(tmp_path, '--apply', '--expect', token) == 2
    assert (root.read_bytes(), lock.read_bytes()) == before
    assert not (tmp_path / 'pnpm-lock.yaml').exists()
    manifest = pkg / 'package.json'
    manifest.write_text(manifest.read_text().replace('exit(17)', 'exit(0)'))
    assert invoke(tmp_path, '--apply', '--expect', token) == 2
    assert invoke(tmp_path, '--apply') == 0
    assert 'cache: pnpm' in ci.read_text()
    assert 'cache-dependency-path: pnpm-lock.yaml' in ci.read_text()
    assert 'pnpm install --frozen-lockfile' in ci.read_text()
    assert ci.read_text().index('pnpm/action-setup@') < ci.read_text().index('actions/setup-node@')
    assert not lock.exists()
    assert not (tmp_path / 'node_modules').exists()
    assert json.loads(root.read_text())['packageManager'].startswith('pnpm@')
    target = tmp_path / 'pnpm-lock.yaml'
    stamp = target.stat().st_mtime_ns
    assert invoke(tmp_path, '--apply') == 0
    assert target.stat().st_mtime_ns == stamp


def test_registry_credentials_redacted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / 'package.json').write_text('{}')
    (tmp_path / 'package-lock.json').write_text('{}')
    (tmp_path / '.npmrc').write_text('//registry.example/:_authToken=secret123\n')
    assert invoke(tmp_path, '--apply') == 2
    out = capsys.readouterr()
    assert '.npmrc:1' in out.err
    assert 'secret123' not in out.err + out.out


@pytest.mark.parametrize('case', ['engine', 'outer', 'script'])
def test_ambiguous_integration_blocks_publication(tmp_path: Path, case: str, capsys: pytest.CaptureFixture[str]) -> None:
    child = tmp_path / 'frontend'
    child.mkdir()
    (child / 'package.json').write_text('{}')
    lock = child / 'package-lock.json'
    lock.write_text('{}')
    if case == 'engine':
        problem = tmp_path / 'engine.toml'
        problem.write_text('[[dependency_root]]\npath="frontend"\nmanager="npm"\n')
    elif case == 'outer':
        problem = tmp_path / '.github/workflows/build.yml'
        problem.parent.mkdir(parents=True)
        problem.write_text('steps:\n  - run: cd frontend && npm ci\n')
    else:
        problem = child / 'build.sh'
        problem.write_text('npm ci --legacy-peer-deps\n')
    assert invoke(child, '--apply') == 2
    assert problem.name in capsys.readouterr().err
    assert lock.read_text() == '{}'
    assert not (child / 'pnpm-lock.yaml').exists()
