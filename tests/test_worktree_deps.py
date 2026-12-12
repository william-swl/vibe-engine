from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from conftest import Repo

from vibe_engine import detect, loosening, onboarding, worktree_deps
from vibe_engine.config import ConfigError, DependencyRoot, load_config, parse_config
from vibe_engine.runner import _run_shell


def test_roots_preview_workspace_and_conflict(repo: Repo) -> None:
    repo.configure('[git_workflow]\nmode = "local"\n')
    for path in ("backend/uv.lock", "backend/packages/a/pyproject.toml", "frontend/pnpm-lock.yaml",
                 "frontend/packages/a/package.json", "examples/pkg/package-lock.json", "dist/package-lock.json",
                 "old/requirements.txt", "node_modules/pkg/requirements.txt"):
        repo.write(path, "")
    repo.write("backend/pyproject.toml", '[tool.uv.workspace]\nmembers = ["packages/*"]')
    config = load_config(repo.root)
    assert detect.dependency_roots(config) == (DependencyRoot("backend", "uv", ("--all-packages",)),
                                                DependencyRoot("frontend", "pnpm"), DependencyRoot("old", "pip", ("-r", "requirements.txt")))
    text = onboarding.register_dependency_roots('[git_workflow]\nmode = "local"\n', config)
    fixed = parse_config(text, repo.root)
    assert fixed.dependency_roots == detect.dependency_roots(config)
    assert "uv sync --locked" in "\n".join(onboarding.dependency_preview(config))
    assert loosening.diff(config, fixed) == ["dependency_root changed strategy"]
    assert loosening.diff(fixed, parse_config(text.replace('"pnpm"', '"npm"'), repo.root))
    repo.write("frontend/package-lock.json", "{}")
    assert "待确认" in onboarding.dependency_preview(config)[0]
    with pytest.raises(ConfigError, match="frontend.*npm.*pnpm"):
        worktree_deps.prepare(repo.root)
    assert detect.dependency_roots(fixed) == fixed.dependency_roots


def test_uv_workspace_patterns_respect_directory_boundaries(repo: Repo) -> None:
    repo.configure()
    repo.write('uv.lock', '')
    repo.write('pyproject.toml', '[tool.uv.workspace]\nmembers = ["packages/*", "plugins/**"]\nexclude = ["plugins/*"]\n')
    for path in ('packages/app', 'packages/app/standalone', 'plugins/base', 'plugins/base/deep'):
        repo.write(f'{path}/requirements.txt', 'sampledep>=1\n')
    roots = detect.dependency_roots(load_config(repo.root))
    assert [(item.path, item.manager) for item in roots] == [('.', 'uv'), ('packages/app/standalone', 'pip'), ('plugins/base', 'pip')]


def _wheel(base: Path, version: str) -> str:
    name = f"sampledep-{version}-py3-none-any.whl"
    info = f"sampledep-{version}.dist-info"
    with zipfile.ZipFile(base / name, "w") as archive:
        archive.writestr("sampledep.py", f"VERSION = {version!r}\n")
        archive.writestr(f"{info}/METADATA", f"Metadata-Version: 2.1\nName: sampledep\nVersion: {version}\n")
        archive.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(f"{info}/RECORD", "")
    return name


