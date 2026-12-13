from __future__ import annotations

import json
from pathlib import Path

import pytest

from vibe_engine import migration_ci
from vibe_engine.cli import main


def write_lock(root: Path) -> None:
    manifest = json.loads((root / 'package.json').read_text())
    packages: dict[str, dict[str, object]] = {
        '': {key: manifest[key] for key in ('name', 'version', 'workspaces', 'dependencies') if key in manifest}}
    for pattern in manifest.get('workspaces', []):
        for member in sorted(root.glob(pattern)):
            data = json.loads((member / 'package.json').read_text())
            relative = member.relative_to(root).as_posix()
            packages[f'node_modules/{data["name"]}'] = {'resolved': relative, 'link': True}
            packages[relative] = {'name': data['name'], 'version': data['version']}
    lock = {'name': manifest['name'], 'version': manifest['version'], 'lockfileVersion': 3, 'requires': True,
            'packages': packages}
    (root / 'package-lock.json').write_text(json.dumps(lock, indent=2))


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
    write_lock(tmp_path)
    ci = tmp_path / '.github/workflows/ci.yml'
    ci.parent.mkdir(parents=True)
    ci.write_text('name: >-\n  npm checks\njobs:\n  test:\n    name: npm tests\n    steps:\n'
                  '      - uses: actions/setup-node@v4\n        with:\n          cache: npm\n'
                  '          cache-dependency-path: package-lock.json\n      - name: Install npm dependencies\n'
                  '        run: npm ci\n      - run: npm test\n      - run: npm run integration\n')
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
    labels = ('name: >-\n  npm checks', 'name: npm tests', 'name: Install npm dependencies')
    assert all(label in ci.read_text() for label in labels)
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


def test_migration_accepts_null_scripts(tmp_path: Path) -> None:
    manifest = tmp_path / 'package.json'
    manifest.write_text('{"name":"root","version":"1.0.0","scripts":null}')
    write_lock(tmp_path)
    assert invoke(tmp_path, '--apply') == 0
    assert json.loads(manifest.read_text())['scripts'] is None
    assert (tmp_path / 'pnpm-lock.yaml').is_file()


@pytest.mark.parametrize('scripts', [[], {'test': None}])
def test_migration_rejects_invalid_scripts(tmp_path: Path, scripts: object, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / 'package.json').write_text(json.dumps({'scripts': scripts}))
    (tmp_path / 'package-lock.json').write_text('{}')
    assert invoke(tmp_path, '--apply') == 2
    assert 'package.json scripts 必须是命令字符串的映射' in capsys.readouterr().err


@pytest.mark.parametrize('workflow', [
    'jobs:\n  test:\n    steps:\n      - {name: npm tests, run: npm ci --ignore-scripts}\n',
    'name: &cmd npm ci --ignore-scripts\njobs:\n  test:\n    steps:\n      - run: *cmd\n',
])
def test_workflow_names_do_not_exempt_executable_content(
    tmp_path: Path, workflow: str, capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / 'package.json').write_text('{}')
    lock = tmp_path / 'package-lock.json'
    lock.write_text('{}')
    ci = tmp_path / '.github/workflows/ci.yml'
    ci.parent.mkdir(parents=True)
    ci.write_text(workflow)
    assert invoke(tmp_path, '--apply') == 2
    assert '.github/workflows/ci.yml:' in capsys.readouterr().err
    assert lock.is_file() and ci.read_text() == workflow


@pytest.mark.parametrize('directory_scope', ['workflow', 'job', 'step'])
def test_ci_jobs_install_pnpm_and_verify_scripts_in_their_own_directory(
    tmp_path: Path, directory_scope: str, capsys: pytest.CaptureFixture[str],
) -> None:
    pkg = tmp_path / 'packages/web'
    pkg.mkdir(parents=True)
    package = pkg / 'package.json'
    package.write_text(json.dumps({'name': 'web', 'version': '1.0.0', 'scripts': {'integration': 'node -e "process.exit(17)"'}}))
    manifest = tmp_path / 'package.json'
    manifest.write_text(json.dumps({'name': 'root', 'version': '1.0.0', 'private': True, 'workspaces': ['packages/*'],
                                    'scripts': {'integration': 'node --version'}}))
    write_lock(tmp_path)
    ci = tmp_path / '.github/workflows/ci.yml'
    ci.parent.mkdir(parents=True)
    top = 'defaults:\n  run:\n    working-directory: packages/web\n' if directory_scope == 'workflow' else ''
    job = '    defaults:\n      run:\n        working-directory: packages/web\n' if directory_scope == 'job' else ''
    step = '        working-directory: "./packages/web"\n' if directory_scope == 'step' else ''
    source = (top + 'jobs:\n  lint:\n    steps:\n      - uses: pnpm/action-setup@v4\n      - run: pnpm --version\n'
              '  test:\n' + job + '    steps:\n      - uses: actions/setup-node@v4\n      - run: npm ci\n'
              '      - run: npm run integration\n' + step)
    ci.write_text(source)
    assert invoke(tmp_path, '--apply') == 2
    assert 'packages/web: pnpm run integration' in capsys.readouterr().err
    assert (tmp_path / 'package-lock.json').is_file()
    assert ci.read_text() == source
    package.write_text(package.read_text().replace('exit(17)', 'exit(0)'))
    assert invoke(tmp_path, '--apply') == 0
    lint, test = ci.read_text().split('  test:\n')
    assert lint.count('pnpm/action-setup@') == test.count('pnpm/action-setup@') == 1
    assert test.index('pnpm/action-setup@') < test.index('pnpm install --frozen-lockfile')


