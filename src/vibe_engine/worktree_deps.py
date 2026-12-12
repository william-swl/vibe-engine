from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from .messages import tr
from . import detect
from .config import BASELINE_NAME, ConfigError, DependencyRoot, load_config
from .files import git, write_atomic
from .git_workflow_git import worktree_lock
from .install_state import locked
from .runner import command_env, project_env

COMPACT_INSTALL_TAIL = 25


def _pnpm(base: Path) -> list[str]:
    manifest = base / "package.json"
    if manifest.is_file():
        try:
            pinned = json.loads(manifest.read_text(encoding="utf-8")).get("packageManager", "")
        except (ValueError, AttributeError) as error:
            raise ConfigError(tr("Cannot read {0}: {1}").format(manifest, error)) from error
        if isinstance(pinned, str) and pinned.startswith("pnpm@") and shutil.which("corepack"):
            return ["corepack", "pnpm"]
    return ["pnpm"]


def commands(item: DependencyRoot, base: Path) -> list[list[str]]:
    args = list(item.args)
    if item.manager == "pip":
        python = ".venv/bin/python"
        create = [] if (base / python).is_file() else [[sys.executable, "-I", "-m", "venv", ".venv"]]
        return create + [[python, "-m", "pip", "install", *(args or ["-r", "requirements.txt"])]]
    if item.manager == "script":
        return [args]
    if item.manager == "pnpm":
        return [[*_pnpm(base), "install", "--frozen-lockfile", *args]]
    if item.manager == "npm":
        end_of_options = args.index("--") if "--" in args else len(args)
        args.insert(end_of_options, f"--prefix={base}")
        return [["npm", "ci", *args]]
    return [["uv", "sync", "--locked", *args]]


def _state_path(root: Path) -> Path | None:
    result = git(root, "rev-parse", "--show-toplevel", "--absolute-git-dir", env=command_env())
    lines = result.stdout.splitlines()
    if result.returncode or len(lines) != 2 or Path(lines[0]).resolve() != root:
        return None
    return Path(lines[1]) / "vibe-engine-deps.json"


def _file_digest(path: Path) -> bytes:
    content = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            content.update(chunk)
    return content.digest()


def _entry(folder: Path, path: Path) -> tuple[bytes, bool, bool]:
    info = path.lstat()
    record = os.fsencode(path.relative_to(folder)) + b"\0" + str(info.st_mode).encode() + b"\0"
    cache = stat.S_ISDIR(info.st_mode) and path.name == "__pycache__"
    if stat.S_ISLNK(info.st_mode):
        record += os.fsencode(os.readlink(path)) + b"\0"
    elif stat.S_ISREG(info.st_mode):
        cache = path.parent.name == "__pycache__" and path.suffix == ".pyc"
        record += _file_digest(path)
    elif not stat.S_ISDIR(info.st_mode):
        raise OSError(tr("Not a regular file: {0}").format(path))
    return record, cache, stat.S_ISDIR(info.st_mode)


def _snapshot(folder: Path) -> str | None:
    if folder.is_symlink() or not folder.is_dir():
        return None
    exact, stable = hashlib.sha256(), hashlib.sha256()

    def visit(path: Path) -> None:
        record, cache, directory = _entry(folder, path)
        exact.update(record)
        if not cache:
            stable.update(record)
        if directory:
            for child in sorted(path.iterdir()):
                visit(child)
    try:
        identity = folder.lstat()
        for digest in (exact, stable):
            digest.update(f"{identity.st_dev}:{identity.st_ino}\0".encode())
        visit(folder)
    except OSError:
        return None
    return f"{exact.hexdigest()}:{stable.hexdigest()}"


def _owned(root: Path, receipt: Path | None) -> dict[str, str]:
    if receipt is None or not receipt.is_file():
        return {}
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
        if data["root"] != str(root) or data["inode"] != root.stat().st_ino:
            return {}
        return {key: value for key, value in data["dirs"].items() if isinstance(value, str)
                and Path(key).name in {".venv", "node_modules"} and not Path(key).is_absolute()
                and ".." not in Path(key).parts and (root / key).resolve() == root / key}
    except (ValueError, TypeError, AttributeError, KeyError, OSError):
        return {}


def regenerable_dirs(root: Path) -> tuple[Path, ...]:
    root = root.resolve()
    known = _owned(root, _state_path(root))
    return tuple(root / key for key, value in known.items() if _snapshot(root / key) == value)