def test_two_branches_have_independent_installed_versions(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.configure()
    repo.write(".gitignore", ".venv/\n")
    repo.write("requirements.txt", _wheel(repo.root, "1.0"))
    repo.write("project_module.py", 'BRANCH = "main"\n')
    repo.commit_all()
    second = repo.root.parent / "second"
    repo.git("worktree", "add", "-b", "second", str(second))
    Repo(second).write("requirements.txt", _wheel(second, "2.0"))
    Repo(second).write("project_module.py", 'BRANCH = "second"\n')
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(repo.root.parent / "foreign"))
    monkeypatch.setenv("PYTHONPATH", str(repo.root))
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(worktree_deps.prepare, (repo.root, second)))
    probe = "import project_module as p, sampledep as d; print(p.BRANCH, p.__file__, d.VERSION, d.__file__)"
    for path, branch, version in [(repo.root, "main", "1.0"), (second, "second", "2.0")]:
        code, output, _ = _run_shell(shlex.join(["python", "-c", probe]), path, 10)
        assert code == 0
        assert f"{branch} {path}/project_module.py {version} {path}/.venv/" in output
        assert worktree_deps.regenerable_dirs(path) == (path / ".venv",)
    user_env = {key: value for key, value in os.environ.items() if key not in {"PYTHONDONTWRITEBYTECODE", "PYTHONPATH"}}
    subprocess.run([str(second / ".venv/bin/python"), "-O", "-c", "import sampledep"], env=user_env, cwd=second, check=True)
    user_cache, = (second / ".venv").rglob("sampledep.*.opt-1.pyc")
    cache_bytes = user_cache.read_bytes()
    worktree_deps.prepare(second)
    assert user_cache.read_bytes() == cache_bytes and not worktree_deps.regenerable_dirs(second)
    Repo(second).write("requirements.txt", "sampledep-1.0-py3-none-any.whl")
    with pytest.raises(ConfigError, match="需要更新依赖"):
        worktree_deps.prepare(second)
    assert user_cache.read_bytes() == cache_bytes
    Repo(second).write("requirements.txt", "sampledep-2.0-py3-none-any.whl")
    saved = second / ".venv/local-notes"
    saved.write_text("not regenerable")
    assert not worktree_deps.regenerable_dirs(second)
    with pytest.raises(ConfigError, match="无匹配快照"):
        worktree_deps.prepare(second)
    assert saved.exists() and not worktree_deps.regenerable_dirs(second)


_PIP_BUILD_BACKEND = '''\
import json
import zipfile
from pathlib import Path


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    project = dict(line.split(" = ", 1) for line in Path("pyproject.toml").read_text().splitlines() if " = " in line)
    version = json.loads(project["version"])
    dependencies = json.loads(project["dependencies"])
    wheel = f"demo-{version}-py3-none-any.whl"
    info = f"demo-{version}.dist-info"
    metadata = f"Metadata-Version: 2.1\\nName: demo\\nVersion: {version}\\n"
    metadata += "".join(f"Requires-Dist: {requirement}\\n" for requirement in dependencies)
    with zipfile.ZipFile(Path(wheel_directory) / wheel, "w") as archive:
        archive.writestr("demo.py", "VALUE = 1\\n")
        archive.writestr(f"{info}/METADATA", metadata)
        archive.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n")
        archive.writestr(f"{info}/RECORD", "")
    return wheel
'''


@pytest.mark.parametrize("version, dependencies", [("2.0", ["pip>=1"]), ("1.0", ["pip>=2"])])
def test_pip_reuses_local_project_with_bytecode_until_metadata_changes(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, version: str, dependencies: list[str],
) -> None:
    def project(project_version: str, requirements: list[str]) -> None:
        repo.write("pyproject.toml", '[build-system]\nrequires = []\nbuild-backend = "backend"\nbackend-path = ["."]\n'
                   f'[project]\nname = "demo"\nversion = "{project_version}"\ndependencies = {json.dumps(requirements)}\n')

    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    repo.configure()
    repo.write(".gitignore", ".venv/\n")
    repo.write("backend.py", _PIP_BUILD_BACKEND)
    project("1.0", ["pip>=1"])
    repo.commit_all()
    worktree_deps.prepare(repo.root)
    assert worktree_deps.regenerable_dirs(repo.root) == (repo.root / ".venv",)

    subprocess.run([str(repo.root / ".venv/bin/python"), "-I", "-O", "-c", "import demo"], cwd=repo.root, check=True)
    cache, = (repo.root / ".venv").rglob("demo.*.opt-1.pyc")
    content = cache.read_bytes()
    worktree_deps.prepare(repo.root)
    project("1.0", ["Pip >= 1"])
    worktree_deps.prepare(repo.root)
    assert cache.read_bytes() == content and not worktree_deps.regenerable_dirs(repo.root)

    project(version, dependencies)
    with pytest.raises(ConfigError, match="需要更新依赖"):
        worktree_deps.prepare(repo.root)
    assert cache.read_bytes() == content


