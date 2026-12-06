from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from vibe_engine import migration_pip
from vibe_engine.cli import main
from vibe_engine.config import tomllib


def invoke(root: Path, *flags: str) -> int:
    return main(['deps', 'migrate', '--root', str(root), *flags])


def wheel(folder: Path, name: str, source: str = 'value = 42\n') -> None:
    archive = folder / f'{name}-1.0-py3-none-any.whl'
    info = f'{name}-1.0.dist-info'
    with zipfile.ZipFile(archive, 'w') as out:
        out.writestr(name + '.py', source)
        out.writestr(info + '/WHEEL', 'Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
        out.writestr(info + '/METADATA', f'Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n')
        out.writestr(info + '/RECORD', '\n'.join(f'{f},,' for f in [*out.namelist(), info + '/RECORD']))


def test_offline_uv_groups_constraints_and_consumer_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / 'backend'
    root.mkdir()
    wheelhouse = tmp_path / 'wheels'
    wheelhouse.mkdir()
    for name in ('corelib', 'devlib', 'testlib'):
        wheel(wheelhouse, name)
    monkeypatch.setenv('UV_FIND_LINKS', str(wheelhouse))
    monkeypatch.setenv('UV_NO_INDEX', '1')
    monkeypatch.setenv('UV_OFFLINE', '1')
    monkeypatch.setenv('UV_PROJECT', str(root))
    monkeypatch.setenv('UV_WORKING_DIR', str(root))
    monkeypatch.setenv('UV_PYTHON', sys.executable)
    (root / '.python-version').write_text('3.9\n')
    (root / 'requirements.in').write_text('corelib>=1\n-c constraints.txt\n')
    (root / 'requirements-dev.txt').write_text('devlib>=1\n')
    (root / 'requirements-test.txt').write_text('testlib>=1\n')
    consumer = root / 'requirements.txt'
    consumer.write_text('corelib==1.0\n')
    (root / 'constraints.txt').write_text('corelib<2\n')
    tests = root / 'tests'
    tests.mkdir()
    test = tests / 'test_original.py'
    test.write_text('import unittest,corelib,devlib,testlib\nclass TestOriginal(unittest.TestCase):\n def test_value(self):\n  self.assertEqual(corelib.value,devlib.value)\n  self.assertEqual(corelib.value,testlib.value+1)\n')
    assert invoke(root) == 0
    assert invoke(root, '--apply') == 2
    assert not (root / 'pyproject.toml').exists()
    assert not (root / 'uv.lock').exists()
    test.write_text(test.read_text().replace('value+1', 'value'))
    assert invoke(root, '--apply', '--verify', 'python -c "import corelib"') == 0
    data = tomllib.loads((root / 'pyproject.toml').read_text())
    assert data['project']['dependencies'] == ['corelib>=1']
    assert data['dependency-groups'] == {'dev': ['devlib>=1', {'include-group': 'test'}], 'test': ['testlib>=1']}
    assert data['tool']['uv']['constraint-dependencies'] == ['corelib<2']
    assert consumer.read_text() == 'corelib==1.0\n'
    assert (root / 'uv.lock').is_file()
    assert not (root / '.venv').exists()
    assert invoke(root, '--apply') == 0
    (root / 'engine.toml').write_text('[ruff]\nenabled = false\n')
    assert main(['deps', 'prepare', '--root', str(root)]) == 0
    subprocess.run([str(root / '.venv/bin/python'), '-m', 'unittest', 'discover', '-s', 'tests'], cwd=root, check=True)


@pytest.mark.parametrize('section', ['extra-dev', 'extra-test', 'group-test'])
def test_migration_installs_declared_test_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], section: str,
) -> None:
    root = tmp_path / 'app'
    root.mkdir()
    wheelhouse = tmp_path / 'wheels'
    wheelhouse.mkdir()
    wheel(wheelhouse, 'pytest', 'from runpy import run_path\nrun_path("test_original.py")["test_value"]()\n')
    wheel(wheelhouse, 'platformlib')
    monkeypatch.setenv('UV_FIND_LINKS', str(wheelhouse))
    monkeypatch.setenv('UV_NO_INDEX', '1')
    monkeypatch.setenv('UV_OFFLINE', '1')
    monkeypatch.setenv('UV_PYTHON', sys.executable)
    extras = '[project.optional-dependencies]\nplatform = ["platformlib"]\n'
    if section == 'group-test':
        extras += '[dependency-groups]\ntest = ["pytest"]\n'
    else:
        extras += f'{section.removeprefix("extra-")} = ["pytest"]\n'
    (root / 'pyproject.toml').write_text('[project]\nname = "sample"\nversion = "1.0"\nrequires-python = ">=3.9"\n' + extras)
    (root / 'test_original.py').write_text('from importlib.util import find_spec\n\ndef test_value():\n'
                                           '    assert find_spec("platformlib") is None\n')
    assert invoke(root, '--apply') == 0
    assert '验证阶段 python -m pytest' in capsys.readouterr().out
    assert (root / 'uv.lock').is_file()
    assert not (root / '.venv').exists()