_NPM_WORKSPACES = """
const [npm, cwd] = process.argv.slice(1)
const requireNpm = require('node:module').createRequire(npm)
const pkg = JSON.parse(require('node:fs').readFileSync(`${cwd}/package.json`, 'utf8').replace(/^\\uFEFF/, ''))
requireNpm('@npmcli/map-workspaces')({ cwd, pkg }).then(
  members => process.stdout.write(JSON.stringify([...members.values()])),
  error => { console.error(error.message); process.exitCode = 1 },
)
"""


def _npm_members(base: Path, env: dict[str, str]) -> list[Path]:
    manifest = base / "package.json"
    if not manifest.exists():
        return []
    try:
        pkg = json.loads(manifest.read_text(encoding="utf-8-sig"))
        if "workspaces" not in pkg:
            return []
        npm = shutil.which("npm", path=env.get("PATH", os.defpath))
        if npm is None:
            raise ValueError(tr("npm not found"))
        npm_cli = Path(npm).resolve()
        if npm_cli.name != "npm-cli.js":
            raise ValueError(tr("{0} is not npm-cli.js. Use npm bundled with Node.js.").format(npm_cli))
        result = subprocess.run(["node", "-e", _NPM_WORKSPACES, str(npm_cli), str(base)], cwd=base,
                                env=env, capture_output=True, text=True, check=False)
        if result.returncode:
            raise ValueError(result.stderr.strip() or tr("Exit {0}").format(result.returncode))
        return [Path(path) for path in json.loads(result.stdout)]
    except (OSError, TypeError, ValueError) as error:
        raise ConfigError(tr("Cannot determine npm workspace members for {0}: {1}").format(base, error)) from error


def _pnpm_members(base: Path, env: dict[str, str]) -> list[Path]:
    if not (base / "pnpm-workspace.yaml").is_file():
        return []
    try:
        cmd = [*_pnpm(base), "list", "-r", "--depth", "-1", "--json"]
        result = subprocess.run(cmd, cwd=base, env=env, capture_output=True, text=True, check=False)
        if result.returncode:
            detail = result.stderr.strip() or result.stdout.strip()
            raise ValueError(tr("Exit {0}: {1}").format(result.returncode, detail))
        projects = json.loads(result.stdout)
        if not isinstance(projects, list):
            raise TypeError(tr("pnpm list returned no members"))
        members = []
        for project in projects:
            path = project["path"]
            if not isinstance(path, str) or "\0" in path or not Path(path).is_absolute():
                raise ValueError(tr("Invalid member path in pnpm list"))
            members.append(Path(path))
        return members
    except (OSError, TypeError, ValueError, KeyError) as error:
        raise ConfigError(tr("Cannot determine pnpm workspace members for {0}: {1}").format(base, error)) from error


def _targets(base: Path, item: DependencyRoot, env: dict[str, str]) -> list[Path]:
    if item.manager in {"pip", "uv"}:
        return [base / ".venv"]
    if item.manager == "npm":
        return list(dict.fromkeys(folder / "node_modules" for folder in (base, *_npm_members(base, env))))
    if item.manager == "pnpm":
        return list(dict.fromkeys(folder / "node_modules" for folder in (base, *_pnpm_members(base, env))))
    return []


def _run(base: Path, cmd: list[str], env: dict[str, str], *, compact: bool = False) -> None:
    try:
        result = subprocess.run(cmd, cwd=base, env=env, check=False, text=True, errors="replace",
                                stdout=subprocess.PIPE if compact else None, stderr=subprocess.STDOUT if compact else None)
    except OSError as error:
        raise ConfigError(tr("Dependency setup {0}: {1} exited 127: {2}. Check installation.").format(base, shlex.join(cmd), error)) from error
    if result.returncode:
        message = tr("Dependency setup {0}: {1} exited {2}. Check lockfile, versions and cache.").format(base, shlex.join(cmd), result.returncode)
        tail = "\n".join((result.stdout or "").splitlines()[-COMPACT_INSTALL_TAIL:])
        raise ConfigError(f"{message}\n{tail}" if tail else message)


def _listed_files(root: Path, *options: str, paths: list[str] | None = None) -> set[str]:
    cmd = ["git", "--literal-pathspecs", "ls-files", "-z", *options, "--", *(paths or [])]
    result = subprocess.run(cmd, cwd=root, env=command_env(), capture_output=True, check=False)
    if result.returncode:
        raise ConfigError(tr("Cannot determine dependency file state for {0}: {1}").format(root, os.fsdecode(result.stderr).strip()))
    return {os.fsdecode(path) for path in result.stdout.split(b"\0") if path}


