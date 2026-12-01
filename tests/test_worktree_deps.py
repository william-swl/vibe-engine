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
    assert loosening.diff(config, fixed) == ["dependency_root 更换依赖准备策略"]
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
    saved = second / ".venv/local-notes"
    saved.write_text("not regenerable")
    assert not worktree_deps.regenerable_dirs(second)
    with pytest.raises(ConfigError, match="无匹配快照"):
        worktree_deps.prepare(second)
    assert saved.exists() and not worktree_deps.regenerable_dirs(second)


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