@pytest.mark.parametrize("manager", ["npm", "pnpm", "uv"])
def test_frozen_installs_offline_and_retry(repo: Repo, manager: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert shutil.which(manager), f"install {manager} to run the offline install checks"
    repo.configure()
    repo.git("init", "-q")
    if manager == "uv":
        repo.write("pyproject.toml", '[project]\nname = "demo"\nversion = "0.1"\nrequires-python = ">=3.9"\n')
        repo.write("uv.lock", "broken")
        monkeypatch.setenv("UV_OFFLINE", "true")
        monkeypatch.setenv("UV_PYTHON", sys.executable)
        monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(repo.root.parent / "external"))
        fix = ["uv", "lock", "--offline"]
        lock = "uv.lock"
    else:
        repo.write("package.json", '{"name":"demo","version":"1.0.0","dependencies":{"local":"file:./pkg"}}')
        repo.write("pkg/package.json", '{"name":"local","version":"1.0.0"}')
        if manager == "pnpm":
            repo.write("pnpm-workspace.yaml", "packages:\n  - 'packages/*'\n")
            repo.write("packages/web/package.json", '{"name":"web","dependencies":{"local":"file:../../pkg"}}')
        lock = "package-lock.json" if manager == "npm" else "pnpm-lock.yaml"
        repo.write(lock, "broken")
        fix = [manager, "install", "--offline", "--package-lock-only" if manager == "npm" else "--lockfile-only"]
    with pytest.raises(ConfigError, match="退出码"):
        worktree_deps.prepare(repo.root)
    (repo.root / lock).unlink()
    subprocess.run(fix, cwd=repo.root, env={**os.environ, "CI": "true"}, check=True)
    original = (repo.root / lock).read_bytes()
    worktree_deps.prepare(repo.root)
    worktree_deps.prepare(repo.root)
    assert (repo.root / lock).read_bytes() == original
    if manager == "uv":
        assert (repo.root / ".venv/bin/python").is_file()
        assert not (repo.root.parent / "external").exists()
    else:
        assert (repo.root / "node_modules/local/package.json").is_file()
        if manager == "pnpm":
            assert (repo.root / "packages/web/node_modules/local/package.json").is_file()
            assert set(worktree_deps.regenerable_dirs(repo.root)) == {repo.root / "node_modules", repo.root / "packages/web/node_modules"}