def test_verification_cannot_recreate_the_npm_lock(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    manifest = tmp_path / 'package.json'
    manifest.write_text('{"name":"root","version":"1.0.0"}')
    write_lock(tmp_path)
    lock = tmp_path / 'package-lock.json'
    before = (manifest.read_bytes(), lock.read_bytes())
    assert invoke(tmp_path, '--apply', '--verify', 'node -e "require(\'fs\').writeFileSync(\'package-lock.json\',\'{}\')"') == 2
    assert '验证重新生成了待删除的 package-lock.json' in capsys.readouterr().err
    assert (manifest.read_bytes(), lock.read_bytes()) == before
    assert not (tmp_path / 'pnpm-lock.yaml').exists()


@pytest.mark.parametrize(('copy', 'expected'), [
    ('COPY package*.json ./', 'COPY package*.json pnpm-lock.yaml ./'),
    ('COPY ["package.json", "package-lock.json", "./"]', 'COPY ["package.json", "pnpm-lock.yaml", "./"]'),
    ('COPY . .', 'COPY . .'),
])
def test_docker_migration_installs_the_declared_pnpm(
    tmp_path: Path, copy: str, expected: str, capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = tmp_path / 'package.json'
    manifest.write_text('{"name":"docker-app","version":"1.0.0","scripts":{"test":"node --version"}}')
    write_lock(tmp_path)
    (tmp_path / '.dockerignore').write_text('node_modules\n.git\n*lock*\n!pnpm-lock.yaml\n')
    dockerfile = tmp_path / 'Dockerfile'
    source = f'FROM node:24-bookworm-slim\nWORKDIR /app\n{copy}\nRUN npm ci\nRUN npm test\n'
    dockerfile.write_text(source)
    assert invoke(tmp_path) == 0
    token = capsys.readouterr().out.split('--expect ')[1].split()[0]
    assert dockerfile.read_text() == source
    assert invoke(tmp_path, '--apply', '--expect', token) == 0
    manager = json.loads(manifest.read_text())['packageManager']
    assert dockerfile.read_text().splitlines() == [
        'FROM node:24-bookworm-slim', f'RUN npm install --global --engine-strict {manager}', 'WORKDIR /app',
        expected, 'RUN pnpm install --frozen-lockfile', 'RUN pnpm test',
    ]
    assert (tmp_path / 'pnpm-lock.yaml').is_file()
    assert not (tmp_path / 'package-lock.json').exists()


@pytest.mark.parametrize(('source', 'ignore', 'location'), [
    ('FROM company/base\nCOPY . .\nRUN npm ci\n', '', 'Dockerfile:1'),
    ('FROM node:14\nCOPY . .\nRUN npm ci\n', '', 'Dockerfile:1'),
    ('FROM node:24 AS build\nCOPY . .\nRUN npm ci\nFROM nginx\n', '', 'Dockerfile:4'),
    ('FROM node:24\nCOPY package.json ./\nRUN npm ci\n', '', 'Dockerfile:3'),
    ('FROM node:24\nCOPY . .\nRUN npm ci\n', '/pnpm-lock.yaml', '.dockerignore:1'),
])
def test_unsupported_docker_migration_leaves_source_intact(
    tmp_path: Path, source: str, ignore: str, location: str, capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, lock, dockerfile = (tmp_path / name for name in ('package.json', 'package-lock.json', 'Dockerfile'))
    manifest.write_text('{}')
    lock.write_text('{}')
    dockerfile.write_text(source)
    (tmp_path / '.dockerignore').write_text(ignore)
    assert invoke(tmp_path, '--apply') == 2
    assert location in capsys.readouterr().err
    assert (manifest.read_text(), lock.read_text(), dockerfile.read_text()) == ('{}', '{}', source)
    assert not (tmp_path / 'pnpm-lock.yaml').exists()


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


def test_ci_cache_migration_preserves_npm_prefixed_paths(tmp_path: Path) -> None:
    path = tmp_path / '.github/workflows/ci.yml'
    path.parent.mkdir(parents=True)
    path.write_text('''jobs:
  test:
    steps:
      - uses: actions/setup-node@v4
        with:
          cache-dependency-path: apps/npm-web/package-lock.json
      - uses: actions/cache@v4
        with:
          key: ${{ runner.os }}-npm-${{ hashFiles('apps/npm-web/package-lock.json', 'apps/npm-tools/package-lock.json') }}
          restore-keys: |
            ${{ runner.os }}-npm-
      - uses: actions/cache/restore@v4
        with:
          key: >-
            ${{ runner.os }}-npm-${{ hashFiles(
            'apps/npm-web/package-lock.json') }}
      - uses: actions/setup-node@v4
        with:
          cache-dependency-path: |
            apps/npm-tools/package-lock.json
''')

    converted = migration_ci.edits(tmp_path, '10.0.0', workspace=True)['.github/workflows/ci.yml']

    assert 'cache-dependency-path: apps/npm-web/pnpm-lock.yaml' in converted
    assert "key: ${{ runner.os }}-pnpm-${{ hashFiles('apps/npm-web/pnpm-lock.yaml', 'apps/npm-tools/pnpm-lock.yaml') }}" in converted
    assert 'restore-keys: |\n            ${{ runner.os }}-pnpm-\n' in converted
    assert "key: >-\n            ${{ runner.os }}-pnpm-${{ hashFiles(\n            'apps/npm-web/pnpm-lock.yaml') }}" in converted
    assert 'cache-dependency-path: |\n            apps/npm-tools/pnpm-lock.yaml\n' in converted