def _claims(root: Path, base: Path, item: DependencyRoot, known: dict[str, str],
            targets: list[Path], *, git_backed: bool) -> list[tuple[Path, str]] | None:
    claim: list[tuple[Path, str]] = []
    for target in targets:
        if not target.is_relative_to(base) or target.is_symlink() or target.resolve() != target or target.exists() and not target.is_dir():
            raise ConfigError(tr("Dependency directory is not separate in this worktree: {0}").format(target))
        claim.append((target, target.relative_to(root).as_posix()))
    tracked = _listed_files(root, "--cached", paths=[key for _, key in claim]) if git_backed and claim else set()
    if tracked:
        raise ConfigError(tr("Installation would overwrite tracked files: {0}. Move them and update the index.").format(sorted(tracked)[:4]))
    for target, key in claim:
        current = _snapshot(target) if key in known else None
        if not target.exists() or current is not None and current == known[key]:
            continue
        if item.manager in {"uv", "pip"} and current is not None and current.split(":")[1:] == known[key].split(":")[1:]:
            return None
        raise ConfigError(tr("Existing dependency directory without matching snapshot: {0}. Move it before retrying.").format(target))
    return claim


def _expected_dirs(base: Path, item: DependencyRoot, targets: list[Path]) -> list[Path]:
    if item.manager != "npm":
        return targets[:1]
    lockfile = base / "npm-shrinkwrap.json"
    if not lockfile.is_file():
        lockfile = base / "package-lock.json"
    try:
        lock = json.loads(lockfile.read_bytes())
        packages = lock.get("packages")
        if not isinstance(packages, dict):
            return targets[:1] if lock.get("dependencies") else []
    except (OSError, ValueError, AttributeError):
        return []
    installed = set()
    for package in packages:
        parts = Path(package).parts
        if "node_modules" in parts[:-1]:
            installed.add(base.joinpath(*parts[:parts.index("node_modules") + 1]))
    return [target for target in targets if target in installed]


def _unignored(paths: set[str], *, directories: bool = False) -> None:
    if not paths:
        return
    shown = tr(", ").join(sorted(paths)[:4])
    more = tr(" ({0} more)").format(len(paths) - 4) if len(paths) > 4 else ""
    noun = tr("dependency directories") if directories else tr("installed files")
    raise ConfigError(tr("Unignored {0}: {1}{2}. Commit matching .gitignore rules. Run vibe-engine deps prepare in the feature worktree or retry vibe-engine git finish.").format(noun, shown, more))


def _check_ignored_dirs(root: Path, targets: list[Path]) -> None:
    if not targets:
        return
    keys = {os.fsencode(target.relative_to(root).as_posix() + "/") for target in targets}
    result = subprocess.run(["git", "check-ignore", "--no-index", "--stdin", "-z"], cwd=root, env=command_env(),
                            input=b"\0".join(sorted(keys)) + b"\0", capture_output=True, check=False)
    if result.returncode not in {0, 1}:
        raise ConfigError(tr("Cannot verify dependency ignore rules for {0}: {1}").format(root, os.fsdecode(result.stderr).strip()))
    _unignored({os.fsdecode(key) for key in keys - set(result.stdout.split(b"\0"))}, directories=True)


_PIP_LOCAL_MATCHES = """
import json
import sys
from importlib.metadata import distribution

from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.utils import canonicalize_name


def requirements(values):
    if not isinstance(values, list):
        raise ValueError("expected a list of requirements")
    return {
        (canonicalize_name(req.name), frozenset(map(canonicalize_name, req.extras)),
         req.specifier, str(req.marker), req.url)
        for req in map(Requirement, values)
    }


def local_matches(entry):
    source = entry["download_info"]
    directory = source.get("dir_info")
    if not isinstance(directory, dict) or not source["url"].startswith("file://"):
        return False
    metadata = entry["metadata"]
    installed = distribution(metadata["name"])
    if not metadata["version"] or installed.version != metadata["version"]:
        return False
    direct_url = json.loads(installed.read_text("direct_url.json"))
    editable = directory.get("editable", False)
    return (isinstance(editable, bool) and direct_url["url"] == source["url"]
            and direct_url["dir_info"].get("editable", False) is editable
            and requirements(installed.requires or []) == requirements(metadata.get("requires_dist", [])))


sys.exit(0 if all(map(local_matches, json.load(sys.stdin))) else 1)
"""