def test_pnpm_checks_only_actual_workspace_members(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    repo.configure()
    repo.write(".gitignore", "node_modules/\n")
    repo.write("pnpm-workspace.yaml", "packages: ['examples/*']\n")
    repo.write("package.json", '{"name":"demo","dependencies":{"local":"file:./pkg"}}')
    repo.write("pkg/package.json", '{"name":"local","version":"1.0.0"}')
    repo.write("examples/app/package.json", '{"name":"app","dependencies":{"local":"file:../../pkg"}}')
    repo.write("tools/other/package.json", '{"name":"other"}')
    subprocess.run(["pnpm", "install", "--offline", "--lockfile-only"], cwd=repo.root, check=True)
    repo.commit_all()

    other = repo.write("tools/other/node_modules/notes", "unrelated data")
    notes = repo.write("examples/app/node_modules/notes", "user data")
    with pytest.raises(ConfigError, match=r"无匹配快照.*examples/app/node_modules"):
        worktree_deps.prepare(repo.root)
    assert notes.read_text() == "user data"
    assert not (repo.root / "node_modules").exists()

    repo.git("add", "-f", "examples/app/node_modules/notes")
    with pytest.raises(ConfigError, match=r"Git 已跟踪.*examples/app/node_modules/notes"):
        worktree_deps.prepare(repo.root)
    assert notes.read_text() == "user data"
    assert not (repo.root / "node_modules").exists()
    repo.git("rm", "-f", "examples/app/node_modules/notes")

    worktree_deps.prepare(repo.root)
    assert (notes.parent / "local/package.json").is_file()
    assert other.read_text() == "unrelated data"
    assert set(worktree_deps.regenerable_dirs(repo.root)) == {repo.root / "node_modules", notes.parent}


@pytest.mark.parametrize("listing", ["raise SystemExit(1)", "print('{}')", "print('[{}]')"])
def test_pnpm_stops_if_workspace_members_cannot_be_confirmed(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, listing: str,
) -> None:
    repo.configure()
    repo.write("pnpm-workspace.yaml", "packages: ['examples/*']\n")
    repo.write("pnpm-lock.yaml", "")
    mock_pnpm = f"import sys\nfrom pathlib import Path\nif sys.argv[1] == 'list':\n    {listing}\nelse:\n    Path('installed').touch()"
    monkeypatch.setattr(worktree_deps, "_pnpm", lambda _: [sys.executable, "-c", mock_pnpm])
    with pytest.raises(ConfigError, match="无法安全确认.*pnpm workspace 成员"):
        worktree_deps.prepare(repo.root)
    assert not (repo.root / "installed").exists()


def _npm_workspace(repo: Repo, monkeypatch: pytest.MonkeyPatch, *, nested_install: bool = True) -> None:
    monkeypatch.setenv("npm_config_offline", "true")
    monkeypatch.setenv("npm_config_audit", "false")
    repo.configure()
    repo.write("package.json", json.dumps({
        "name": "demo", "version": "1.0.0", "workspaces": ["examples/{app,other}", "!examples/other"],
        "dependencies": {"local": "file:./v1"},
    }))
    repo.write("v1/package.json", '{"name":"local","version":"1.0.0"}')
    repo.write("v2/package.json", '{"name":"local","version":"2.0.0"}')
    member_version = "v2" if nested_install else "v1"
    repo.write("examples/app/package.json", json.dumps({"name": "app", "dependencies": {"local": f"file:../../{member_version}"}}))
    repo.write("examples/other/package.json", '{"name":"other","version":"1.0.0"}')
    subprocess.run(["npm", "install", "--package-lock-only"], cwd=repo.root, check=True)


def test_npm_checks_actual_workspace_members_before_clean_install(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_git_workflow import engine

    _npm_workspace(repo, monkeypatch)
    repo.write(".gitignore", "node_modules/\n")
    repo.commit_all()
    notes = repo.write("examples/app/node_modules/notes", "user data")
    other = repo.write("examples/other/node_modules/notes", "unrelated data")
    monkeypatch.setenv("npm_config_workspaces", "false")
    message = engine(repo, "deps", "prepare", code=2)
    assert "examples/app/node_modules" in message and "无匹配快照" in message
    assert notes.read_text() == "user data" and not (repo.root / "node_modules").exists()
    monkeypatch.delenv("npm_config_workspaces")

    notes.unlink()
    notes.parent.rmdir()
    engine(repo, "deps", "prepare")
    assert json.loads((notes.parent / "local/package.json").read_bytes())["version"] == "2.0.0"
    assert set(worktree_deps.regenerable_dirs(repo.root)) == {repo.root / "node_modules", notes.parent}
    engine(repo, "deps", "prepare")
    notes.write_text("new user data")
    engine(repo, "deps", "prepare", code=2)
    assert notes.read_text() == "new user data" and other.read_text() == "unrelated data"
    assert worktree_deps.regenerable_dirs(repo.root) == (repo.root / "node_modules",)


def test_npm_without_git_reuses_installation_and_preserves_user_files(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_git_workflow import engine

    _npm_workspace(repo, monkeypatch)
    notes = repo.write("examples/app/node_modules/notes", "user data")
    assert "无匹配快照" in engine(repo, "deps", "prepare", code=2)
    assert notes.read_text() == "user data"
    assert not (repo.root / "node_modules").exists()
    notes.unlink()
    notes.parent.rmdir()

    for _ in range(2):
        engine(repo, "deps", "prepare")
        assert json.loads((notes.parent / "local/package.json").read_bytes())["version"] == "2.0.0"
    assert (repo.root / ".engine/vibe-engine-deps.json").is_file()
    assert not (repo.root / ".git").exists()
    notes.write_text("local changes")
    assert "无匹配快照" in engine(repo, "deps", "prepare", code=2)
    assert notes.read_text() == "local changes"


def test_managed_npm_requires_ignore_rules_before_install(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _npm_workspace(repo, monkeypatch)
    repo.write(".gitignore", "/node_modules/\n")
    repo.commit_all()
    with pytest.raises(ConfigError, match=r"examples/app/node_modules/.*\.gitignore"):
        worktree_deps.prepare(repo.root, require_ignored=True)
    assert not (repo.root / "node_modules").exists()
    assert not (repo.root / "examples/app/node_modules").exists()
    repo.write(".gitignore", "node_modules/\n")
    worktree_deps.prepare(repo.root, require_ignored=True)
    assert (repo.root / "examples/app/node_modules/local/package.json").is_file()


def test_managed_npm_does_not_require_ignore_for_hoisted_member(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _npm_workspace(repo, monkeypatch, nested_install=False)
    repo.write(".gitignore", "/node_modules/\n")
    repo.commit_all()
    worktree_deps.prepare(repo.root, require_ignored=True)
    assert (repo.root / "node_modules/local/package.json").is_file()
    assert not (repo.root / "examples/app/node_modules").exists()


def test_npm_install_stays_in_the_explicit_dependency_root(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _npm_workspace(repo, monkeypatch)
    member = repo.root / "examples/app"
    subprocess.run(["npm", "install", "--package-lock-only", f"--prefix={member}"], cwd=member, check=True)
    repo.configure('[[dependency_root]]\npath = "examples/app"\nmanager = "npm"\n')
    repo.commit_all()
    notes = repo.write("node_modules/notes", "parent workspace data")
    worktree_deps.prepare(repo.root)
    assert notes.read_text() == "parent workspace data"
    assert worktree_deps.regenerable_dirs(repo.root) == (member / "node_modules",)


def test_npm_preserves_git_tracked_workspace_files_even_if_missing(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _npm_workspace(repo, monkeypatch)
    tracked = repo.write("examples/app/node_modules/notes", "tracked user data")
    repo.commit_all()
    tracked.unlink()
    tracked.parent.rmdir()
    with pytest.raises(ConfigError, match=r"Git 已跟踪.*examples/app/node_modules/notes"):
        worktree_deps.prepare(repo.root)
    assert not (repo.root / "node_modules").exists()
    assert repo.git("show", "HEAD:examples/app/node_modules/notes") == "tracked user data"


@pytest.mark.parametrize(("exit_code", "verbose"), [(0, False), (0, True), (8, False)])
def test_deps_prepare_agent_output_keeps_errors_and_respects_verbose(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, exit_code: int, verbose: bool,
) -> None:
    from test_git_workflow import run

    script = (
        "import os\n"
        "os.write(1, b''.join(f'install-{i}\\n'.encode() for i in range(1, 31)))\n"
        f"if {exit_code}:\n    os.write(2, b'last-error \\xff\\n')\n    raise SystemExit({exit_code})\n"
    )
    installer = [sys.executable, "-c", script]
    repo.configure(f'[[dependency_root]]\npath = "."\nmanager = "script"\nargs = {json.dumps(installer)}\n')
    monkeypatch.setenv("CODEX_THREAD_ID", "test-codex")
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_CHILD_SESSION", raising=False)
    flags = ["--verbose"] if verbose else []
    result = run(repo, sys.executable, "-m", "vibe_engine.cli", "deps", "prepare", *flags)
    if exit_code:
        assert result.returncode == 2 and not result.stdout
        lines = result.stderr.splitlines()
        assert "退出码 8" in "\n".join(lines[:-25])
        assert lines[-25:] == [*(f"install-{i}" for i in range(7, 31)), "last-error �"]
        assert "\ninstall-6\n" not in result.stderr
    elif verbose:
        assert result.returncode == 0 and result.stdout.splitlines() == [f"install-{i}" for i in range(1, 31)]
    else:
        assert result.returncode == 0 and not result.stderr
        assert result.stdout.strip().startswith("依赖已就绪（") and len(result.stdout.splitlines()) == 1


def test_managed_dependency_script_reports_new_unignored_output(repo: Repo) -> None:
    script = [sys.executable, "-c", "from pathlib import Path; Path('generated.txt').touch()"]
    repo.configure(f'[[dependency_root]]\npath = "."\nmanager = "script"\nargs = {json.dumps(script)}\n')
    repo.commit_all()
    with pytest.raises(ConfigError, match=r"未忽略的依赖安装产物：generated.txt.*\.gitignore"):
        worktree_deps.prepare(repo.root, require_ignored=True)
    assert (repo.root / "generated.txt").is_file()


def test_explicit_script_order_and_no_directory_name_authority(repo: Repo) -> None:
    repo.git("init", "-q")
    repo.write("requirements.txt", "must-not-install-automatically")
    repo.write("node_modules/notes", "private")
    repo.write("next/node_modules/notes", "private")
    script = [sys.executable, "-c", "from pathlib import Path; Path('step').write_text(str(Path.cwd()))"]
    repo.configure(f'[[dependency_root]]\npath = "."\nmanager = "script"\nargs = {json.dumps(script)}\n'
                   '[[dependency_root]]\npath = "next"\nmanager = "npm"\n')
    with pytest.raises(ConfigError, match="无匹配快照"):
        worktree_deps.prepare(repo.root)
    assert (repo.root / "step").read_text() == str(repo.root)
    assert not worktree_deps.regenerable_dirs(repo.root)
    with pytest.raises(ConfigError, match="仓内"):
        parse_config('[[dependency_root]]\npath="../elsewhere"\nmanager="pip"', repo.root)
    repo.configure('[[dependency_root]]\npath="alias"\nmanager="uv"')
    (repo.root / "alias").symlink_to(repo.root.parent)
    with pytest.raises(ConfigError, match="符号链接"):
        worktree_deps.prepare(repo.root)


def test_cli_finish_after_normal_uv_import_keeps_cache(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_git_workflow import engine, start_feature

    wheel = _wheel(repo.root, "1.0")
    repo.configure('[ruff]\nenabled=false\n[git_workflow]\nmode="local"\n'
                   '[[command]]\nname="probe"\nrun="python -c \\"import sampledep; print(sampledep.VERSION)\\""\n')
    repo.write(".gitignore", ".venv/\n__pycache__/\n")
    repo.write("pyproject.toml", '[project]\nname="demo"\nversion="1.0"\nrequires-python=">=3.9"\n'
               f'dependencies=["sampledep"]\n[tool.uv.sources]\nsampledep={{ path="{wheel}" }}\n')
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    monkeypatch.setenv("UV_OFFLINE", "true")
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    subprocess.run(["uv", "lock", "--offline"], cwd=repo.root, check=True)
    repo.commit_all()
    remote = repo.root.parent / "remote.git"
    repo.git("init", "--bare", "-b", "main", str(remote))
    repo.git("remote", "add", "origin", str(remote))
    repo.git("push", "origin", "main")
    feature = start_feature(repo, "feat/cache")
    subprocess.run([str(feature.root / ".venv/bin/python"), "-c", "import sampledep"], cwd=feature.root, check=True)
    cache, = (feature.root / ".venv").rglob("sampledep.*.pyc")
    content = cache.read_bytes()
    private = feature.write(".venv/local-notes", "private environment data")
    feature.write("feature.txt", "delivered\n")
    feature.commit_all("implement feature")
    engine(feature, "git", "finish")
    assert feature.git("rev-parse", "HEAD") == repo.git("rev-parse", "main")
    assert "暂缓回收" in engine(repo, "git", "cleanup", "feat/cache", code=1)
    assert cache.read_bytes() == content and not worktree_deps.regenerable_dirs(feature.root)
    assert private.read_text() == "private environment data"



def test_deps_prepare_uses_standalone_receipt_when_git_cannot_start(
    repo: Repo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe_engine.cli import main

    installer = [sys.executable, "-c", "from pathlib import Path; Path('installed.txt').touch()"]
    repo.configure(f'[[dependency_root]]\npath = "."\nmanager = "script"\nargs = {json.dumps(installer)}\n')
    original_run = subprocess.run

    def run(command: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[0] == "git":
            raise FileNotFoundError("git")
        return original_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    assert main(["deps", "prepare", "--root", str(repo.root)]) == 0
    assert (repo.root / "installed.txt").is_file()
    assert (repo.root / ".engine/vibe-engine-deps.json").is_file()
