from __future__ import annotations

import os
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from .messages import tr
from .candidate_snapshot import active_index, changed_paths, index_tree, local_git as git, materialize_submodules, tree_entries
from .config import (
    BASELINE_NAME,
    CONFIG_NAME,
    PRESET_PREFIX,
    Config,
    ConfigError,
    _read_shared,
    find_root as find_worktree_root,
    load_config,
    shared_path,
)

SLOW_EXPORT_SECONDS = 2.0


@dataclass
class Exported:
    config: Config | None = None
    seconds: float = 0.0
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    tree: str | None = None
    local_baseline: bool = False

    @property
    def slow(self) -> bool:
        return self.seconds >= SLOW_EXPORT_SECONDS

    def notice(self) -> str:
        notice = tr("Checking staged files and commands.")
        if self.local_baseline:
            notice += " " + tr("Using local .engine/baseline.json. CI may differ. Stage the baseline to include it.")
        if self.slow:
            notice += " " + tr("Stage export took {0:.1f}s.").format(self.seconds)
        return notice


def find_root(start: Path) -> Path | None:
    start = start.resolve()
    top = git(start, "rev-parse", "--show-toplevel")
    if top.returncode or not top.stdout:
        return find_worktree_root(start)
    git_root = Path(top.stdout.rstrip("\n")).resolve()
    roots = [path for path in (start, *start.parents) if path.is_relative_to(git_root)]
    if not roots:
        return find_worktree_root(start)
    names = [(path / CONFIG_NAME).relative_to(git_root).as_posix() for path in roots]
    indexed = git(git_root, "ls-files", "--cached", "-z", "--", *(f":(literal){name}" for name in names))
    if indexed.returncode:
        raise ConfigError(tr("Cannot read staged configuration paths:") + indexed.stderr.strip())
    present = set(indexed.stdout.split("\0"))
    return next((path for path, name in zip(roots, names) if name in present or (path / CONFIG_NAME).is_file()), None) or find_worktree_root(start)


def _has_hidden_entries(root: Path) -> bool:
    result = git(root, "ls-files", "-v", "--stage", "-z", "--", ":(top)")
    if result.returncode:
        raise ConfigError(tr("Cannot list staged files:") + result.stderr.strip())
    return any(record[:1] in ("S", "s", "h") or record[2:8] == "160000" for record in result.stdout.split("\0"))


def _existing_directory(root: Path) -> Path:
    return next((path for path in (root, *root.parents) if path.is_dir()), root)


def needs_snapshot(root: Path) -> bool:
    inside = git(_existing_directory(root), "rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0:
        if any((folder / ".git").exists() for folder in (root, *root.parents)):
            raise ConfigError(tr("Commit gate cannot inspect the Git worktree:") + inside.stderr.strip())
        return False
    if inside.stdout.strip() != "true":
        return False
    if not root.is_dir():
        return True
    diff = git(root, "diff", "--quiet", "--ignore-submodules=all")
    if diff.returncode == 1:
        return True
    if diff.returncode != 0:
        raise ConfigError(tr("Commit gate cannot compare the index:") + diff.stderr.strip())
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "--", ":(top)")
    if untracked.returncode != 0:
        raise ConfigError(tr("Commit gate cannot list untracked files:") + untracked.stderr.strip())
    return bool(untracked.stdout.strip()) or _has_hidden_entries(root)


def _link(source: Path, target: Path, inner: Path) -> None:
    if target.exists() or target.is_symlink():
        return
    for parent in target.parents:
        if parent == inner:
            break
        if parent.is_symlink() or parent.is_file():
            return
    target.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(source, target)


def _link_ignored(root: Path, inner: Path) -> None:
    listed = git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z")
    for name in listed.stdout.split("\0"):
        rel = name.strip("/")
        if not rel or rel in (".git", ".engine") or rel.startswith((".git/", ".engine/")):
            continue
        if (root / rel).exists():
            _link(root / rel, inner / rel, inner)


def _workspace_links(root: Path) -> dict[str, str]:
    base = root.resolve()
    listed = git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z")
    found: dict[str, str] = {}
    for name in listed.stdout.split("\0"):
        rel = name.strip("/")
        if not rel or not (rel == "node_modules" or rel.endswith("/node_modules")):
            continue
        folder = root / rel
        for entry in sorted(folder.glob("*")) + sorted(folder.glob("@*/*")):
            if not entry.is_symlink():
                continue
            target = entry.resolve()
            try:
                inside = target.relative_to(base)
            except ValueError:
                continue
            if "node_modules" in inside.parts or not target.is_dir():
                continue
            found[str(inside)] = str(entry.relative_to(root))
    return found