def _pip_plan_matches(base: Path, report: Path, env: dict[str, str]) -> bool:
    try:
        entries = json.loads(report.read_bytes())["install"]
        if not isinstance(entries, list):
            return False
        if not entries:
            return True
        result = subprocess.run([".venv/bin/python", "-I", "-B", "-c", _PIP_LOCAL_MATCHES], cwd=base, env=env,
                                input=json.dumps(entries), text=True, capture_output=True, check=False)
        return result.returncode == 0
    except (OSError, TypeError, ValueError, KeyError):
        return False


def _check_python(base: Path, item: DependencyRoot, env: dict[str, str], *, compact: bool) -> None:
    cmd = commands(item, base)[-1]
    if item.manager == "uv":
        _run(base, [*cmd, "--check"], env, compact=compact)
        return
    with tempfile.TemporaryDirectory() as temp:
        report = Path(temp) / "plan.json"
        _run(base, [*cmd[:4], "--dry-run", "--report", str(report), *cmd[4:]], env, compact=compact)
        if not _pip_plan_matches(base, report, env):
            raise ConfigError(tr("{0} needs a dependency update. Move .venv with its generated bytecode before retrying.").format(base))


def _install(base: Path, item: DependencyRoot, env: dict[str, str], claim: list[tuple[Path, str]],
             root: Path, receipt: Path, known: dict[str, str], *, compact: bool) -> None:
    if item.manager == "pnpm":
        env.update(npm_config_modules_dir="node_modules", npm_config_virtual_store_dir=str(base / "node_modules/.pnpm"))
    try:
        for cmd in commands(item, base):
            _run(base, cmd, env, compact=compact)
    finally:
        for target, key in claim:
            known.pop(key, None)
            snapshot = _snapshot(target)
            if snapshot is not None:
                known[key] = snapshot
        write_atomic(receipt, json.dumps({"root": str(root), "inode": root.stat().st_ino, "dirs": known}))


def _prepare_standalone(root: Path, *, compact: bool) -> None:
    if git(root, "rev-parse", "--is-inside-work-tree").returncode == 0 or any(
        os.path.lexists(path / ".git") for path in (root, *root.parents)
    ):
        raise ConfigError(tr("Cannot locate dependency snapshot: {0}. Run from the worktree root.").format(root))
    folder = root / Path(BASELINE_NAME).parent
    receipt = folder / "vibe-engine-deps.json"
    if folder.is_symlink() or receipt.is_symlink() or receipt.exists() and not receipt.is_file():
        raise ConfigError(tr("Dependency snapshot is not a separate file: {0}").format(receipt))
    folder.mkdir(exist_ok=True)
    with locked(folder):
        _prepare(root, receipt, require_ignored=False, git_backed=False, compact=compact)


def prepare(root: Path, *, require_ignored: bool = False, compact: bool = False) -> None:
    root = root.resolve()
    receipt = _state_path(root)
    if receipt is not None:
        with worktree_lock(receipt.parent):
            _prepare(root, receipt, require_ignored=require_ignored, compact=compact)
    elif require_ignored:
        raise ConfigError(tr("Managed dependency setup requires a Git worktree: {0}").format(root))
    elif detect.dependency_roots(load_config(root)):
        _prepare_standalone(root, compact=compact)


def _prepare(root: Path, receipt: Path, *, require_ignored: bool, compact: bool, git_backed: bool = True) -> None:
    items = detect.dependency_roots(load_config(root))
    if not items:
        return
    known = _owned(root, receipt)
    for item in items:
        base = root / item.path
        if base.resolve() != base or not base.is_dir():
            raise ConfigError(tr("Missing or symlinked dependency root: {0}").format(base))
        env = project_env(base, python=item.manager in {"pip", "uv"})
        targets = _targets(base, item, env)
        claim = _claims(root, base, item, known, targets, git_backed=git_backed)
        if require_ignored:
            _check_ignored_dirs(root, _expected_dirs(base, item, targets))
        if claim is None:
            _check_python(base, item, env, compact=compact)
            continue
        untracked = ("--others", "--exclude-standard")
        previous = _listed_files(root, *untracked) if require_ignored else set()
        _install(base, item, env, claim, root, receipt, known, compact=compact)
        if require_ignored:
            _unignored(_listed_files(root, *untracked) - previous)