def test_generated_python_floor_comes_from_project_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv('UV_NO_INDEX', '1')
    monkeypatch.setenv('UV_PYTHON', sys.executable)
    (tmp_path / 'requirements.in').write_text('')
    assert invoke(tmp_path) == 2
    assert '.python-version' in capsys.readouterr().err
    assert not (tmp_path / 'pyproject.toml').exists()
    (tmp_path / '.python-version').write_text('3.9\n')
    assert invoke(tmp_path, '--apply') == 0
    data = tomllib.loads((tmp_path / 'pyproject.toml').read_text())
    assert data['project']['requires-python'] == '>=3.9'


@pytest.mark.parametrize(('requirements', 'line'), [('lib==1\n', 1), ('lib>=1\n--extra-index-url https://user:secret@private.invalid/simple\n', 2), ('-r ../outside.txt\n', 1)])
def test_ambiguous_source_reports_location(tmp_path: Path, requirements: str, line: int, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / 'requirements.txt').write_text(requirements)
    assert invoke(tmp_path, '--apply') == 2
    err = capsys.readouterr().err
    assert f'requirements.txt:{line}' in err
    assert 'secret' not in err
    assert not (tmp_path / 'uv.lock').exists()


def test_packaged_entrypoint_and_mixed_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('UV_NO_INDEX', '1')
    manifest = tmp_path / 'pyproject.toml'
    manifest.write_text('[build-system]\nrequires = ["uv_build>=0.8,<1"]\nbuild-backend = "uv_build"\n'
                        '[project]\nname = "sample"\nversion = "1.0"\nrequires-python = ">=3.9"\n'
                        '[project.scripts]\noriginal-cli = "sample:main"\n')
    source = tmp_path / 'src/sample'
    source.mkdir(parents=True)
    entry = source / '__init__.py'
    entry.write_text('def main(): return 3\n')
    marker = tmp_path / 'package-lock.json'
    marker.write_text('{}')
    before = manifest.read_bytes()
    assert invoke(tmp_path, '--apply') == 2
    assert invoke(tmp_path, '--apply', '--to', 'uv') == 2
    assert not (tmp_path / 'uv.lock').exists()
    entry.write_text('def main(): return 0\n')
    assert invoke(tmp_path, '--apply', '--to', 'uv') == 0
    assert manifest.read_bytes() == before
    assert marker.read_text() == '{}'


def test_local_editable_and_changed_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('UV_NO_INDEX', '1')
    lib = tmp_path / 'local'
    package = lib / 'src/local_dep'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('value = 42\n')
    (lib / 'pyproject.toml').write_text('[build-system]\nrequires=["uv_build>=0.8,<1"]\nbuild-backend="uv_build"\n'
                                        '[project]\nname="local-dep"\nversion="1.0"\nrequires-python=">=3.9"\n')
    req = tmp_path / 'requirements.txt'
    monkeypatch.setenv('UV_PYTHON', sys.executable)
    (tmp_path / '.python-version').write_text('3.9\n')
    req.write_text('-e ./local\n')
    edit = f'python -c "from pathlib import Path; Path({str(req)!r}).write_text(\'new-value\')"'
    assert invoke(tmp_path, '--apply', '--verify', edit) == 2
    assert req.read_text() == 'new-value'
    assert not (tmp_path / 'uv.lock').exists()
    req.write_text('-e ./local\n')
    assert invoke(tmp_path, '--apply', '--verify', 'python -c "from local_dep import value; assert value == 42"') == 0
    assert tomllib.loads((tmp_path / 'pyproject.toml').read_text())['tool']['uv']['sources']['local-dep']['editable']


def test_requirements_distinguishes_index_names_from_local_paths(tmp_path: Path) -> None:
    root = tmp_path / 'project'
    (root / 'redis').mkdir(parents=True)
    (root / 'localpkg').mkdir()
    (root / 'localpkg/pyproject.toml').touch()
    (root / 'packages/other').mkdir(parents=True)
    (root / 'requirements.txt').write_text('redis\n./localpkg\n-e ./localpkg\npackages/other\n')
    alias = tmp_path / 'alias'
    alias.symlink_to(root, target_is_directory=True)

    found = migration_pip.requirements(alias)

    assert found.groups == {'project': ['redis']}
    assert found.paths == [('project', './localpkg', False), ('project', './localpkg', True), ('project', './packages/other', False)]