def workspace_warnings(root: Path) -> list[str]:
    links = _workspace_links(root)
    if not links:
        return []
    changed = {
        *git(root, "diff", "--relative", "--name-only", "-z", "--", ".").stdout.split("\0"),
        *git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout.split("\0"),
    }
    touched = sorted(
        package
        for package in links
        if any(package == "." or path.startswith(package + "/") for path in changed if path)
    )
    if not touched:
        return []
    names = tr(", ").join(tr("{0} (via {1})").format(package, links[package]) for package in touched[:5])
    more = tr(" ({0} packages total)").format(len(touched)) if len(touched) > 5 else ""
    warning = (
        tr("Partial staging: node_modules links {0}{1} to the worktree. Snapshot commands import the worktree versions of these packages. Stage all their changes or rerun tests in a clean checkout before committing.").format(names, more)
    )
    return [warning]


def _index_relative(path: Path, git_root: Path) -> Path | None:
    if path.is_relative_to(git_root):
        return path.relative_to(git_root)
    for ancestor in (*reversed(path.parents), path):
        resolved = ancestor.resolve()
        if resolved.is_relative_to(git_root):
            return resolved.relative_to(git_root) / path.relative_to(ancestor)
    return None


def _snapshot_config(
    root: Path, git_root: Path, folder: Path, inner: Path, config: Config | None, paths: tuple[str, ...]
) -> Config:
    def read_shared(ref: str, _: Path) -> str | None:
        if ref.startswith(PRESET_PREFIX):
            return _read_shared(ref, root)
        relative = _index_relative(Path(os.path.abspath(shared_path(ref, root))), git_root)
        if relative is None:
            return _read_shared(ref, root)
        exported_path = folder / relative
        return exported_path.read_text(encoding="utf-8") if exported_path.is_file() else None

    if (inner / CONFIG_NAME).is_file():
        return replace(load_config(inner, reader=read_shared), staged_paths=paths)
    if config is not None or (root / CONFIG_NAME).is_file():
        return replace(load_config(root, reader=read_shared), root=inner.resolve(), staged_paths=paths)
    raise ConfigError(tr("No staged engine.toml and the worktree configuration cannot be parsed."))


def _path_batches(paths: Iterator[str]) -> Iterator[list[str]]:
    batch: list[str] = []
    size = 0
    for path in paths:
        length = len(os.fsencode(path)) + 8
        if size + length > 32_768 and batch:
            yield batch
            batch, size = [], 0
        batch.append(path)
        size += length
    if batch:
        yield batch


def command_paths(root: Path, tree: str | None) -> set[str] | None:
    if tree is None:
        inside = git(root, "rev-parse", "--is-inside-work-tree")
        return changed_paths(root, "--cached") if inside.stdout.strip() == "true" else None
    head = git(root, "rev-parse", "--verify", "--quiet", "HEAD")
    if head.returncode == 1:
        return None
    if head.returncode:
        raise ConfigError(tr("Cannot read the commit base:") + head.stderr.strip())
    return changed_paths(root, head.stdout.strip(), tree)


def _export(root: Path, folder: Path, scratch: Path) -> tuple[tuple[str, ...], str]:
    index = active_index(root)
    original = index.read_bytes() if index.exists() else None
    tree = index_tree(root, scratch, original)
    entries = tree_entries(root, tree)
    for batch in _path_batches(entry.path for entry in entries if not entry.gitlink):
        exported = git(root, "checkout-index", "--force", "--ignore-skip-worktree-bits", f"--prefix={folder}{os.sep}", "--", *batch)
        if exported.returncode:
            raise ConfigError(tr("Cannot export the index:") + exported.stderr.strip())
    if original != (index.read_bytes() if index.exists() else None):
        raise ConfigError(tr("Index changed during export. Rerun the commit check."))
    submodules = materialize_submodules(root, folder, tree, entries=entries)
    return tuple(sorted([*(entry.path for entry in entries if not entry.gitlink), *submodules])), tree


@contextmanager
def snapshot(root: Path, config: Config | None) -> Iterator[Exported]:
    found = Exported()
    if not needs_snapshot(root):
        yield found
        return
    top = git(_existing_directory(root), "rev-parse", "--show-toplevel")
    top_path = top.stdout.rstrip("\n")
    if top.returncode or not top_path:
        found.error = tr("Cannot locate Git worktree:") + top.stderr.strip()
        yield found
        return
    git_root = Path(top_path).resolve()
    root = root.resolve()
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="vibe-engine-staged-") as temporary:
        scratch = Path(temporary)
        folder = scratch / "candidate"
        folder.mkdir()
        try:
            listed, found.tree = _export(git_root, folder, scratch / "index")
        except (ConfigError, OSError) as error:
            found.error = str(error)
            yield found
            return
        relative = root.relative_to(git_root)
        inner = folder / relative
        inner.mkdir(parents=True, exist_ok=True)
        paths = tuple(Path(name).relative_to(relative).as_posix() for name in listed if Path(name).is_relative_to(relative))
        ledger = inner / BASELINE_NAME
        if not ledger.is_file() and (root / BASELINE_NAME).is_file():
            ledger.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / BASELINE_NAME, ledger)
            found.local_baseline = True

        found.config = _snapshot_config(root, git_root, folder, inner, config, paths)
        _link_ignored(root, inner)
        found.warnings = workspace_warnings(root)
        found.seconds = time.monotonic() - started
        yield found
