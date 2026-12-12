from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO

from .messages import tr
from .config import ConfigError
from .files import git

_LOCAL_ONLY = {
    "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_LFS_SKIP_SMUDGE": "1", "GIT_OPTIONAL_LOCKS": "0",
}


def local_git(root: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return git(root, *args, env={**(os.environ if env is None else env), **_LOCAL_ONLY})


def changed_paths(root: Path, *revisions: str) -> set[str]:
    result = local_git(root, "diff", "--name-only", "--no-renames", "--relative", "--ignore-submodules=none", "-z", *revisions, "--", ".")
    if result.returncode:
        raise ConfigError(tr("Cannot read candidate paths:") + result.stderr.strip())
    return set(filter(None, result.stdout.split("\0")))


def active_index(root: Path) -> Path:
    result = local_git(root, "rev-parse", "--path-format=absolute", "--git-path", "index")
    if result.returncode or not result.stdout:
        raise ConfigError(tr("Cannot locate the Git index:") + result.stderr.strip())
    return Path(result.stdout.rstrip("\n"))


def index_tree(root: Path, copy: Path, contents: bytes | None) -> str:
    """Use Git's commit semantics without refreshing the active index."""
    if contents is not None:
        copy.write_bytes(contents)
    result = local_git(root, "write-tree", env={**os.environ, "GIT_INDEX_FILE": str(copy)})
    if result.returncode:
        raise ConfigError(tr("Cannot read the candidate index:") + result.stderr.strip())
    return result.stdout.strip()


@dataclass(frozen=True)
class Entry:
    mode: str
    oid: str
    path: str

    @property
    def gitlink(self) -> bool:
        return self.mode == "160000"


def _entries(output: str) -> list[Entry]:
    entries = []
    for record in output.split("\0"):
        if record:
            metadata, path = record.split("\t", 1)
            mode, _, oid = metadata.split()
            entries.append(Entry(mode, oid, path))
    return entries


def tree_entries(root: Path, tree: str) -> list[Entry]:
    result = local_git(root, "ls-tree", "-rz", "--full-tree", tree)
    if result.returncode:
        raise ConfigError(tr("Cannot list candidate files:") + result.stderr.strip())
    return _entries(result.stdout)


@dataclass(frozen=True)
class _Repository:
    worktree: Path
    gitdir: Path
    common: Path


def _isolated_env() -> dict[str, str]:
    bindings = {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX", "GIT_NAMESPACE", "GIT_SHALLOW_FILE",
        "GIT_GRAFT_FILE", "GIT_REPLACE_REF_BASE", "GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS",
    }
    return {**{key: value for key, value in os.environ.items() if key not in bindings},
            **_LOCAL_ONLY, "GIT_NO_REPLACE_OBJECTS": "1"}


def _gitdirs(location: Path, args: tuple[str, ...], env: dict[str, str]) -> _Repository | None:
    result = local_git(location, *args, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", env=env)
    if result.returncode:
        return None
    gitdir, common = result.stdout.rstrip("\n").rsplit("\n", 1)
    return _Repository(location, Path(gitdir), Path(common))


def _module_names(root: Path, args: tuple[str, ...], tree: str, env: dict[str, str]) -> dict[str, str]:
    result = local_git(root, *args, "config", "--no-includes", "--null", f"--blob={tree}:.gitmodules",
                       "--get-regexp", r"^submodule\..*\.path$", env=env)
    names = {}
    for setting in result.stdout.split("\0"):
        key, separator, path = setting.partition("\n")
        if separator and path:
            names[path] = key[len("submodule."):-len(".path")]
    return names


def _parts(path: str) -> tuple[str, ...]:
    parts = tuple(path.split("/"))
    if any(not part or part.lower() in (".", "..", ".git") for part in parts):
        raise ConfigError(tr("Unsafe candidate path: {0!r}").format(path))
    return parts


def _possible_gitdirs(parent: _Repository, relative: str, name: str) -> Iterator[Path]:
    worktree = parent.worktree.joinpath(*_parts(relative))
    marker = worktree / ".git"
    if worktree.resolve().is_relative_to(parent.worktree.resolve()) and (marker.is_file() or marker.is_dir()):
        yield marker
    for directory in dict.fromkeys((parent.gitdir, parent.common)):
        modules = (directory / "modules").resolve()
        for candidate in dict.fromkeys((name, relative)):
            if candidate:
                gitdir = modules.joinpath(*_parts(candidate)).resolve()
                if gitdir.is_relative_to(modules) and gitdir.is_dir():
                    yield gitdir


def _module_tree(
    root: Path, parent: _Repository, entry: Entry, name: str, env: dict[str, str]
) -> tuple[_Repository, list[Entry]] | None:
    for gitdir in _possible_gitdirs(parent, entry.path, name):
        args = (f"--git-dir={gitdir}", f"--work-tree={root}")
        repository = _gitdirs(root, args, env)
        if repository is None:
            continue
        found = local_git(root, *args, "cat-file", "-t", entry.oid, env=env)
        if found.returncode or found.stdout.strip() != "commit":
            continue
        tree = local_git(root, *args, "ls-tree", "-rz", "--full-tree", entry.oid, env=env)
        if tree.returncode == 0:
            worktree = parent.worktree / entry.path
            return _Repository(worktree, repository.gitdir, repository.common), _entries(tree.stdout)
    return None


def _target_path(root: Path, parts: tuple[str, ...]) -> Path:
    path = root.joinpath(*parts)
    current = root
    for part in parts[:-1]:
        current /= part
        if current.is_symlink():
            raise ConfigError(tr("Candidate directory traverses a symlink: {0}").format(current))
    if not path.parent.resolve().is_relative_to(root.resolve()):
        raise ConfigError(tr("Candidate path outside isolated directory: {0}").format(path))
    return path


def _write_blob(response: IO[bytes], path: Path, mode: str, size: int) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode == "120000":
        link = response.read(size)
        if len(link) != size:
            return False
        path.symlink_to(os.fsdecode(link))
    else:
        with path.open("xb") as output:
            while size:
                chunk = response.read(min(size, 1024 * 1024))
                if not chunk:
                    return False
                output.write(chunk)
                size -= len(chunk)
        if mode == "100755":
            path.chmod(path.stat().st_mode | 0o111)
    return response.read(1) == b"\n"


def _receive_blob(request: IO[bytes], response: IO[bytes], target: Path, entry: Entry) -> bool:
    request.write(entry.oid.encode("ascii") + b"\n")
    request.flush()
    header = response.readline().split()
    if len(header) != 3 or header[1] != b"blob":
        return False
    path = _target_path(target, _parts(entry.path))
    return _write_blob(response, path, entry.mode, int(header[2]))


def _export_blobs(root: Path, repository: _Repository, target: Path, entries: list[Entry], env: dict[str, str]) -> bool:
    """Stream raw blobs without checkout filters or archive attributes."""
    command = ["git", f"--git-dir={repository.gitdir}", f"--work-tree={root}", "cat-file", "--batch"]
    with subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        request, response = process.stdin, process.stdout
        assert request is not None and response is not None
        try:
            for entry in entries:
                if not entry.gitlink and not _receive_blob(request, response, target, entry):
                    return False
        except BrokenPipeError:
            return False
        finally:
            request.close()
            response.close()
        return process.wait() == 0


@dataclass
class _ModuleExport:
    source: Path
    checkout: Path
    env: dict[str, str] = field(default_factory=_isolated_env)
    missing: list[tuple[str, str]] = field(default_factory=list)
    files: list[str] = field(default_factory=list)

    def export_links(self, parent: _Repository, tree: str, entries: list[Entry], prefix: PurePosixPath) -> None:
        links = [entry for entry in entries if entry.gitlink]
        if not links:
            return
        args = (f"--git-dir={parent.gitdir}", f"--work-tree={self.source}")
        names = _module_names(self.source, args, tree, self.env)
        for entry in links:
            relative = prefix.joinpath(*_parts(entry.path))
            self.export_link(parent, entry, names.get(entry.path, ""), relative)

    def export_link(self, parent: _Repository, entry: Entry, name: str, relative: PurePosixPath) -> None:
        found = _module_tree(self.source, parent, entry, name, self.env)
        if found is None:
            self.missing.append((relative.as_posix(), entry.oid))
            return
        module, entries = found
        target = _target_path(self.checkout, relative.parts)
        if target.is_symlink():
            raise ConfigError(tr("Unsafe candidate submodule directory: {0}").format(relative))
        target.mkdir(parents=True, exist_ok=True)
        if any(target.iterdir()):
            raise ConfigError(tr("Nonempty candidate submodule directory: {0}").format(relative))
        if not _export_blobs(self.source, module, target, entries, self.env):
            self.missing.append((relative.as_posix(), entry.oid))
            return
        self.files.extend((relative / item.path).as_posix() for item in entries if not item.gitlink)
        self.export_links(module, entry.oid, entries, relative)

    def result(self) -> tuple[str, ...]:
        if self.missing:
            details = "\n".join(f"  {path!r} @ {sha}" for path, sha in self.missing)
            raise ConfigError(tr("Missing local Git objects for candidate submodules:\n{0}\nInitialize or fetch the required commits manually and retry. No automatic network access.").format(details))
        return tuple(sorted(self.files))


def materialize_submodules(
    source_root: Path, checkout: Path, candidate: str, *, entries: list[Entry] | None = None
) -> tuple[str, ...]:
    """Export recursive gitlinks to an isolated candidate; return their file paths."""
    entries = tree_entries(source_root, candidate) if entries is None else entries
    if not any(entry.gitlink for entry in entries):
        return ()
    if checkout.resolve().is_relative_to(source_root.resolve()):
        raise ConfigError(tr("Cannot expand candidate submodules in the development worktree."))
    admin = _gitdirs(source_root, (), dict(os.environ))
    if admin is None:
        raise ConfigError(tr("Cannot locate the candidate Git object directory."))
    exported = _ModuleExport(source_root, checkout)
    try:
        exported.export_links(admin, candidate, entries, PurePosixPath())
    except OSError as error:
        raise ConfigError(tr("Cannot export candidate submodule: {0}").format(error)) from error
    return exported.result()
